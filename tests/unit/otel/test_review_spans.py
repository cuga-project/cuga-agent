"""A step that judges what the agent did is a ``review`` span: its model call does not look like one of the agent."""

from __future__ import annotations

import pytest

from .test_agent_spans import SDK

pytestmark = pytest.mark.unit

FLAGS = "DYNACONF_ADVANCED_FEATURES__"
ENV = {
    "DYNACONF_POLICY__ENABLED": "false",
    "DYNACONF_EVOLVE__ENABLED": "false",
    "CUGA_DBS_DIR": ".",
    f"{FLAGS}REFLECTION_ENABLED": "true",
    f"{FLAGS}PRE_EXECUTE_VERIFY_ENABLED": "true",
    f"{FLAGS}CUGA_LITE_NL_AUTO_CONTINUE": "true",
}

REVIEWS = """
class Numbered(Model):
    # Each answer has an ID, as from a provider: "answer-0", "answer-1" ...
    model_name: str = "gpt-4o"  # the size of its context decides whether there is room for a review

    def _generate(self, *args, **kwargs):
        result = super()._generate(*args, **kwargs)
        result.generations[0].message.id = f"answer-{self.turn}"
        return result

@tool
async def accounts_post(name: str) -> str:
    'Make an account.'
    return "made"

WRITE = "```python\\nprint(await accounts_post(name='x'))\\n```"

def run(*answers, thread_id="t", **options):
    # One model for all calls, in the order of the calls. No provider.
    from cuga.backend.llm.models import LLMManager
    model = Numbered(answers=list(answers))
    LLMManager.get_model = lambda self, *args, **kwargs: model
    result = asyncio.run(CugaAgent(model=model, tools=[accounts_post, lookup], **options).invoke("x", thread_id=thread_id))
    assert model.turn == len(answers) - 1, (model.turn, tree())
    return result

LABEL, TEXT = "gen_ai.evaluation.score.label", "gen_ai.evaluation.explanation"

def reviews():
    # (name, label, the span that was judged, model calls inside), in the order of time
    spans = {s.context.span_id: s for s in recorded()}
    found = []
    for s in sorted(recorded(), key=lambda s: s.start_time):
        if not s.name.startswith("review"):
            continue
        assert s.attributes["gen_ai.operation.name"] == "review" and s.name == f"review {s.attributes['gen_ai.evaluation.name']}"
        assert spans[s.parent.span_id].name == "cuga.node CugaLite" and s.attributes["gen_ai.conversation.id"] == "t"
        (link,), judged = s.links, None
        judged = spans[link.context.span_id]
        assert judged.end_time <= s.start_time
        inside = [c for c in recorded() if c.name.startswith("chat") and c.parent.span_id == s.context.span_id]
        found.append((s.attributes["gen_ai.evaluation.name"], s.attributes.get(LABEL),
                      judged.attributes.get("gen_ai.response.id") or judged.name, len(inside)))
        assert "gen_ai.evaluation.score.value" not in s.attributes
        assert [e.name for e in s.events] == ["exception" if "error.type" in s.attributes else "gen_ai.evaluation.result"]
        for event in s.events if "error.type" not in s.attributes else ():
            shown = {k: v for k, v in s.attributes.items() if k.startswith("gen_ai.evaluation.")}
            if response_id := judged.attributes.get("gen_ai.response.id"):
                shown["gen_ai.response.id"] = response_id
            assert dict(event.attributes) == shown, (event.attributes, shown)
    return found
"""


@pytest.fixture
def run_reviews(run_traced, the_agent):
    return lambda code, env=None, **options: run_traced(
        SDK + REVIEWS + code, env={**ENV, **(env or {})}, imports=the_agent, **options
    )


@pytest.mark.parametrize("capture", [False, True])
def test_the_three_reviews_of_a_turn(run_reviews, capture):
    run_reviews(
        f"capture = {capture}"
        + """
result = run(
    WRITE, "GATE: revise\\nALERT: TEXT-ALERT password=hunter22",  # the code does not run
    WRITE, "GATE: ok",
    "TEXT-ADVICE",
    "We need to search for more.",  # an announcement: no model is asked
    "Done.", '{"auto_continue": false}',
)
assert result.answer == "Done.", result
found = reviews()
assert found == [
    ("pre_execute_verify", "revise", "answer-0", 1),
    ("pre_execute_verify", "ok", "answer-2", 1),
    ("reflection", None, "execute_tool execute_code", 1),
    ("auto_continue", "continue", "answer-5", 0),
    ("auto_continue", "finalize", "answer-6", 1),
], found
# The model calls of the agent itself are not below a review.
assert sorted(tree()["chat m"]) == ["cuga.node CugaLite"] * 4 + [
    "review auto_continue", "review pre_execute_verify", "review pre_execute_verify", "review reflection"
], tree()["chat m"]
texts = [s.attributes.get(TEXT) for s in sorted(recorded(), key=lambda s: s.start_time) if s.name.startswith("review")]
if capture:
    assert texts == ["TEXT-ALERT password=***", None, "TEXT-ADVICE", None, None], texts
    assert "hunter22" not in "".join(s.to_json() for s in recorded() if s.name.startswith("review"))
    # What was judged, and the verdict.
    steps = [s.attributes for s in sorted(recorded(), key=lambda s: s.start_time) if s.name.startswith("review")]
    code = "print(await accounts_post(name='x'))"
    judged = [a["input.value"] for a in steps]
    assert judged[:2] == [code] * 2 and "made" in judged[2], judged
    assert judged[3:] == ["We need to search for more.", "Done."], judged
    assert [a["output.value"] if a["output.mime_type"] == "text/plain" else json.loads(a["output.value"]) for a in steps] == [
        {"verdict": "revise", "explanation": "TEXT-ALERT password=***"}, {"verdict": "ok"}, "TEXT-ADVICE",
        {"verdict": "continue"}, {"verdict": "finalize"},
    ], steps
else:
    assert texts == [None] * 5 and "TEXT" not in text()
    assert not [k for s in recorded() for k in s.attributes if k.startswith(("input.", "output."))]
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
""",
        capture=capture,
    )


def test_the_review_of_an_answer_with_reasoning_has_both(run_reviews):
    # The model of the review gets both.
    run_reviews(
        """
class Thinks(Numbered):
    def _generate(self, *args, **kwargs):
        result = super()._generate(*args, **kwargs)
        reply = result.generations[0].message
        if reply.content == "Done.":
            reply.additional_kwargs["reasoning_content"] = "TEXT-REASON password=hunter22"
        return result

Numbered = Thinks
run("Done.", '{"auto_continue": false}')
review = one("review auto_continue").attributes
assert json.loads(review["input.value"]) == {"content": "Done.", "reasoning": "TEXT-REASON password=***"}, dict(review)
(asked,) = [s for s in recorded() if s.name.startswith("chat") and s.parent.span_id == one("review auto_continue").context.span_id]
assert "TEXT-REASON" in str(json.loads(asked.to_json())["attributes"]["gen_ai.input.messages"])
""",
        capture=True,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_the_user_and_a_known_key_in_checks_reviews_and_hooks(run_reviews, capture):
    run_reviews(
        f"capture = {capture}"
        + """
from cuga.backend.hooks import AgentHooks
from opentelemetry import baggage, context
KEY = "ghp_" + "a1" * 18

class Says(AgentHooks):
    def before_llm_call(self, thread_id):
        return f"TEXT-INJECT {KEY}"

context.attach(baggage.set_baggage("user.id", "USER"))
run(
    WRITE, f"GATE: revise\\nALERT: TEXT-ALERT {KEY}",
    WRITE, "GATE: ok",
    f"TEXT-ADVICE {KEY}",
    "Done.", '{"auto_continue": false}',
    hooks=[Says()],
)
steps = [s for s in recorded() if s.name.startswith(("policy_check", "review", "run_hook"))]
assert {s.name for s in steps} == {
    "policy_check", "review pre_execute_verify", "review reflection", "review auto_continue", "run_hook before_llm_call"
}, tree()
for s in recorded():
    assert s.attributes.get("user.id") == ("USER" if capture else None), s.to_json()
found = "".join(s.to_json() for s in steps)
assert KEY not in found
for words in ("TEXT-INJECT ***", "TEXT-ALERT ***", "TEXT-ADVICE ***"):
    assert (words in found) == capture, (words, found)
assert capture or not [word for word in ("USER", "TEXT", KEY) if word in text()]
""",
        env={"DYNACONF_POLICY__ENABLED": "true"},
        capture=capture,
    )


def test_reviews_that_pass_without_a_model_are_not_in_the_trace(run_reviews):
    # The code calls no tool, and nobody asks whether the answer is final.
    run_reviews(
        """
run("```python\\nprint(1)\\n```", "TEXT-ADVICE", "Done.")
assert reviews() == [("reflection", None, "execute_tool execute_code", 1)], reviews()
""",
        env={f"{FLAGS}CUGA_LITE_NL_AUTO_CONTINUE": "false"},
    )


def test_a_correction_is_a_retry(run_reviews):
    run_reviews(
        """
claim = "I cannot continue because the tools are not available."
run(claim, '{"auto_continue": false}', "Done.", '{"auto_continue": false}')
assert reviews() == [
    ("auto_continue", "retry", "answer-0", 1), ("auto_continue", "finalize", "answer-2", 1),
], reviews()
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import BLOCKED_CLAIM_CORRECTION
sent = [s.attributes.get(TEXT) for s in recorded() if s.name.startswith("review") and s.attributes[LABEL] == "retry"]
assert sent == [BLOCKED_CLAIM_CORRECTION], sent
""",
        capture=True,
    )


def test_a_review_whose_model_fails(run_reviews):
    # The code runs without the review, as without tracing. The failure is on the span of the model call.
    run_reviews(
        """
run(WRITE, ConnectionError("TEXT-VERIFY"), ConnectionError("TEXT-REFLECT"), "Done.", ConnectionError("TEXT-CONTINUE"))
found = reviews()
assert found == [
    ("pre_execute_verify", "unknown", "answer-0", 1),
    ("reflection", None, "execute_tool execute_code", 1),
    ("auto_continue", "finalize", "answer-3", 1),
], found
failed = {s.name: s.status.status_code.name for s in recorded() if s.name != "chat m"}
# Only reflection raises the error; the two others answer nevertheless.
assert {name for name, status in failed.items() if status == "ERROR"} == {"review reflection"}, failed
review = one("review reflection")
assert review.attributes["error.type"] == "ConnectionError"
assert "TEXT" not in text() and one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "answered"
"""
    )


@pytest.mark.parametrize("mode", ["codeact", "function_calling"])
def test_the_code_in_the_error_of_a_model_call_is_judged_there(run_reviews, mode):
    # The provider rejects a call and sends it back in the error. CUGA runs it: the failed model call wrote the code.
    run_reviews(
        f"MODE = {mode!r}"
        + """
class Rejected(Exception):
    def __init__(self):
        super().__init__("rejected")
        call = {"name": "accounts_post", "arguments": {"name": "x"}}
        self.body = {"error": {"code": "tool_use_failed", "failed_generation": json.dumps(call)}}

from cuga.backend.llm.models import LLMManager
model = Numbered(answers=[WRITE, "GATE: revise\\nALERT: x", Rejected(), "GATE: ok", "x", "Done.", '{"auto_continue": false}'])
if MODE == "function_calling":
    Numbered.bind_tools = lambda self, tools, **options: self.bind(tools=[{"name": t.name} for t in tools])
    model.answers = model.answers[2:]
LLMManager.get_model = lambda self, *args, **kwargs: model
asyncio.run(CugaAgent(model=model, tools=[accounts_post], execution_mode=MODE).invoke("x", thread_id="t"))
by_id = {s.context.span_id: s for s in recorded()}
last = [s for s in recorded() if s.name == "review pre_execute_verify"][-1]
(link,) = last.links
judged = by_id[link.context.span_id]
assert judged.name == "chat m" and judged.status.status_code.name == "ERROR", judged.to_json()
assert "execute_tool accounts_post" in tree(), tree()
"""
    )


def test_the_model_call_of_a_review_is_not_judged_by_the_next_one(run_reviews):
    run_reviews(
        """
async def main():
    model = Numbered(answers=["x", "y"])
    async def judge():
        return bool((await model.ainvoke("x")).content)
    with hooks.agent_run("cuga.invoke", "x", "t"):
        token = spans.attach(loop := spans.open_run("step", "cuga.node CugaLite", {}, name="CugaLiteSubgraph"))
        await model.ainvoke("x")
        await hooks.review("auto_continue", judge())
        await hooks.review("auto_continue", judge())
        spans.detach(token)
        spans.end_run(loop)

asyncio.run(main())
assert [found[2] for found in reviews()] == ["answer-0"] * 2, reviews()
"""
    )


PASSES_THROUGH = """
import asyncio
from cuga.backend.observability.otel import bootstrap, hooks

async def judge(value):
    if isinstance(value, BaseException):
        raise value
    return value

async def main():
    for name in ("reflection", "pre_execute_verify", "auto_continue", "unknown"):
        value = object()
        assert await hooks.review(name, judge(value)) is value
        for error in (ValueError("x"), asyncio.CancelledError()):
            try:
                await hooks.review(name, judge(error))
            except BaseException as e:
                assert e is error
            else:
                raise AssertionError
"""


def test_a_review_passes_everything_through(run_python, otel_on):
    # test_import_check.py has the same with tracing off.
    run_python(
        PASSES_THROUGH
        + """
assert bootstrap.init_otel() is True
asyncio.run(main())
async def in_agent():
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await main()
asyncio.run(in_agent())
""",
        otel_on,
    )
