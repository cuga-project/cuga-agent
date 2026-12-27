"""``trace_rules.py`` finds each kind of broken trace. It needs no collector; the marker brings it into the same job."""

from __future__ import annotations

import json
from collections import Counter

import pytest

from .trace_rules import Turn, check_content, check_tools, check_turns, read_spans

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
        _span("agent", "invoke_agent CugaAgent", "root"),
        _span("node", "cuga.node sandbox", "agent"),
        _span("inner", "invoke_agent CugaLite", "node"),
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
        ("node", {"parentSpanId": "root"}, "one top-level agent"),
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
    assert read_spans([request({"stringValue": "x"})])[0]["attributes"] == {"k": "x", "n": "4711"}
