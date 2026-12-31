"""The rules for the trace of a turn, whichever model answered it. They never look at the wording of an answer.

The facts about a turn come from another source than the trace: the caller, the event stream, the log of the tools.
What the checks report goes to public logs: known operations and counts, never a value of an attribute or the rest of
a span name, which can hold the name of a model or any text.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from cuga.backend.observability.otel import semconv
from cuga.backend.observability.otel.hooks import REGISTRY_ROUTES, SERVER_ROUTES
from cuga.backend.observability.otel.spans import STEP_LIMIT

CHAT, TOOL = "chat ", "execute_tool "
DELEGATE, SPAWN = "execute_tool delegate_to_", "execute_tool spawn_agent"
CODE, REGISTRY = "execute_tool execute_code", "POST /functions/call"
# What a check, a review or a hook does wrong does not stop the turn.
CHECKS = ("policy_check", "review", "run_hook")
# The only steps that are recorded, besides the loops (langchain_handler.py and spans.py).
STEPS = {"prepare_context", "route", "prepare_final_answer", "plan", *CHECKS}
LOOPS = {"cuga.node CugaLite", "cuga.node CugaSupervisor"}
ROUTES = frozenset(f"POST {route}" for route in SERVER_ROUTES | REGISTRY_ROUTES)
# Where private text may be reported to be: any other key can be private itself.
PLACES = {
    "resourceSpans",
    "resourceMetrics",
    "resourceLogs",
}  # not in an attribute: a name, a status or a body
PLACES |= {"service.name", "service.version", "service.instance.id", "tenant.id"}
PLACES |= {"exception.message", "exception.stacktrace", "url.full"}
PLACES |= {"input.value", "output.value"}
PLACES |= {name for key, name in vars(semconv).items() if key.startswith(("GEN_AI_", "CUGA_"))}


DEFAULT_NAME = "CugaAgent"  # of an agent without a name
# What the server answers when the model said nothing, even after it was asked once more.
NO_ANSWER = {
    "No answer found",
    "Supervisor execution completed but no answer was generated.",
    "Done.",
}


@dataclass
class Turn:
    name: str
    private: list[str]  # the question, the answer, tool data
    answered: bool = True
    agent: str = DEFAULT_NAME  # the name of the agent that was asked
    trace_id: str | None = None  # of the caller; None: the only trace that arrived
    parent: str = ""  # the span of the caller, when that is not exported
    failed_code: int | None = None  # code runs that may have failed, an upper bound; None: not known
    step_limit: bool = False  # the answer is the notice of the step limit: see is_step_limit_notice()
    no_answer: bool = False  # the answer is one of NO_ANSWER


@dataclass
class Report:
    broken: list[str] = field(default_factory=list)  # tracing is wrong
    model: list[str] = field(default_factory=list)  # facts of the model or the agent: no broken trace
    model_failed: bool = False  # no answer, or a call that failed or whose end is unknown


def read_spans(requests: Iterable[str]) -> list[dict[str, Any]]:
    """The spans of OTLP JSON export requests, with their attributes as a plain dict."""
    found = []
    for request in requests:
        for resource in json.loads(request)["resourceSpans"]:
            for scope in resource["scopeSpans"]:
                for span in scope["spans"]:
                    attributes = {
                        a["key"]: next(iter(a["value"].values()), None) for a in span.get("attributes", ())
                    }
                    found.append({**span, "attributes": attributes})
    return found


def is_step_limit_notice(answer: str) -> bool:
    """The server and the SDK give it as a normal answer, but the agent is an error in the trace."""
    # It loads the settings: not when pytest collects the tests.
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import STEP_LIMIT_MESSAGE_PREFIX

    return answer.startswith(STEP_LIMIT_MESSAGE_PREFIX)


def is_agent(span: dict) -> bool:
    return span["name"].split(" ")[0] == "invoke_agent"


def shown(span: dict) -> str:
    """What a report may say about a span: its operation."""
    operation = span["name"].split(" ")[0]
    if operation in {"invoke_agent", "chat", "execute_tool", "cuga.node", *STEPS}:
        return operation
    return span["name"] if span["name"] in ROUTES else "other"


def counts(spans: Iterable[dict]) -> dict[str, int]:
    return dict(Counter(map(shown, spans)))


def _failed(span: dict) -> bool:
    return span.get("status", {}).get("code") == 2


def _has_end(chat: dict) -> bool:
    """The model ended it without a failure, so its tokens are known."""
    return not _failed(chat) and chat["attributes"].get("cuga.outcome") not in ("unknown", "cancelled")


def _did_not_run(tool: dict) -> bool:
    """Failed, cancelled or blocked, maybe before it started, for example with wrong arguments."""
    return _failed(tool) or tool["attributes"].get("cuga.outcome") in ("cancelled", "blocked")


def _of(spans: list[dict], prefix: str | tuple[str, ...]) -> list[dict]:
    return [span for span in spans if span["name"].startswith(prefix)]


def _check_agents(turn: Turn, spans: list[dict], broken: Callable[[str], None]) -> None:
    """One agent span for the agent that was asked, and one for each delegation or spawn, with the right names."""
    by_id = {span["spanId"]: span for span in spans}
    started = Counter()
    for agent in filter(is_agent, spans):
        parent = above = by_id.get(agent.get("parentSpanId", ""))
        while above and not is_agent(above):
            above = by_id.get(above.get("parentSpanId", ""))
        expected, rule = turn.agent, "not the configured name"
        if above:
            if not parent["name"].startswith((DELEGATE, SPAWN)):
                broken(f"{shown(agent)} is under {shown(parent)}, where no agent ran")
                continue
            started[parent["spanId"]] += 1
            if parent["name"] == SPAWN:
                expected, rule = DEFAULT_NAME, "not the default name of a spawned agent"
            else:
                expected, rule = parent["name"].removeprefix(DELEGATE), "not the name of its delegation"
        name = agent["attributes"].get("gen_ai.agent.name")
        if name != expected or agent["name"] != f"invoke_agent {expected}":
            broken(f"an agent span has {rule}")
    for tool in _of(spans, (DELEGATE, SPAWN)):
        count = started[tool["spanId"]]
        if count > 1 or (count == 0 and not _did_not_run(tool)):
            kind = "spawn" if tool["name"] == SPAWN else "delegation"
            broken(f"a {kind} ran {count or 'no'} agent{'s' if count else ''}, expected one")


def check_turn(turn: Turn, spans: list[dict]) -> Report:
    """``spans``: those of the trace of this turn."""
    report = Report()
    by_id = {span["spanId"]: span for span in spans}

    def parent(span: dict) -> dict | None:
        return by_id.get(span.get("parentSpanId", ""))

    def broken(text: str) -> None:
        report.broken.append(f"{turn.name}: {text}")

    if not spans:
        broken("no span arrived")
        return report

    for span in spans:
        if not parent(span) and span.get("parentSpanId", "") not in ("", turn.parent):
            broken(f"orphan: the parent of {shown(span)} did not arrive")
    if any(span["name"] not in LOOPS for span in _of(spans, "cuga.node")):
        broken("a graph step that is not in the list has a span")
    roots = [span for span in spans if span.get("parentSpanId", "") in ("", turn.parent)]
    if len(roots) != 1:
        broken(f"one root expected: {counts(roots)}")

    top = []
    for agent in filter(is_agent, spans):
        above = parent(agent)
        while above and not is_agent(above):
            above = parent(above)
        if not above:
            top.append(agent)
    if len(top) != 1:
        broken(f"one top-level agent expected, not {len(top)}")
    _check_agents(turn, spans, broken)

    chats, ended = _of(spans, CHAT), 0
    report.model_failed = not turn.answered  # and that can fail everything above the call
    for chat in chats:
        if _failed(chat):
            if error := chat["attributes"].get("error.type"):
                report.model.append(f"{turn.name}: a call of the model failed: {error}")
                report.model_failed = True
            else:
                broken("a model call is an error without error.type")
            continue
        if not chat["attributes"].get("gen_ai.request.model"):
            broken("a model call has no model name")
        if not _has_end(chat):
            cancelled = chat["attributes"]["cuga.outcome"] == "cancelled"
            report.model.append(
                f"{turn.name}: a call of the model {'was cancelled' if cancelled else 'has no end'}"
            )
            report.model_failed |= not cancelled
            continue
        ended += 1
        for kind in ("input", "output"):
            count = chat["attributes"].get(f"gen_ai.usage.{kind}_tokens")
            if kind == "output" and count is not None and int(count) == 0:  # CUGA asks once more
                report.model.append(f"{turn.name}: an empty answer of the model")
            elif not int(count or 0) > 0:
                broken(f"a model call has no {kind} tokens")
    if not turn.answered:
        report.model.append(f"{turn.name}: no answer")
    elif not ended and not any(map(_failed, chats)):  # after a failed call, the answer can be the error text
        broken("answered, but there is no model call that ended")

    for check in _of(spans, CHECKS):
        operation = shown(check)
        needed = {
            "policy_check": ("cuga.policy.stage",),
            "review": ("gen_ai.evaluation.name",),
            "run_hook": ("cuga.hook.name", "cuga.hook.class"),
        }.get(operation, ())
        if check["attributes"].get("gen_ai.operation.name") != operation:
            broken(f"{operation} has another operation than its name")
        if any(not check["attributes"].get(name) for name in needed):
            broken(f"{operation} does not say what it checked")

    for request in _of(spans, REGISTRY):
        if not (above := parent(request)) or not above["name"].startswith(TOOL) or above["name"] == CODE:
            broken(f"{REGISTRY!r} is not under its tool, but under {shown(above) if above else 'nothing'}")

    failures = [span for span in spans if _failed(span)]
    code = sum(span["name"] == CODE for span in failures)
    if turn.failed_code is not None and code > turn.failed_code:
        broken(f"{code} code runs are errors, but {turn.failed_code} failed")

    # An agent that stopped at its step limit is an error, but its turn or its caller goes on.
    stopped = [s for s in failures if is_agent(s) and s["attributes"].get("error.type") == STEP_LIMIT]
    accepted = [s for s in stopped if (parent(s) or s)["name"].startswith((DELEGATE, SPAWN))]
    report.model += [f"{turn.name}: a sub-agent stopped at its step limit"] * len(accepted)
    if turn.step_limit:
        accepted += (stopped_top := [span for span in stopped if span in top])
        if not stopped_top:  # maybe the answer of a sub-agent, word for word
            report.model.append(
                f"{turn.name}: the answer is the notice of a step limit, but the agent is no error"
            )

    # The tools themselves: see check_tools().
    wrong = [
        span
        for span in failures
        if not span["name"].startswith((CHAT, TOOL, REGISTRY, *CHECKS)) and span not in accepted
    ]
    if wrong and not report.model_failed:
        broken(f"the turn succeeded, but these are errors: {counts(wrong)}")
    return report


def check_turns(turns: list[Turn], spans: list[dict]) -> Report:
    """All turns, and no trace besides theirs."""
    total = Report()
    # Not every request is a turn: GET requests and the start of the server have no agent, model or tool.
    traces = {s["traceId"] for s in spans if is_agent(s) or s["name"].startswith((CHAT, TOOL, REGISTRY))}
    if len(turns) == 1 and turns[0].trace_id is None and traces:
        turns[0].trace_id = min(traces)
    known = {turn.trace_id for turn in turns}
    for extra in sorted(traces - known):
        names = counts(s for s in spans if s["traceId"] == extra)
        total.broken.append(f"a trace that belongs to no turn, one turn must be one trace: {names}")
    answered, written = {}, Counter()  # conversation -> the name of an answered turn, its output tokens
    for turn in turns:
        of_turn = [s for s in spans if s["traceId"] == turn.trace_id]
        report = check_turn(turn, of_turn)
        ended = [chat for chat in _of(of_turn, CHAT) if _has_end(chat)]
        ids = (s["attributes"].get("gen_ai.conversation.id") for s in of_turn if is_agent(s))
        conversation = next(filter(None, ids), turn.trace_id)
        written[conversation] += sum(
            int(chat["attributes"].get("gen_ai.usage.output_tokens") or 0) for chat in ended
        )
        # A notice of CUGA is no answer of the model, and a cancelled call does not tell its tokens.
        cancelled = any(c["attributes"].get("cuga.outcome") == "cancelled" for c in _of(of_turn, CHAT))
        if turn.answered and not (report.model_failed or turn.step_limit or turn.no_answer or cancelled):
            answered.setdefault(conversation, turn.name)
        total.broken += report.broken
        total.model += report.model
        total.model_failed |= report.model_failed
    # Not for each turn: CUGA can answer a later one of the conversation with an old output, after empty calls only.
    for conversation, name in answered.items():
        if not written[conversation]:
            total.broken.append(f"{name}: answered, but no model call of the conversation has output tokens")
    return total


def check_tools(ran: Counter, spans: list[dict]) -> list[str]:
    """``ran``: name -> how often, as the tools or their server logged it.

    A failed, cancelled or blocked call without a request to the registry did not run.
    """
    asked = {s.get("parentSpanId") for s in spans if s["name"] == REGISTRY}
    recorded = Counter(
        s["name"].removeprefix(TOOL) for s in _of(spans, TOOL) if s["spanId"] in asked or not _did_not_run(s)
    )
    return [
        f"tool {name!r} ran {count} times, but {recorded[name]} spans arrived"
        for name, count in ran.items()
        if recorded[name] != count
    ]


def _texts(value: Any, key: str = "", inside: bool = False) -> Iterable[tuple[str, str]]:
    """Each text, with the name of the attribute or field that holds it. ``inside`` an attribute, keys are data."""
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for name, item in value.items():
            if name == "value" and "key" in value and not inside:
                yield from _texts(item, value["key"], True)
            else:
                yield from _texts(item, key or name, inside)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item, key, inside)


def _fragments(private: Iterable[str]) -> set[str]:
    """The lines that cannot be there by chance: a name or a number alone can also be a public attribute."""
    lines = {line.strip() for text in private for line in text.splitlines()}
    return {line for line in lines if len(line) >= 20 and " " in line}


def check_content(private: Iterable[str], requests: Iterable[str]) -> list[str]:
    """With content off: no line of a private text in anything received, traces, metrics and logs."""
    received = {found for request in requests for found in _texts(json.loads(request))}
    lines = _fragments(private)
    leaks = Counter(
        repr(key) if key in PLACES else "another field"
        for key, text in received
        for line in lines
        if line in text
    )
    return [f"content is off, but {count} private lines arrived in {place}" for place, count in leaks.items()]
