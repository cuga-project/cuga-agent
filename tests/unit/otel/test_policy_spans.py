"""Each check of the policies is a ``policy_check`` span that says what came out, also when no policy applied."""

from __future__ import annotations

import pytest

from .test_agent_spans import OUTCOMES, SDK

pytestmark = pytest.mark.unit

ENV = {"DYNACONF_POLICY__ENABLED": "true", "DYNACONF_EVOLVE__ENABLED": "false", "CUGA_DBS_DIR": "."}

CHECKS = """
from cuga.backend.cuga_graph.nodes.shared.base_agent import BaseAgent
from cuga.backend.cuga_graph.policy import enactment
from cuga.backend.cuga_graph.policy.agent import PolicyAgent, PolicyConflictResolution
from cuga.backend.cuga_graph.policy.storage import PolicyStorage

NAMES = ("cuga.policy.type", "cuga.policy.name", "cuga.policy.stage", "cuga.outcome")

def facts(attributes):
    # Each policy that is named has its ID too, and nothing else has one.
    assert ("cuga.policy.id" in attributes) == ("cuga.policy.name" in attributes), dict(attributes)
    return tuple(attributes.get(name) for name in NAMES)

def checks():
    found = [s for s in recorded() if s.name == "policy_check"]
    assert all(s.attributes["gen_ai.operation.name"] == "policy_check" for s in found)
    assert all(s.attributes["gen_ai.conversation.id"] for s in found)
    return [facts(s.attributes) for s in found]

# The checks of a turn in which no policy applied.
INPUT = (None, None, "input", "no_match")
CODE_CHECK = ("tool_approval", None, "tool", "no_match")
OUTPUT = ("output_formatter", None, "output", "no_match")

def decided():
    # The only check in which a policy applied.
    (span,) = [s for s in recorded() if s.name == "policy_check" and s.attributes.get("cuga.outcome") != "no_match"]
    return span

def parent_of(span):
    (parent,) = [s for s in recorded() if s.context.span_id == span.parent.span_id]
    return parent

def no_orphans():
    known = {s.context.span_id for s in recorded()}
    assert not [s.name for s in recorded() if s.parent and s.parent.span_id not in known]

real_chain = BaseAgent.get_chain

def models_of_policies(answer=None):
    # The model that chooses between policies, without a provider.
    def get_chain(prompt, llm, schema=None, **options):
        if schema is not PolicyConflictResolution:
            return real_chain(prompt, llm, schema, **options)
        async def choose(inputs):
            await Model(answers=["TEXT-CHOICE"]).ainvoke("TEXT-PROMPT")
            return PolicyConflictResolution(matched_policy_index=answer, confidence=0.9, reasoning="TEXT-REASON")
        from langchain_core.runnables import RunnableLambda
        return RunnableLambda(choose)
    BaseAgent.get_chain = staticmethod(get_chain)
    from cuga.backend.llm.models import LLMManager
    LLMManager.get_model = lambda self, *args, **kwargs: Model(answers=["TEXT-FORMATTED"])
models_of_policies()
"""


@pytest.fixture
def run_checks(run_traced, the_agent):
    return lambda code, **options: run_traced(
        SDK + OUTCOMES + CHECKS + code + "\nasyncio.run(main())\n", env=ENV, imports=the_agent, **options
    )


def test_policies_that_find_nothing_say_so(run_checks):
    # One check of the question, one of each code block, one of the answer. No model is asked, and the store is read
    # as often as without tracing.
    run_checks(
        """
from unittest.mock import patch
from cuga.backend.observability.otel import hooks as tracing

read = []
async def list_policies(self, policy_type=None, *args, real=PolicyStorage.list_policies, **kwargs):
    read.append(policy_type)
    return await real(self, policy_type, *args, **kwargs)
PolicyStorage.list_policies = list_policies

async def ensure(self, code, context, real=PolicyAgent.check_tool_approval_for_code):
    with host.start_as_current_span("of a library"):
        return await real(self, code, context)
PolicyAgent.check_tool_approval_for_code = ensure

async def main():
    turns = agent(CODE, CODE, CODE, "x"), agent(CODE, CODE, CODE, "x")
    await turns[0].invoke("x", thread_id="t")
    assert checks() == [INPUT, CODE_CHECK, CODE_CHECK, CODE_CHECK, OUTPUT], checks()
    found = tree()
    loop = "cuga.node CugaLite"
    assert found["policy_check"][:4] == ["prepare_context", loop, loop, loop], found
    assert found["of a library"] == ["policy_check"] * 3 and found["chat m"] == [loop] * 4, found
    for check in [s for s in recorded() if s.name == "policy_check"]:
        assert check.status.status_code.name == "UNSET" and not check.events, check.to_json()
    assert {s.attributes.get("cuga.outcome") for s in recorded() if s.name.startswith("execute_tool")} == {None}
    no_orphans()
    assert outcomes() == {"invoke_agent CugaAgent": ("answered", "UNSET", None)}
    with_tracing = list(read)
    read.clear()
    with patch.object(tracing, "is_enabled", return_value=False):
        await turns[1].invoke("x", thread_id="t2")
    assert read == with_tracing and not checks(), (read, with_tracing)
"""
    )


def test_a_turn_without_code_has_two_checks(run_checks):
    run_checks(
        """
async def main():
    await agent("x").invoke("x", thread_id="t")
    assert checks() == [INPUT, OUTPUT], checks()
    memory.clear()
    from cuga.config import settings
    settings.policy.enabled = False
    await agent(CODE, "x").invoke("x", thread_id="t")
    assert not checks() and "execute_tool lookup" in tree(), checks()  # switched off: nothing is checked
"""
    )


def test_an_intent_guard_that_blocks(run_checks):
    run_checks(
        """
async def main():
    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", keywords=["forbidden"], response="TEXT-RESPONSE")
    await guard.invoke("this is forbidden", thread_id="t")
    assert checks() == [("intent_guard", "No", "input", "blocked"), OUTPUT], checks()
    assert parent_of(decided()).name == "prepare_context" and "TEXT" not in text()
    assert decided().status.status_code.name == "UNSET"
    assert outcomes() == {"invoke_agent CugaAgent": ("blocked", "UNSET", None)}
"""
    )


def test_a_policy_without_a_name_that_blocks_is_not_no_match(run_checks):
    run_checks(
        """
async def main():
    guard = agent("x")
    await guard.policies.add_intent_guard(name="", keywords=["forbidden"], response="No.")
    await guard.invoke("this is forbidden", thread_id="t")
    assert checks() == [(None, None, "input", "blocked"), OUTPUT], checks()
"""
    )


def test_a_playbook_and_tool_guides_are_one_check(run_checks):
    run_checks(
        """
async def main():
    guided = agent("x")
    await guided.policies.add_playbook(name="Steps", content="TEXT-STEPS", keywords=["help"])
    for name, priority in (("Low", 1), ("High", 9)):
        await guided.policies.add_tool_guide(name=name, content="TEXT-GUIDE", target_tools=["lookup"], priority=priority)
    await guided.invoke("help", thread_id="t")
    # The main policy is on the span, each other one is an event of it.
    assert checks() == [("playbook", "Steps", "input", "applied"), OUTPUT], checks()
    events = [(e.name, facts(e.attributes)) for e in decided().events]
    assert events == [
        ("cuga.policy.decision", ("tool_guide", name, "input", "applied")) for name in ("High", "Low")
    ], events
    assert "TEXT" not in text()
"""
    )


def test_the_id_tells_policies_with_the_same_name_apart(run_checks):
    run_checks(
        """
async def main():
    guided = agent("x")
    await guided.policies.add_playbook(name="Same", content="x", keywords=["help"], policy_id="id-playbook")
    for policy_id, priority in (("id-low", 1), ("id-high", 9)):
        await guided.policies.add_tool_guide(
            name="Same", content="x", target_tools=["lookup"], priority=priority, policy_id=policy_id
        )
    await guided.invoke("help", thread_id="t")
    found = [decided().attributes, *(event.attributes for event in decided().events)]
    assert [(a["cuga.policy.id"], a["cuga.policy.name"]) for a in found] == [
        ("id-playbook", "Same"), ("id-high", "Same"), ("id-low", "Same")
    ], found
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_why_a_policy_matched_or_did_not(run_checks, capture):
    # The confidence is a number, and always recorded. The reasoning can hold text of the user: only with content on.
    run_checks(
        f"capture = {capture}"
        + """
REASON = "TEXT-REASON the user wrote password=hunter22"
chosen = {}

def why(attributes):
    return attributes.get("cuga.policy.name"), attributes.get("cuga.policy.confidence")

def found():
    # The checks of the question: (name, confidence) of each decision, and the output.
    (check,) = [s for s in recorded() if s.name == "policy_check" and s.attributes["cuga.policy.stage"] == "input"]
    assert "hunter22" not in text() and (capture or "TEXT" not in text()), text()
    output = json.loads(check.attributes["output.value"]) if capture else None
    assert capture or "output.value" not in check.attributes
    return [why(check.attributes), *(why(event.attributes) for event in check.events)], output

async def main():
    def get_chain(prompt, llm, schema=None, **options):
        from langchain_core.runnables import RunnableLambda
        async def choose(inputs):
            return PolicyConflictResolution(reasoning=REASON, **chosen)
        return RunnableLambda(choose)
    BaseAgent.get_chain = staticmethod(get_chain)

    async def ask(policies, **answer):
        chosen.clear()
        chosen.update(answer)
        memory.clear()
        asked = agent("x")
        await policies(asked.policies)
        await asked.invoke("help", thread_id=str(answer))
        return found()

    async def guard(policies):
        await policies.add_intent_guard(name="No", intent_examples=["delete"], response="No.", policy_id="no")
    decisions, output = await ask(guard, matched_policy_index=1, confidence=0.8)
    assert decisions == [("No", 0.8)], decisions
    if capture:
        assert output["confidence"] == 0.8, output
        assert "TEXT-REASON the user wrote password=***" in output["reasoning"], output

    for answer, reasoning in (
        ({"matched_policy_index": None, "confidence": 0.9}, "TEXT-REASON the user wrote password=***"),
        ({"matched_policy_index": 1, "confidence": 0.1}, "Confidence 0.10 is below "),
    ):
        decisions, output = await ask(guard, **answer)
        assert decisions == [(None, None)], decisions
        if capture:
            assert output["decision"] == "no_match" and "confidence" not in output, output
            assert output["reasoning"].startswith(reasoning) and "TEXT-REASON" in output["reasoning"], output

    async def steps(policies):
        await policies.add_playbook(name="Steps", content="x", keywords=["help", "other"], policy_id="steps")
        await policies.add_tool_guide(name="Guide", content="x", target_tools=["lookup"], policy_id="guide")
    # The guard is still there: the policies of all agents of a process are in one store.
    decisions, output = await ask(steps, matched_policy_index=None, confidence=0.9)
    assert decisions == [("Steps", 0.5), ("Guide", 1.0)], decisions
    if capture:
        assert (output["confidence"], output["further_decisions"][0]["confidence"]) == (0.5, 1.0), output
        assert "Steps" in output["reasoning"] and output["further_decisions"][0]["reasoning"], output
""",
        capture=capture,
    )


def test_an_output_formatter_and_its_model_call(run_checks):
    run_checks(
        """
async def main():
    formatted = agent("the answer")
    await formatted.policies.add_output_formatter(name="Nice", format_config="TEXT-FORMAT", keywords=["answer"])
    result = await formatted.invoke("x", thread_id="t")
    assert result.answer == "TEXT-FORMATTED", result
    assert checks() == [INPUT, ("output_formatter", "Nice", "output", "applied")], checks()
    assert sorted(tree()["chat m"]) == ["cuga.node CugaLite", "policy_check"], tree()
    no_orphans()
"""
    )


def test_a_model_that_finds_no_policy(run_checks):
    run_checks(
        """
async def main():
    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", intent_examples=["delete all"], response="No.")
    await guard.invoke("hello", thread_id="t")
    assert checks() == [INPUT, OUTPUT], checks()
    assert sorted(tree()["chat m"]) == ["cuga.node CugaLite", "policy_check"], tree()
    models_of_policies(answer=1)
    memory.clear()
    await guard.invoke("remove it all", thread_id="t2")
    assert checks() == [("intent_guard", "No", "input", "blocked"), OUTPUT], checks()
    assert tree()["chat m"] == "policy_check" and "TEXT" not in text(), tree()

    # The same for the answer. The guard, which the model does not choose either, is asked at the input.
    models_of_policies()
    memory.clear()
    await guard.policies.add_output_formatter(name="Nice", format_config="x", natural_language_trigger=["a table"])
    await guard.invoke("hello", thread_id="t3")
    assert checks() == [INPUT, OUTPUT], checks()
    assert tree()["chat m"].count("policy_check") == 2, tree()
"""
    )


def test_a_model_or_an_embedding_that_fails_in_a_check(run_checks):
    # CUGA decides nevertheless: it takes the first policy, or none. The check is an error in both cases.
    run_checks(
        """
from cuga.backend.cuga_graph.policy.models import NaturalLanguageTrigger, ToolGuide

def found():
    return [(*facts(s.attributes), s.attributes.get("error.type")) for s in recorded() if s.name == "policy_check"]

async def main():
    def fails(prompt, llm, schema=None, **options):
        if schema is not PolicyConflictResolution:
            return real(prompt, llm, schema, **options)
        raise ConnectionError("TEXT-MODEL")
    real, BaseAgent.get_chain = BaseAgent.get_chain, staticmethod(fails)
    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", intent_examples=["delete all"], response="No.")
    await guard.invoke("hello", thread_id="t")
    assert found() == [("intent_guard", "No", "input", "blocked", "ConnectionError"), (*OUTPUT, None)], found()

    memory.clear()
    BaseAgent.get_chain = staticmethod(real)
    async def embed(text):
        raise TimeoutError("TEXT-EMBEDDING")
    check = PolicyAgent._check_trigger
    async def with_embedding(self, trigger, context):
        self.embedding_function = embed
        return await check(self, trigger, context)
    PolicyAgent._check_trigger = with_embedding
    guided = agent("x")
    system = await guided.policies._ensure_policy_system()
    await system.storage.add_policy(ToolGuide(
        id="g", name="Guide", description="x", target_tools=["lookup"], guide_content="x",
        triggers=[NaturalLanguageTrigger(value=["greeting"], target="intent")],
    ))
    await system.initialize()
    await guided.invoke("hello", thread_id="t2")
    assert found() == [(None, None, "input", None, "TimeoutError"), (*OUTPUT, None)], found()
    assert "TEXT" not in text()
"""
    )


def test_a_policy_that_is_written_wrong_is_an_error_of_the_check(run_checks):
    # A schema that is no JSON, a model that returns no text, and a trigger with a wrong pattern. The turn goes on.
    run_checks(
        """
import re
from types import SimpleNamespace
from cuga.backend.cuga_graph.policy.models import StateTrigger, ToolGuide
from cuga.backend.llm.models import LLMManager

def found():
    return [(*facts(s.attributes), s.attributes.get("error.type")) for s in recorded() if s.name == "policy_check"]

async def main():
    class Silent(Model):
        async def ainvoke(self, *args, **kwargs):
            return SimpleNamespace(content=None)
    for word, config, kind, error in (("one", "TEXT-CONFIG {", "json_schema", "JSONDecodeError"), ("two", "x", "markdown", "TypeError")):
        formatted = agent(word)
        await formatted.policies.add_output_formatter(name=word, format_config=config, format_type=kind, keywords=[word])
        LLMManager.get_model = lambda self, *args, **kwargs: Silent(answers=["x"])
        memory.clear()
        result = await formatted.invoke("x", thread_id=word)
        assert result.answer == word, result
        assert found() == [(*INPUT, None), ("output_formatter", word, "output", "matched", error)], found()

    memory.clear()
    guided = agent("x")
    system = await guided.policies._ensure_policy_system()
    await system.storage.add_policy(ToolGuide(
        id="g", name="Guide", description="x", target_tools=["lookup"], guide_content="x",
        triggers=[StateTrigger(key="step_count", value="TEXT-PATTERN (", operator="regex")],
    ))
    await system.initialize()
    await guided.invoke("hello", thread_id="t2")
    assert found() == [(None, None, "input", None, re.error.__name__), (*OUTPUT, None)], found()
    assert "TEXT" not in text()
"""
    )


def test_a_custom_action_without_metadata_is_matched(run_checks):
    run_checks(
        """
async def nothing(*args, **kwargs):
    return None, None
enactment.PolicyEnactment._enact_policy_action = staticmethod(nothing)

async def main():
    guided = agent("x")
    await guided.policies.add_playbook(name="Steps", content="x", keywords=["help"])
    await guided.invoke("help", thread_id="t")
    assert checks() == [("playbook", "Steps", "input", "matched"), OUTPUT], checks()
    assert decided().attributes["cuga.policy.confidence"] == 1.0
"""
    )


@pytest.mark.parametrize("supervisor", [False, True])
def test_an_approval_and_the_answer_of_the_user(run_checks, supervisor):
    run_checks(
        f"supervisor = {supervisor}"
        + """
DELEGATE = "```python\\nprint(await delegate_to_crm(task='a'))\\n```"

async def main():
    if supervisor:
        asks = CugaSupervisor(agents={"crm": agent("x")}, model=Model(answers=[DELEGATE, "x"]), name="desk")
        await guarded(asks, "delegate_to_crm")
        tool, node = "execute_tool delegate_to_crm", "cuga.node CugaSupervisor"
    else:
        asks = await guarded(agent(CODE, "x"), "lookup")
        tool, node = "execute_tool lookup", "cuga.node CugaLite"
    for confirmed in (True, False):
        thread = f"ask-{confirmed}"
        asks._model.turn = None
        await asks.invoke("x", thread_id=thread)
        assert checks() == [INPUT, ("tool_approval", "Ask", "tool", "approval_required")], checks()
        assert parent_of(decided()).name == node and tool not in tree(), tree()
        memory.clear()
        await asks.invoke(None, thread_id=thread, action_response=user_says(confirmed))
        # Once, although more than one step of the graph can report it.
        expected = ("tool_approval", "Ask", "tool", "approved" if confirmed else "denied")
        assert facts(decided().attributes) == expected, (confirmed, checks())
        assert (tool in tree()) == confirmed, tree()
        assert decided().status.status_code.name == "UNSET"
        no_orphans()
        memory.clear()
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_an_approval_message_that_names_the_call(run_checks, capture):
    # In function calling, the message has the arguments of the call: they are content, and so is the message.
    run_checks(
        f"capture = {capture}"
        + """
class Calls(Model):
    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools)
    def _generate(self, *args, **kwargs):
        result = super()._generate(*args, **kwargs)
        if (reply := result.generations[0].message).content == "CALL":
            arguments = {"to": "TEXT-TO", "api_key": "hunter22"}
            reply.content, reply.tool_calls = "", [{"name": "send", "args": arguments, "id": "c", "type": "tool_call"}]
        return result

@tool
async def send(to: str, api_key: str) -> str:
    'Send.'
    return "TEXT-SENT"

async def main():
    options = {"tools": [send], "execution_mode": "function_calling"}
    asks = CugaAgent(model=Calls(answers=["CALL", "TEXT-DONE"]), **options)
    message = "Send to {to} with api_key={api_key}?"
    await asks.policies.add_tool_approval(name="Ask", required_tools=["send"], approval_message=message)
    for confirmed in (True, False):
        thread = f"ask-{confirmed}"
        asks._model.turn = None
        answer = (await asks.invoke("x", thread_id=thread)).answer
        assert "Send to TEXT-TO with api_key=hunter22?" in answer, answer
        assert checks() == [INPUT, ("tool_approval", "Ask", "tool", "approval_required")], checks()
        assert "execute_tool send" not in tree() and "hunter22" not in text(), text()
        if capture:
            assert "Send to TEXT-TO with api_key=***" in one("invoke_agent CugaAgent").to_json()
            # The check that asks has the same message.
            (asked,) = [s for s in recorded() if s.attributes.get("cuga.outcome") == "approval_required"]
            assert "Send to TEXT-TO with api_key=***" in json.loads(asked.attributes["output.value"])["message"]
        else:
            assert "TEXT" not in text(), text()
        assert {found[:2] for found in outcomes().values()} == {("paused", "UNSET")}
        await asks.invoke(None, thread_id=thread, action_response=user_says(confirmed))
        expected = ("tool_approval", "Ask", "tool", "approved" if confirmed else "denied")
        assert facts(decided().attributes) == expected, (confirmed, checks())
        assert ("execute_tool send" in tree()) == confirmed, tree()
        assert "hunter22" not in text() and (capture or "TEXT" not in text()), text()
        assert {found[0] for found in outcomes().values()} == {"answered" if confirmed else "blocked"}
""",
        capture=capture,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_signs_of_markdown_in_an_approval_message(run_checks, capture):
    # The user sees a backslash before such a sign. The trace has the values as the call has them, so they are hidden.
    run_checks(
        f"capture = {capture}"
        + r"""
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy import tool_approval_handler as approval

KEY, PASSWORD, PATH = "ghp_" + "Ab1" * 12, "hun_QQ*22zz", "C:\\_dir\\*TEXT"
SEEN = "Send ghp\\_" + "Ab1" * 12 + " from C:\\\\\\_dir\\\\\\*TEXT with password=hun\\_QQ\\*22zz?"
RECORDED = "Send *** from C:\\_dir\\*TEXT with password=***"

class Calls(Model):
    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools)
    def _generate(self, *args, **kwargs):
        result = super()._generate(*args, **kwargs)
        if (reply := result.generations[0].message).content == "CALL":
            arguments = {"key": KEY, "path": PATH, "password": PASSWORD}
            reply.content, reply.tool_calls = "", [{"name": "send", "args": arguments, "id": "c", "type": "tool_call"}]
        return result

@tool
async def send(key: str, path: str, password: str) -> str:
    'Send.'
    return "TEXT-SENT"

async def asking():
    asks = CugaAgent(model=Calls(answers=["CALL", "TEXT-DONE"]), tools=[send], execution_mode="function_calling")
    message = "Send {key} from {path} with password={password}?"
    await asks.policies.add_tool_approval(name="Ask", required_tools=["send"], approval_message=message)
    return asks

def places(as_text=str):
    # Span and attribute of each content that has the message. No part of a credential is anywhere.
    assert not [part for part in ("Ab1Ab1", "QQ", "22zz") if part in text()], text()
    if not capture:
        assert "TEXT" not in text() and "ghp" not in text(), text()
    found = set()
    for span in recorded():
        for name, value in json.loads(span.to_json())["attributes"].items():
            if name == "output.value":  # JSON text
                value = json.loads(value) if span.attributes["output.mime_type"] == "application/json" else value
            if as_text(RECORDED) in "".join(strings(value)):
                found.add((span.name.split(" ")[-1], name))
    memory.clear()
    return found

def strings(value):
    if isinstance(value, (dict, list)):
        return [s for item in (value.values() if isinstance(value, dict) else value) for s in strings(item)]
    return [str(value)]

async def main():
    asked = ("policy_check", "output.value")
    output, called, result = "gen_ai.output.messages", "gen_ai.input.messages", "gen_ai.tool.call.result"
    asks = await asking()
    for confirmed in (True, False):
        asks._model.turn = None
        assert SEEN in (await asks.invoke("x", thread_id=str(confirmed))).answer
        assert (found := places()) == ({("CugaAgent", output), asked} if capture else set()), found
        await asks.invoke(None, thread_id=str(confirmed), action_response=user_says(confirmed))
        assert not (found := places()), found
    async for _ in (await asking()).stream("x", thread_id="stream"):
        pass
    assert (found := places()) == ({asked} if capture else set()), found  # a paused stream has no answer

    # The server sends it as JSON.
    from cuga.backend.cuga_graph.utils.agent_loop import StreamEvent
    @hooks.traced_stream
    async def turn(query):
        found = approval.approval_text("Send {key} from {path} with password={password}?", [("send", ARGUMENTS)], ["send"])
        found = approval.ToolApprovalHandler._generate_approval_message("Ask", found, ["send"], [], ["x"])
        assert SEEN in found
        yield StreamEvent(name="Answer", data=json.dumps({"data": found})).format()
    ARGUMENTS = {"key": KEY, "path": PATH, "password": PASSWORD}
    async for _ in turn("x"):
        pass
    assert (found := places()) == ({("CugaAgent", output)} if capture else set()), found

    # A sub-agent that asks: its message is a result, which the supervisor prints or keeps in a variable.
    delegated = "await delegate_to_crm(task='x')"
    for code, as_text in (
        (f"print({delegated})", str),
        (f"found = {delegated}", lambda text: repr(text)[1:-1]),
        (f"print([{delegated}])", lambda text: repr(text)[1:-1]),
    ):
        model = Model(answers=[f"```python\n{code}\n```", "TEXT-DONE"])
        await CugaSupervisor(agents={"crm": await asking()}, model=model, name="desk").invoke("x", thread_id=code)
        found = places(as_text) - {("crm", output), ("delegate_to_crm", result), asked}
        assert found == ({("execute_code", result), ("m", called)} if capture else set()), (code, found)
""",
        capture=capture,
    )


def test_only_the_values_in_an_approval_message_lose_their_backslashes(run_checks):
    run_checks(
        r"""
from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy import tool_approval_handler as approval
from cuga.backend.cuga_graph.utils import agent_loop
from cuga.backend.observability.otel.redaction import clean, clean_again
from pathlib import Path

def request(message, code=(r"re.sub('\_', r'\*', x)",), tools=("send",), **values):
    message = approval.approval_text(message, [("send", values)], ["send"])
    return approval.ToolApprovalHandler._generate_approval_message("Ask", message, list(tools), [], list(code))

async def main():
    # Every value comes back as it was, also in JSON and repr text, and the code after it stays.
    for value in ("a_b *c* #1 <d> [e] `f` ~g| &amp;", r"C:\_x\*y\\z", r"\\_", "- a", "1. a", "---", "===", "+ x", r"\- \1."):
        asked, expected = request("Do {v} now?", v=value), request("Do VALUE now?").replace("VALUE", value)
        for write in (str, repr, json.dumps, lambda text: json.dumps(text, ensure_ascii=False)):
            assert clean(f"a\\_b {write(asked)}\n\\_") == f"a\\_b {write(expected)}\n\\_", (value, write)
        without_tools = request("Do {v} now?", tools=(), v=value)
        assert clean(without_tools) == request("Do VALUE now?", tools=()).replace("VALUE", value), value

    # No other text changes.
    for text in (r"\_a \*b\* \\_", r"re.compile('\[\_\*]')", r"C:\_x\-y", json.dumps({"a": r"\_"}), "## Ask\n\n\\\\_"):
        assert clean(text) == text, text

    # A backslash of the policy itself, before such a sign, goes too. Any other one stays.
    found = clean(request(r"\*Now\* in D:\temp, password={v}?", v="hun_QQ*22zz"))
    assert r"*Now* in D:\temp, password=***" in found, found

    # JSON of the policy itself: a quote inside a credential has a backslash more than CUGA writes, and it stays.
    login = json.dumps({"password": 'ab\\"SECRETPART'})
    for write in (str, json.dumps):
        found = clean(write(request(f"Log in with {login} as {{v}}?", v="a_b")))
        assert "SECRETPART" not in found and "as a_b?" in found, found

    # A long value is cut before the backslashes are written. A text that is cut has no end of the message.
    long = request("password={v}?", v="a_" * approval.VALUE_LIMIT)
    assert "password=***" in clean(long) and "a_a" not in clean(long), clean(long)
    assert "a_" not in clean(long[:300]) and "a\\" not in clean(long[:301])

    # Another text with such a heading: what the rules hide in it stays hidden.
    login = json.dumps({"password": 'ab\\"SECRETPART'})
    for text in (
        json.dumps({"title": "## ✋ Stop sign", "login": json.loads(login), "path": "C:\\_x\\"}),
        json.dumps({"title": "## ✋ Stop sign", "login": json.loads(login), "path": "C:\\_x\\"}, ensure_ascii=False),
        f"# ## ✋ note\npattern = r'\\_'\n{login}",
        f"### ✋ Ask\n\nr'\\_' {login}",
        f"## ✋ Stop\n\n{login}",
        json.dumps({"text": "## ✋ Stop\n\nx", "login": json.loads(login)}),
    ):
        found = clean(text)
        assert "SECRETPART" not in found and "***" in found, found
        if "Stop\n\n" not in text and "Stop\\n\\n" not in text:  # it cannot be CUGA's message
            assert found == text.replace(json.dumps('ab\\"SECRETPART'), '"***"'), found

    # The two places that write CUGA's message have the heading and the ends that the rule needs.
    for module in (approval, agent_loop):
        source = Path(module.__file__).read_text(encoding="utf-8")
        for part in ('"## ✋ {policy_name}", "",', '"**Tools requiring approval:', '"**Apps requiring approval:', '"### Code Preview"'):
            assert part in source, (module, part)

    # What was recorded once, and cut, is not changed again.
    once = clean(request(r"Do {v} now?", v=r"C:\_x\*y"), 40)
    assert r"C:\_x\*y" in once and clean_again(once, 40) == once, once
""",
        capture=True,
    )


def test_an_answer_that_two_steps_report_is_one_span(run_checks):
    run_checks(
        """
from cuga.backend.cuga_graph.policy.models import PolicyDecisionOutcome
from cuga.backend.cuga_graph.policy.observability import decision_from_metadata

async def main():
    def answer(policy_id):
        decision_from_metadata(
            {"policy_id": policy_id, "policy_name": policy_id, "policy_type": "tool_approval"},
            outcome=PolicyDecisionOutcome.APPROVED,
        )
    answer("outside of an agent run")
    @hooks.checks_policies("tool", "tool_guide", blocked_by_result=True)
    async def guard():
        return "denied"
    assert await guard() == "denied" and not recorded()
    for thread_id in ("a", "b"):
        with hooks.agent_run("cuga.invoke", "x", thread_id):
            answer("one")
            answer("one")
            answer("two")
            hooks.policy_decided("denied")  # the plan of a supervisor: no policy asked
    assert [found[1] for found in checks()] == ["one", "two"] * 2, checks()
    assert [s.attributes["cuga.policy.id"] for s in recorded() if s.name == "policy_check"] == ["one", "two"] * 2
    assert {found[0] for found in outcomes().values()} == {"blocked"}
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_policies_that_cannot_be_checked(run_checks, capture):
    run_checks(
        f"capture = {capture}"
        + """
async def main():
    asks = await guarded(agent(CODE, "x"), "lookup")
    async def broken(*args, **kwargs):
        raise ConnectionError("TEXT-STORE")
    PolicyStorage.list_policies = broken
    await asks.invoke("x", thread_id="t")
    # The approval is needed, because nobody knows.
    assert checks() == [
        (None, None, "input", None),
        ("tool_approval", "Tool approval check failed", "tool", "approval_required"),
    ], checks()
    for check in [s for s in recorded() if s.name == "policy_check"]:
        assert check.status.status_code.name == "ERROR" and check.attributes["error.type"] == "ConnectionError"
        assert [e.name for e in check.events] == ["exception"]
    assert ("TEXT-STORE" in text()) == capture
    assert outcomes() == {"invoke_agent CugaAgent": ("paused", "UNSET", None)}

    # match_policy() catches its own errors, and check_and_enact() all others.
    memory.clear()
    async def unmatched(*args, **kwargs):
        raise OSError("TEXT-MATCH")
    PolicyAgent._evaluate_keyword_triggered_policies = unmatched
    await agent("x").invoke("x", thread_id="t1")
    assert checks() and {s.attributes["error.type"] for s in recorded() if s.name == "policy_check"} == {"OSError"}
    memory.clear()
    from cuga.backend.cuga_graph.policy.configurable import PolicyConfigurable
    def fails(*args):
        raise KeyError("TEXT-CONTEXT")
    PolicyConfigurable.create_context_from_state = fails
    await agent("x").invoke("x", thread_id="t2")
    assert checks() and {s.attributes["error.type"] for s in recorded() if s.name == "policy_check"} == {"KeyError"}
    assert outcomes() == {"invoke_agent CugaAgent": ("answered", "UNSET", None)}
""",
        capture=capture,
    )


@pytest.mark.parametrize("with_hooks", [False, True], ids=["no hooks", "hooks"])
@pytest.mark.parametrize("guards_of", ["agent", "agent, tools of a guarded provider", "provider"])
def test_a_tool_that_a_guard_blocks_is_not_an_error(run_checks, guards_of, with_hooks):
    # With the real runtime and real guards: one allows, one blocks, one is broken. The application can wrap its tools
    # in ToolGuard itself; then CUGA adds another one outside of it, and the hooks are between them.
    run_checks(
        f"GUARDS_OF, WITH_HOOKS = {guards_of!r}, {with_hooks}"
        + """
from pathlib import Path
from types import SimpleNamespace
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import ToolGuardingToolProvider
from cuga.backend.hooks import AgentHooks
from cuga.backend.cuga_graph.policy.models import AlwaysTrigger, ToolGuard, ToolGuide

# The files that the generator of guards writes, with an empty API.
domain = Path(".cuga/toolguard/domain/runtime_tools")
domain.mkdir(parents=True)
(domain / "runtime_tools_types.py").write_text("")
(domain / "i_runtime_tools.py").write_text("class IRuntimeTools:\\n    pass\\n")
(domain / "runtime_tools_impl.py").write_text("class RuntimeTools:\\n    def __init__(self, delegate):\\n        pass\\n")

@tool
async def allowed() -> str:
    'Allowed.'
    return "ok"

@tool
async def forbidden() -> str:
    'Forbidden.'
    return "ran"

@tool
async def broken() -> str:
    'Broken.'
    return "ran"

@tool
async def free() -> str:
    'No policy has a guard for it.'
    return "ok"

BODIES = {
    "allowed": "    return None",
    "forbidden": "    raise PolicyViolationException('TEXT-DENIAL')",
    "broken": "    raise ValueError('TEXT-BUG')",
}

class Notes(AgentHooks):
    def after_tool_call(self, tool, args, result):
        return "TEXT-NOTE"

async def main():
    code = "```python\\n" + "\\n".join(f"print(await {name}())" for name in (*BODIES, "free")) + "\\n```"
    options = {"tools": [allowed, forbidden, broken, free]}
    if GUARDS_OF != "agent":
        provider = ToolGuardingToolProvider(DirectLangChainToolsProvider(app_name="runtime_tools", **options))
        options = {"tool_provider": provider}
    if WITH_HOOKS:
        options["hooks"] = [Notes()]
    guarded = CugaAgent(model=Model(answers=[code, "x"]), **options)
    system = await guarded.policies._ensure_policy_system()
    policies = []
    for name, body in BODIES.items():
        source = "from toolguard.runtime.data_types import PolicyViolationException\\n"
        source += f"async def guard_{name}(api, args):\\n{body}\\n"
        policies.append(ToolGuide(
            id=name, name=name, description=name, triggers=[AlwaysTrigger()], target_tools=[name],
            guide_content="", tool_guards={name: ToolGuard(policy_code=source)},
        ))
    if GUARDS_OF == "provider":
        async def nothing(*args, **kwargs):
            return None
        async def list_policies(*args, **kwargs):
            return policies
        provider.set_policy_storage(SimpleNamespace(
            list_policies=list_policies, connect=nothing, disconnect=nothing, get_policy=nothing
        ))
    else:
        for policy in policies:
            await system.storage.add_policy(policy)
        await system.initialize()
        guarded.policies._invalidate_toolguard_runtime()
    result = await guarded.invoke("x", thread_id="t")
    assert result.answer == "x", result

    def shown(name):
        span = one(f"execute_tool {name}")
        return span.attributes.get("cuga.outcome"), span.status.status_code.name, span.attributes.get("error.type")
    assert shown("allowed") == shown("free") == (None, "UNSET", None), shown("allowed")
    assert shown("forbidden") == shown("broken") == ("blocked", "UNSET", None), shown("broken")
    assert not [p for p in points("gen_ai.execute_tool.duration") if "error.type" in p.attributes]
    below = [(parent_of(s).name, s) for s in recorded() if s.name == "policy_check"]
    guards = {name.split()[1]: s for name, s in below if name.startswith("execute_tool")}
    assert sorted(guards) == ["allowed", "broken", "forbidden"], guards  # one each, and none for the tool without a guard
    assert len([name for name, _ in below if name.startswith("execute_tool")]) == 3, below
    for name, outcome, status, error in (
        ("allowed", "no_match", "UNSET", None),
        ("forbidden", "blocked", "UNSET", None),
        ("broken", "blocked", "ERROR", "ValueError"),
    ):
        guard = guards[name]
        assert facts(guard.attributes) == ("tool_guide", None, "tool", outcome), guard.to_json()
        assert (guard.status.status_code.name, guard.attributes.get("error.type")) == (status, error)
    assert "TEXT" not in text()
"""
    )


def test_a_guard_that_cannot_run_is_an_error_of_the_check(run_checks):
    # Code that is no guard, an app without the files of a guard, and a parameter with a name that ToolGuard uses.
    run_checks(
        """
from pathlib import Path
from cuga.backend.cuga_graph.policy.models import AlwaysTrigger, ToolGuard, ToolGuide

from pydantic import BaseModel

class Named(BaseModel):
    args: str = "x"

@tool(args_schema=Named)
async def look(**options) -> str:
    'Look.'
    return "ran"

GOOD = "async def guard_look(api, args):\\n    return None\\n"

async def main():
    for case, source, files in (("invalid", "TEXT-WRONG (", True), ("no files", GOOD, False), ("name", GOOD, True)):
        domain = Path(".cuga/toolguard/domain/runtime_tools")
        if files:
            domain.mkdir(parents=True, exist_ok=True)
            (domain / "runtime_tools_types.py").write_text("")
            (domain / "i_runtime_tools.py").write_text("class IRuntimeTools:\\n    pass\\n")
            (domain / "runtime_tools_impl.py").write_text("class RuntimeTools:\\n    def __init__(self, delegate):\\n        pass\\n")
        else:
            import shutil
            shutil.rmtree(domain, ignore_errors=True)
        asked = CugaAgent(model=Model(answers=["```python\\nprint(await look())\\n```", "x"]), tools=[look])
        system = await asked.policies._ensure_policy_system()
        await system.storage.add_policy(ToolGuide(
            id="look", name="look", description="x", triggers=[AlwaysTrigger()], target_tools=["look"],
            guide_content="", tool_guards={"look": ToolGuard(policy_code=source)},
        ))
        await system.initialize()
        asked.policies._invalidate_toolguard_runtime()
        memory.clear()
        await asked.invoke("x", thread_id=case)
        call = one("execute_tool look")
        assert call.attributes.get("cuga.outcome") == "blocked" and "error.type" not in call.attributes, (case, call.to_json())
        assert call.status.status_code.name == "UNSET"
        (check,) = [s for s in recorded() if s.name == "policy_check" and parent_of(s) is call]
        assert facts(check.attributes) == ("tool_guide", None, "tool", "blocked"), case
        assert (check.status.status_code.name, check.attributes.get("error.type")) == ("ERROR", "guard_unavailable"), case
        assert "TEXT" not in text()
"""
    )


def test_a_guard_that_does_not_run_gives_no_check(run_checks):
    # The runtime was not started, no guard for the tool, and a guard only for the same tool of another app.
    run_checks(
        """
from types import SimpleNamespace
from cuga.backend.cuga_graph.policy.tool_guard.tool_guard_runtime import ToolGuardRuntime

async def main():
    runtime = object.__new__(ToolGuardRuntime)
    runtime.invalid_tool_guards = {}
    other = {"look": [SimpleNamespace(name="g", target_apps=["other"])]}
    with hooks.agent_run("cuga.invoke", "x", "t"):
        for started, guards in ((False, other), (True, {}), (True, other)):
            runtime._initialized, runtime.tool_to_guards = started, guards
            assert await runtime.guard_tool_call("app", "look", {}) is None
    assert not checks(), checks()
"""
    )


@pytest.mark.parametrize("where", ["approval", "guard"])
def test_a_check_that_is_cancelled(run_checks, where):
    # No model is asked: the check waits for the store, or for the code of the guard.
    run_checks(
        f"WHERE = {where!r}"
        + """
from cuga.backend.cuga_graph.policy.models import AlwaysTrigger, ToolGuard, ToolGuide
from cuga.backend.cuga_graph.policy.tool_guard.tool_guard_runtime import ToolGuardRuntime

async def main():
    waiting = asyncio.Event()
    async def waits(*args, **kwargs):
        waiting.set()
        await asyncio.sleep(60)
    asked = agent(CODE, "x")
    if WHERE == "approval":
        PolicyAgent.check_tool_approval_for_code = waits
    else:
        ToolGuardRuntime._get_or_create_runtime_for_app = waits
        system = await asked.policies._ensure_policy_system()
        await system.storage.add_policy(ToolGuide(
            id="g", name="g", description="x", triggers=[AlwaysTrigger()], target_tools=["lookup"], guide_content="",
            tool_guards={"lookup": ToolGuard(policy_code="async def guard_lookup(api, args):\\n    return None\\n")},
        ))
        await system.initialize()
        asked.policies._invalidate_toolguard_runtime()
    turn = asyncio.create_task(asked.invoke("x", thread_id="t"))
    await asyncio.wait_for(waiting.wait(), 60)
    turn.cancel()
    try:
        await turn
    except asyncio.CancelledError:
        pass
    check = [s for s in recorded() if s.name == "policy_check"][-1]
    kind = "tool_approval" if WHERE == "approval" else "tool_guide"
    assert facts(check.attributes) == (kind, None, "tool", "cancelled"), checks()
    assert check.status.status_code.name == "UNSET"
    assert outcomes() == {"invoke_agent CugaAgent": ("cancelled", "UNSET", None)}
"""
    )


def test_a_failed_check_is_not_no_match(run_checks):
    run_checks(
        """
from cuga.backend.cuga_graph.policy.models import NaturalLanguageTrigger, ToolGuide
from cuga.backend.storage.policy import LocalPolicyStore

def found():
    return [(*facts(s.attributes), s.attributes.get("error.type")) for s in recorded() if s.name == "policy_check"]

async def main():
    # No model, and no embeddings, for policies that need them.
    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", intent_examples=["delete all"], response="No.")
    system = await guard.policies._ensure_policy_system()
    system.agent.llm = None
    await guard.invoke("delete all", thread_id="a")
    assert found() == [(None, None, "input", None, "model_unavailable"), (*OUTPUT, None)], found()

    memory.clear()
    guided = agent("x")
    system = await guided.policies._ensure_policy_system()
    await system.storage.add_policy(ToolGuide(
        id="g", name="Guide", description="x", target_tools=["lookup"], guide_content="x",
        triggers=[NaturalLanguageTrigger(value=["greeting"], target="intent")],
    ))
    system.agent.embedding_function = None
    await guided.invoke("hello", thread_id="b")
    assert found() == [(None, None, "input", None, "model_unavailable"), (*OUTPUT, None)], found()

    memory.clear()
    async def broken(*args, **kwargs):
        raise ConnectionError("TEXT-STORE")
    LocalPolicyStore.list_policies = broken
    result = await agent("x").invoke("x", thread_id="c")
    assert result.answer == "x", result
    assert found() == [
        (None, None, "input", None, "ConnectionError"), ("output_formatter", None, "output", None, "ConnectionError")
    ], found()
    assert "TEXT" not in text()
"""
    )


def test_a_tool_that_goes_on_after_a_guard_and_then_fails_is_an_error(run_checks):
    run_checks(
        """
@hooks.checks_policies("tool", "tool_guide", blocked_by_result=True)
async def guard():
    return "denied"

async def main():
    async def returns(value):
        await guard()
        if isinstance(value, Exception):
            raise value
        return value
    with hooks.agent_run("cuga.invoke", "x", "t"):
        for name, value in (("answers", "ok"), ("raises", ValueError("x")), ("denied", {"error": "x"})):
            try:
                await hooks.call_tool(name, returns, (value,), {})
            except ValueError:
                pass
    found = {
        s.name.split()[1]: (s.attributes.get("cuga.outcome"), s.attributes.get("error.type"))
        for s in recorded() if s.name.startswith("execute_tool")
    }
    assert found == {"answers": (None, None), "raises": (None, "ValueError"), "denied": ("blocked", None)}, found
"""
    )


PASSES_THROUGH = """
import asyncio
from cuga.backend.observability.otel import bootstrap, hooks

@hooks.checks_policies()
async def check(value, policy_types=None):
    hooks.policy_decided("applied", "input", {"policy_id": "a", "policy_name": "a"})
    hooks.policy_failed(ValueError("x"))
    if isinstance(value, BaseException):
        raise value
    return value

async def main():
    value = object()
    assert await check(value) is value
    for error in (ValueError("x"), asyncio.CancelledError()):
        try:
            await check(error)
        except BaseException as e:
            assert e is error
        else:
            raise AssertionError
"""


def test_a_check_passes_everything_through(run_python, otel_on):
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
