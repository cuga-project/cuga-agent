"""``trace_rules.py`` finds each kind of broken trace. It needs no collector; the marker brings it into the same job."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import nullcontext
from functools import partial
from pathlib import Path

import httpx
import pytest

from .trace_rules import NO_ANSWER, Turn, check_content, check_tools, check_turns, is_agent, read_spans

pytestmark = [pytest.mark.e2e, pytest.mark.otel_collector]

QUESTION, ANSWER = "Where is my order 4711 now?", "It waits at the harbour\nof the city of Rotterdam."


def _span(span_id: str, name: str, parent: str, **more) -> dict:
    return {"traceId": "t", "spanId": span_id, "name": name, "parentSpanId": parent, "attributes": {}, **more}


def _good() -> dict[str, dict]:
    usage = {
        "gen_ai.request.model": "m",
        "gen_ai.usage.input_tokens": "3",
        "gen_ai.usage.output_tokens": "4",
    }
    spans = [
        _span("root", "POST /stream", "caller"),
        _span("agent", "invoke_agent CugaAgent", "root", attributes={"gen_ai.agent.name": "CugaAgent"}),
        _span("node", "cuga.node CugaSupervisor", "agent"),
        _span("delegate", "execute_tool delegate_to_crm", "node"),
        _span("inner", "invoke_agent crm", "delegate", attributes={"gen_ai.agent.name": "crm"}),
        _span("chat", "chat m", "inner", attributes=usage),
        _span("code", "execute_tool execute_code", "inner"),
        _span("tool", "execute_tool lookup", "code"),
        _span("registry", "POST /functions/call", "tool"),
    ]
    return {span["spanId"]: span for span in spans}


def _check(spans: dict[str, dict], **more):
    turn = Turn("turn", [QUESTION, ANSWER], **{"trace_id": "t", "parent": "caller", "failed_code": 0, **more})
    report = check_turns([turn], list(spans.values()))
    report.broken += check_tools(Counter({"lookup": 1}), list(spans.values()))
    return report


def test_a_good_turn():
    report = _check(_good())
    assert not report.broken and not report.model
    assert not _check(_good(), trace_id=None).broken


FAILED = {"status": {"code": 2}}


@pytest.mark.parametrize(
    ("span", "change", "expected"),
    [
        ("registry", None, None),  # only the log of the registry knows: see stability_traces.py
        ("registry", {"parentSpanId": "code"}, "not under its tool"),
        ("chat", {"traceId": "other"}, "belongs to no turn"),
        ("node", None, "orphan"),
        ("agent", {"parentSpanId": ""}, "one root"),
        ("node", {"name": "cuga.node sandbox"}, "not in the list"),
        ("delegate", {"parentSpanId": "root"}, "one top-level agent"),
        # Agents: the one that was asked, and one for each delegation or spawn.
        ("node", {"name": "invoke_agent ChatAgent"}, "no agent ran"),
        ("inner", None, "ran no agent"),
        ("inner", {"parentSpanId": "node"}, "no agent ran"),
        ("inner", {"name": "invoke_agent CugaAgent"}, "not the name of its delegation"),
        ("inner", {"attributes": {"gen_ai.agent.name": "CugaAgent"}}, "not the name of its delegation"),
        ("agent", {"name": "invoke_agent"}, "not the configured name"),
        ("agent", {"attributes": {}}, "not the configured name"),
        ("delegate", {"name": "execute_tool spawn_agent"}, "not the default name of a spawned agent"),
        ("chat", {"attributes": {"gen_ai.usage.input_tokens": "3"}}, "no model name"),
        (
            "chat",
            {"attributes": {"gen_ai.request.model": "m", "gen_ai.usage.input_tokens": "3"}},
            "no output",
        ),
        (
            "chat",
            {"attributes": {"gen_ai.request.model": "m", "gen_ai.usage.output_tokens": "0"}},
            "no input",
        ),
        ("chat", None, "no model call"),
        ("chat", FAILED, "without error.type"),
        ("node", FAILED, "but these are errors"),
        ("code", FAILED, "but 0 failed"),
        ("tool", {"name": "execute_tool other"}, "0 spans arrived"),
        ("registry", {"name": "execute_tool lookup"}, "2 spans arrived"),
    ],
)
def test_a_broken_trace_is_found(span, change, expected):
    spans = _good()
    if change is None:
        del spans[span]
    else:
        spans[span] = {**spans[span], **change}
    broken = _check(spans).broken
    assert any(expected in text for text in broken) if expected else not broken, broken


def test_checks_reviews_and_hooks():
    spans = _good()
    extra = {
        "policy": ("policy_check", {"cuga.policy.stage": "tool"}),
        "review": ("review reflection", {"gen_ai.evaluation.name": "reflection"}),
        "hook": ("run_hook after_plan", {"cuga.hook.name": "after_plan", "cuga.hook.class": "Watch"}),
    }
    for span_id, (name, attributes) in extra.items():
        attributes = {"gen_ai.operation.name": name.split(" ")[0], **attributes}
        spans[span_id] = _span(span_id, name, "node", attributes=attributes)
    assert not _check(spans).broken
    for span_id, (name, _) in extra.items():
        failed = {**spans, span_id: {**spans[span_id], **FAILED}}
        assert not _check(failed).broken  # the turn goes on
        operation = {"gen_ai.operation.name": name.split(" ")[0]}
        assert "does not say" in str(
            _check({**spans, span_id: {**spans[span_id], "attributes": operation}}).broken
        )
        other = {**spans[span_id]["attributes"], "gen_ai.operation.name": "x"}
        assert "another operation" in str(
            _check({**spans, span_id: {**spans[span_id], "attributes": other}}).broken
        )


def test_no_trace_at_all():
    assert "no span arrived" in str(_check({}).broken) and "no span arrived" in str(
        _check({}, trace_id=None).broken
    )


def test_a_failure_of_the_model_is_not_a_broken_trace():
    spans = _good()
    spans["chat"] = {**spans["chat"], **FAILED, "attributes": {"error.type": "RateLimitError"}}
    spans["node"] = {**spans["node"], **FAILED}
    report = _check(spans, answered=False)
    assert not report.broken and "RateLimitError" in report.model[0] and "no answer" in report.model[1]


def test_an_empty_answer_of_the_model_is_not_a_broken_trace():
    spans = _good()
    usage = {**spans["chat"]["attributes"], "gen_ai.usage.output_tokens": "0"}
    spans["empty"] = _span("empty", "chat m", "inner", attributes=usage)
    report = _check(spans, answered=False)
    assert not report.broken and "empty answer" in report.model[0]
    report = _check(spans)  # CUGA asked once more, or answered with the last output
    assert not report.broken and "empty answer" in report.model[0]
    # It is no excuse for an error, and the tokens must be reported.
    assert "but these are errors" in str(_check({**spans, "node": {**spans["node"], **FAILED}}).broken)
    del usage["gen_ai.usage.output_tokens"]
    for answered in (True, False):
        assert "no output tokens" in str(_check(spans, answered=answered).broken)


def test_one_call_of_each_conversation_must_have_output_tokens():
    good, nothing = _good(), "no model call of the conversation"
    empty = {**good["chat"], "attributes": {**good["chat"]["attributes"], "gen_ai.usage.output_tokens": "0"}}
    spans = {**good, "chat": empty}
    assert nothing in str(_check(spans).broken)
    assert not _check(spans, answered=False).broken  # the model can say nothing at all
    # After the only good call failed, the answer can be the text of the error.
    failed = _span("failed", "chat m", "inner", **FAILED, attributes={"error.type": "RateLimitError"})
    assert not _check({**spans, "failed": failed}).broken

    # The notice of the step limit is no answer of the model, and a cancelled call does not tell its tokens.
    assert nothing not in str(_check({**spans, "agent": _stopped(good["agent"])}, step_limit=True).broken)
    assert not _check(spans, no_answer=True).broken
    stopped = {"gen_ai.request.model": "m", "cuga.outcome": "cancelled"}
    cancelled = _span("cancelled", "chat m", "inner", attributes=stopped)
    assert not _check({**spans, "cancelled": cancelled}).broken

    def of(conversation, trace_id, some):
        def attributes(span):
            more = {"gen_ai.conversation.id": conversation} if is_agent(span) and conversation else {}
            return {**span["attributes"], **more}

        return [{**span, "traceId": trace_id, "attributes": attributes(span)} for span in some]

    # A later turn is answered with the output of an earlier one.
    turns = [Turn(name, [], trace_id=name, parent="caller") for name in ("t", "later")]
    first, later = of("one", "t", good.values()), of("one", "later", spans.values())
    assert not check_turns(turns, [*first, *later]).broken
    assert nothing in str(check_turns(turns, [*of("one", "t", spans.values()), *later]).broken)
    # But not with the output of another conversation. Without an ID, a turn is a conversation of its own.
    for conversation in ("two", None):
        (broken,) = check_turns(turns, [*first, *of(conversation, "later", spans.values())]).broken
        assert broken.startswith("later: ") and nothing in broken

    # A cancelled call excuses only its own turn.
    both = [*of("one", "t", [*spans.values(), cancelled]), *later]
    assert nothing in str(check_turns(turns, both).broken)
    turns[1].answered = False
    assert not check_turns(turns, both).broken


def _stopped(span: dict, error: str = "step_limit") -> dict:
    return {**span, **FAILED, "attributes": {**span["attributes"], "error.type": error}}


def test_an_agent_at_its_step_limit_is_not_a_broken_trace():
    good, wrong = _good(), "but these are errors"
    spans = {**good, "agent": _stopped(good["agent"])}
    report, no_error = _check(spans, step_limit=True), "but the agent is no error"
    assert not report.broken and not report.model
    assert wrong in str(_check(spans).broken)  # the answer is not the notice
    # The answer can be that of a sub-agent, so this is only a line in the report.
    report = _check(good, step_limit=True)
    assert not report.broken and no_error in report.model[0] and not report.model_failed
    for span in (_stopped(good["agent"], "RuntimeError"), {**good["agent"], **FAILED}):
        assert wrong in str(_check({**good, "agent": span}, step_limit=True).broken)
    for name in ("root", "node"):  # only an agent has a step limit
        assert wrong in str(_check({**spans, name: _stopped(good[name])}, step_limit=True).broken)


def test_a_sub_agent_at_its_step_limit_is_not_a_broken_trace():
    good, wrong = _good(), "but these are errors"
    spans = {**good, "inner": _stopped(good["inner"])}
    report = _check(spans)  # its supervisor goes on
    assert not report.broken and not report.model_failed
    assert report.model == ["turn: a sub-agent stopped at its step limit"]
    spawned = {**spans["inner"], "name": "invoke_agent CugaAgent"}
    spawned["attributes"] = {**spawned["attributes"], "gen_ai.agent.name": "CugaAgent"}
    spawn = {**good["delegate"], "name": "execute_tool spawn_agent"}
    assert not _check({**good, "delegate": spawn, "inner": spawned}).broken
    assert wrong in str(_check({**good, "inner": _stopped(good["inner"], "RuntimeError")}).broken)
    assert wrong in str(_check({**spans, "inner": {**spans["inner"], "parentSpanId": "node"}}).broken)
    assert wrong in str(_check({**spans, "agent": _stopped(good["agent"])}).broken)


def test_the_notice_of_the_step_limit(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import stability_traces
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import STEP_LIMIT_MESSAGE_PREFIX

    monkeypatch.setattr(stability_traces, "TURNS", tmp_path / "turns.jsonl")
    notice = f"{STEP_LIMIT_MESSAGE_PREFIX}70) reached. "
    for answer, expected in (
        (notice, True),
        (ANSWER, False),
        (f"It said: {notice}", False),
        ("No answer found", False),
    ):
        turn = {"trace_id": "t", "span_id": "caller", "test": "test_it", "class": "Tests", "stack": "crm"}
        events = [{"event": "Answer", "data": answer}]
        stability_traces.TURNS.write_text(json.dumps({**turn, "question": QUESTION, "events": events}) + "\n")
        ((found,),) = stability_traces._turns().values()
        assert found.step_limit == expected and found.no_answer == (answer in NO_ANSWER), answer


@pytest.mark.parametrize(
    ("sent", "no_answer"),
    [
        ("Done.", True),
        (json.dumps({"data": "Done.", "variables": {}, "active_policies": []}), False),
        (json.dumps({"data": "No answer found", "variables": {}, "active_policies": []}), True),
        (json.dumps({"rows": 1}), False),
    ],
    ids=["text of the server", "answer of the agent", "text of the agent loop", "an object"],
)
async def test_done_can_be_an_answer(sent, no_answer, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import stability_traces
    from cuga.backend.cuga_graph.utils.agent_loop import StreamEvent
    from system_tests.e2e import base_test

    body = StreamEvent(name="Answer", data=sent).format()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    monkeypatch.setattr(base_test.httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    monkeypatch.setattr(stability_traces, "TURNS", tmp_path / "turns.jsonl")
    monkeypatch.setenv("CUGA_STABILITY_TURNS_FILE", str(stability_traces.TURNS))
    await base_test.BaseTestServerStream().run_task(QUESTION)
    ((turn,),) = stability_traces._turns().values()
    assert turn.answered and turn.no_answer == no_answer


def test_the_server_still_has_the_texts_for_no_answer():
    folder = Path(__file__).parents[3] / "src" / "cuga" / "backend"
    files = ("cuga_graph/nodes/cuga_lite/cuga_lite_node.py", "server/main.py")
    files += ("cuga_graph/nodes/cuga_supervisor/cuga_supervisor_node.py",)
    sources = "".join((folder / file).read_text(encoding="utf-8") for file in files)
    assert not [text for text in NO_ANSWER if f'"{text}"' not in sources]


def test_private_text_is_found_anywhere():
    def request(value: dict) -> str:
        attributes = [{"key": "k", "value": value}, {"key": "n", "value": {"intValue": "4711"}}]
        span = {"name": "s", "attributes": attributes}
        return json.dumps({"resourceSpans": [{"resource": {}, "scopeSpans": [{"spans": [span]}]}]})

    private = [QUESTION, ANSWER, "lookup", "4711"]
    assert not check_content(private, [request({"stringValue": "lookup"})])
    for text in (f'say "{QUESTION}"', ANSWER, "x\nof the city of Rotterdam."):
        values = {"arrayValue": {"values": [{"stringValue": text}]}}
        assert check_content(private, [request({"stringValue": "x"}), request(values)]), text
    # Only a known name of an attribute is shown: any other key, also one inside an attribute or a log, can be private.
    nested = {"kvlistValue": {"values": [{"key": QUESTION, "value": {"stringValue": ANSWER}}]}}
    known = request(nested).replace('"k"', '"gen_ai.tool.name"')
    assert "'gen_ai.tool.name'" in str(check_content(private, [known]))
    for name in ("exception.message", "exception.stacktrace", "url.full"):
        assert f"{name!r}" in str(check_content(private, [request(nested).replace('"k"', f'"{name}"')]))
    log = json.dumps({"resourceLogs": [{"scopeLogs": [{"logRecords": [{"body": nested}]}]}]})
    for sent in (known, log, request(nested), request(nested).replace('"k"', json.dumps(QUESTION))):
        (*_, leak) = check_content(private, [sent])
        assert leak and QUESTION not in str(check_content(private, [sent]))
    assert read_spans([request({"stringValue": "x"})])[0]["attributes"] == {"k": "x", "n": "4711"}


def test_the_name_of_the_agent_that_was_asked():
    spans = _good()
    assert "not the configured name" in str(_check(spans, agent="Desk").broken)
    spans["agent"] = {
        **spans["agent"],
        "name": "invoke_agent Desk",
        "attributes": {"gen_ai.agent.name": "Desk"},
    }
    assert not _check(spans, agent="Desk").broken


def test_mistakes_of_the_model_are_not_broken_traces():
    # A call with a wrong argument stops before the registry, which then logs nothing.
    spans = _good()
    spans["wrong"] = _span("wrong", "execute_tool lookup", "code", **FAILED)
    assert not _check(spans).broken
    # A call that failed in the registry did run.
    spans["tool"] = {**spans["tool"], **FAILED}
    assert not _check(spans).broken
    del spans["registry"]
    assert "0 spans arrived" in str(_check(spans).broken)
    # A call that was cancelled before it reached the registry.
    spans = _good()
    spans["late"] = _span("late", "execute_tool lookup", "code", attributes={"cuga.outcome": "cancelled"})
    assert not _check(spans).broken
    spans["tool"]["attributes"]["cuga.outcome"] = "cancelled"  # this one did reach it
    assert not _check(spans).broken
    # A delegation that failed before its agent started.
    spans = _good()
    spans["wrong"] = _span("wrong", "execute_tool delegate_to_crm", "node", **FAILED)
    assert not _check(spans).broken


@pytest.mark.parametrize(("outcome", "says"), [("unknown", "has no end"), ("cancelled", "was cancelled")])
def test_a_model_call_without_an_end_is_not_a_broken_trace(outcome, says):
    spans = _good()
    attributes = {"gen_ai.request.model": "m", "cuga.outcome": outcome}
    spans["late"] = _span("late", "chat m", "node", attributes=attributes)
    report = _check(spans)
    assert not report.broken and says in report.model[0]
    del attributes["cuga.outcome"]  # it ended
    assert "no output tokens" in str(_check(spans).broken)
    attributes["cuga.outcome"] = outcome
    if outcome == "cancelled":  # no failure, so no excuse for an error
        assert "but these are errors" in str(_check({**spans, "node": {**spans["node"], **FAILED}}).broken)
    # But an answer needs one that ended.
    spans["chat"]["attributes"]["cuga.outcome"] = outcome
    assert "no model call that ended" in str(_check(spans).broken)
    assert not _check(spans, answered=False).broken
    # When the model failed, the application can answer with the text of the error.
    spans["chat"] = {**spans["chat"], **FAILED, "attributes": {"error.type": "RateLimitError"}}
    assert not _check(spans).broken
    # A delegation that was cancelled before its agent started.
    spans = _good()
    del spans["inner"], spans["chat"], spans["code"], spans["tool"], spans["registry"]
    spans["delegate"]["attributes"] = {"cuga.outcome": "cancelled"}
    assert "ran no agent" not in str(_check(spans, answered=False).broken)


CODE = {"code": "print(await lookup())", "execution_output": ""}
GOOD, BAD = (
    {"code": "", "execution_output": text} for text in ("[4711]", "Error during execution: invalid syntax")
)


@pytest.mark.parametrize(
    ("events", "at_most"),
    [
        ([CODE, BAD, CODE, CODE, GOOD], 2),  # the second run ended with an exception: no event has its output
        ([CODE, GOOD, CODE, GOOD], 0),
        ([CODE, GOOD, CODE], 1),  # the last run paused, or ended with an exception
        ([CODE, CODE, CODE, GOOD], 2),
        ([GOOD, CODE], 1),  # an output without its code before it hides no other run
        ([], 0),
    ],
)
def test_a_code_run_without_an_output_may_have_failed(events, at_most, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import stability_traces

    monkeypatch.setattr(stability_traces, "TURNS", tmp_path / "turns.jsonl")
    # The question and the answer are CodeAgent events too, with a text as data.
    sent = [{"event": "CodeAgent", "data": data} for data in (QUESTION, *events, ANSWER)]
    turn = {"trace_id": "t", "span_id": "caller", "test": "test_it", "class": "Tests", "stack": "crm"}
    entry = {
        **turn,
        "question": QUESTION,
        "events": [*sent, {"event": "Answer", "data": ANSWER}],
        "complete": True,
    }
    stability_traces.TURNS.write_text(json.dumps(entry) + "\n")
    ((turn,),) = stability_traces._turns().values()

    spans = _good()
    del spans["code"]
    spans["tool"]["parentSpanId"] = "inner"
    for failed in range(at_most + 2):
        broken = _check(spans, failed_code=turn.failed_code).broken
        expected = [f"turn: {failed} code runs are errors, but {at_most} failed"] if failed > at_most else []
        assert broken == expected
        spans[f"code{failed}"] = _span(f"code{failed}", "execute_tool execute_code", "inner", **FAILED)


@pytest.mark.parametrize(
    ("error", "failed_code"), [(None, 0), (httpx.ReadError("broken"), None), (ValueError("broken"), None)]
)
async def test_a_turn_whose_stream_broke_does_not_count_code_runs(error, failed_code, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import stability_traces
    from system_tests.e2e import base_test

    async def stream():
        for data in (CODE, GOOD):
            yield f"event: CodeAgent\ndata: {json.dumps(data)}\n\n".encode()
        if error:
            raise error

    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=stream()))
    monkeypatch.setattr(base_test.httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    monkeypatch.setattr(stability_traces, "TURNS", tmp_path / "turns.jsonl")
    monkeypatch.setenv("CUGA_STABILITY_TURNS_FILE", str(stability_traces.TURNS))
    # Only a RequestError lets the test go on, with a line for the end of the turn.
    with pytest.raises(Exception, match="broken") if isinstance(error, ValueError) else nullcontext():
        await base_test.BaseTestServerStream().run_task(QUESTION)
    ((turn,),) = stability_traces._turns().values()
    assert turn.failed_code == failed_code

    # The other rules still run.
    spans = _good()
    spans["code"] |= FAILED
    spans["agent"]["name"] = "invoke_agent"
    broken = str(_check(spans, failed_code=turn.failed_code).broken)
    assert "not the configured name" in broken and ("code runs" in broken) == (error is None)


def test_the_report_that_ci_uploads_has_no_values(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import stability_traces

    folder, logs = tmp_path / "traces", tmp_path / "logs"
    folder.mkdir()
    monkeypatch.setattr(stability_traces, "FOLDER", folder)
    monkeypatch.setattr(stability_traces, "TURNS", folder / "turns.jsonl")
    monkeypatch.setattr(stability_traces, "CONTAINER", folder / "container")
    monkeypatch.setattr(stability_traces, "LOGS", logs)
    private = {
        "server.address": "model.internal",
        "server.port": "8443",
        "url.full": "https://model.internal/v1",
    }
    private |= {"error": "cannot reach https://model.internal with sk-KEY", "answer": ANSWER}
    spans = _good()
    spans["agent"]["name"] = "invoke_agent CRM Agent"
    private[QUESTION] = QUESTION
    for name in ("agent", "chat", "code"):
        spans[name]["attributes"] = {**spans[name]["attributes"], **private}
    del spans["chat"]["attributes"]["gen_ai.usage.input_tokens"]
    spans["chat"]["name"] = "chat MODELNAME"
    for number, parent in enumerate(("root", "", "gone")):  # in the counts, as a second root and as an orphan
        for name in (
            f"GET {QUESTION}",
            f"execute_tool {QUESTION}",
            f"invoke_agent {QUESTION}",
            "chat MODELNAME",
        ):
            spans[f"{number}{name}"] = _span(f"{number}{name}", name, parent, **FAILED)
    spans["extra"] = _span("extra", f"execute_tool {QUESTION}", "") | {"traceId": "other"}
    spans["code"] |= {"status": {"code": 2, "message": private["error"]}}
    sent = []
    for span in spans.values():
        attributes = [{"key": k, "value": {"stringValue": v}} for k, v in span["attributes"].items()]
        sent.append({**span, "attributes": attributes})
    request = {"resourceSpans": [{"resource": {}, "scopeSpans": [{"spans": sent}]}]}
    (folder / "traces.jsonl").write_text(json.dumps(request) + "\n")
    turn = {"trace_id": "t", "span_id": "caller", "test": "test_it", "class": "Tests", "stack": "crm"}
    events = [{"event": "Answer", "data": ANSWER}]
    (folder / "turns.jsonl").write_text(
        json.dumps({**turn, "question": QUESTION, "events": events, "complete": True}) + "\n"
    )

    assert stability_traces.check() == 1
    (report,) = logs.iterdir()  # the job uploads this folder, and nothing else of the traces
    text = report.read_text()
    assert "no input tokens" in text and "content is off" in text and "1 x POST /stream" in text, text
    for shown in (text, capsys.readouterr().out):  # the log of the job is public too
        for value in (*private.values(), *ANSWER.splitlines(), QUESTION, "sk-KEY", "MODELNAME"):
            assert value not in shown, value


def test_the_raw_traces_are_not_in_the_folder_that_ci_uploads(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import stability_traces

    workflow = Path(__file__).parents[3] / ".github" / "workflows" / "stability-tests.yml"
    assert "path: src/system_tests/e2e/logs/" in workflow.read_text()
    assert stability_traces.LOGS.parts[-3:] == ("system_tests", "e2e", "logs")
    assert stability_traces.LOGS not in stability_traces.FOLDER.parents
