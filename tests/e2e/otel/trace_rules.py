"""The rules for the trace of a turn, whichever model answered it. They never look at the wording of an answer.

The facts about a turn come from another source than the trace: the caller, the event stream, the log of the tools.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

CHAT, TOOL = "chat ", "execute_tool "
CODE, REGISTRY = "execute_tool execute_code", "POST /functions/call"


@dataclass
class Turn:
    name: str
    private: list[str]  # the question, the answer, tool data
    answered: bool = True
    trace_id: str | None = None  # of the caller; None: the only trace that arrived
    parent: str = ""  # the span of the caller, when that is not exported
    failed_code: int | None = None  # code runs that reported an error; None: not known


@dataclass
class Report:
    broken: list[str] = field(default_factory=list)  # tracing is wrong
    model: list[str] = field(default_factory=list)  # the model provider failed: says nothing about tracing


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


def is_agent(span: dict) -> bool:
    return span["name"].split(" ")[0] == "invoke_agent"  # without a name when the agent has none


def _failed(span: dict) -> bool:
    return span.get("status", {}).get("code") == 2


def _of(spans: list[dict], prefix: str) -> list[dict]:
    return [span for span in spans if span["name"].startswith(prefix)]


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
            broken(f"orphan: the parent of {span['name']!r} did not arrive")
    roots = [span["name"] for span in spans if span.get("parentSpanId", "") in ("", turn.parent)]
    if len(roots) != 1:
        broken(f"one root expected: {roots}")

    top = []
    for agent in filter(is_agent, spans):
        above = parent(agent)
        while above and not is_agent(above):
            above = parent(above)
        if not above:
            top.append(agent["name"])
    if len(top) != 1:
        broken(f"one top-level agent expected: {top}")

    chats = _of(spans, CHAT)
    for chat in chats:
        if _failed(chat):
            if error := chat["attributes"].get("error.type"):
                report.model.append(f"{turn.name}: a call of the model failed: {error}")
            else:
                broken("a model call is an error without error.type")
            continue
        if not chat["attributes"].get("gen_ai.request.model"):
            broken("a model call has no model name")
        for kind in ("input", "output"):
            if not int(chat["attributes"].get(f"gen_ai.usage.{kind}_tokens") or 0) > 0:
                broken(f"a model call has no {kind} tokens: {chat['attributes']}")
    if not turn.answered:
        report.model.append(f"{turn.name}: no answer")
    elif not chats:
        broken("no model call arrived")

    for request in _of(spans, REGISTRY):
        if not (above := parent(request)) or not above["name"].startswith(TOOL) or above["name"] == CODE:
            broken(f"{REGISTRY!r} is not under its tool, but under {above and above['name']!r}")

    failures = [span["name"] for span in spans if _failed(span)]
    if turn.failed_code is not None and failures.count(CODE) > turn.failed_code:
        broken(f"{failures.count(CODE)} code runs are errors, but {turn.failed_code} failed")
    # The tools themselves: see check_tools(). A failed model call can fail everything above it.
    wrong = [name for name in failures if not name.startswith((CHAT, TOOL, REGISTRY))]
    if wrong and not report.model:
        broken(f"the turn succeeded, but these are errors: {wrong}")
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
        names = Counter(s["name"] for s in spans if s["traceId"] == extra)
        total.broken.append(f"a trace that belongs to no turn, one turn must be one trace: {dict(names)}")
    for turn in turns:
        report = check_turn(turn, [s for s in spans if s["traceId"] == turn.trace_id])
        total.broken += report.broken
        total.model += report.model
    return total


def check_tools(ran: Counter, spans: list[dict]) -> list[str]:
    """``ran``: name -> how often, as the tools or their server logged it."""
    recorded = Counter(s["name"].removeprefix(TOOL) for s in spans if s["name"].startswith(TOOL))
    return [
        f"tool {name!r} ran {count} times, but {recorded[name]} spans arrived"
        for name, count in ran.items()
        if recorded[name] != count
    ]


def _texts(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def _fragments(private: Iterable[str]) -> set[str]:
    """The lines that cannot be there by chance: a name or a number alone can also be a public attribute."""
    lines = {line.strip() for text in private for line in text.splitlines()}
    return {line for line in lines if len(line) >= 20 and " " in line}


def check_content(private: Iterable[str], requests: Iterable[str]) -> list[str]:
    """With content off: no line of a private text in anything received, traces, metrics and logs."""
    received = {text for request in requests for text in _texts(json.loads(request))}
    leaked = [line for line in _fragments(private) if any(line in text for text in received)]
    return [f"content is off, but this arrived: {line[:80]!r}" for line in leaked]
