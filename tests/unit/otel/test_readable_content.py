"""What a person reads in a trace: the two forms of messages and tool data, and the input and output of each step."""

from __future__ import annotations

import json

import pytest

from cuga.backend.observability.otel.redaction import JsonText, clean, clean_again, json_text

from .test_agent_spans import OUTCOMES, SDK
from .test_policy_spans import CHECKS, ENV

pytestmark = pytest.mark.unit

VALUES = """
def values(name):
    # (input, output) of the steps with this name, in the order of time. JSON text is read.
    found = []
    for s in sorted(recorded(), key=lambda s: s.start_time):
        if s.name == name:
            pair = []
            for side in ("input", "output"):
                value, kind = s.attributes.get(side + ".value"), s.attributes.get(side + ".mime_type")
                assert (value is None) == (kind is None) and kind in (None, "text/plain", "application/json"), s.to_json()
                assert value is None or isinstance(value, str), s.to_json()
                pair.append(json.loads(value) if kind == "application/json" else value)
            found.append(tuple(pair))
    return found
"""


@pytest.fixture
def run_steps(run_traced, the_agent):
    return lambda code, **options: run_traced(
        SDK + OUTCOMES + CHECKS + VALUES + code + "\nasyncio.run(main())\n",
        **{"env": ENV, "imports": the_agent, "capture": True, **options},
    )


def test_keys_are_hidden_and_texts_are_cut_before_the_json_text_is_made():
    # In JSON text, the line break is an escape, and the rules for a value on the next line do not see it.
    value = {
        "note": "api_key:\n  SECRET",
        "long": "שלום " * 200,
        "password": ["SECRET"],
        "n": [1, None, True],
    }
    text = json_text(clean(value, 256))
    found = json.loads(text)
    assert "SECRET" not in text and found == clean(value, 256)
    assert found["note"] == "api_key:\n  ***" and found["password"] == "***"
    assert len(found["long"]) == 256 and found["long"].endswith("...[truncated]")
    assert "שלום" in text  # not as \\u05e9
    assert len(text) > 256 and clean_again(text, 256) is text  # CUGA's exporter does not cut it again
    assert len(clean_again(str(text), 256)) == 256  # but a text that a library wrote


def test_json_text_is_valid_for_every_number():
    text = json_text(clean({"a": [float("nan"), float("inf"), 1.5], "b": 2**70}))
    assert isinstance(text, JsonText)

    def refuse(name):
        raise AssertionError(name)

    assert json.loads(text, parse_constant=refuse) == {"a": ["nan", "inf", 1.5], "b": str(2**70)}


@pytest.mark.parametrize("max_length", [0, 256])
def test_json_has_the_same_content_as_structured(run_steps, max_length):
    # Also after CUGA's own exporter. The recorder is the provider of a host application, which has no filter.
    run_steps(
        f"MAX = {max_length}"
        + """
from dataclasses import replace
from cuga.backend.observability.otel import bootstrap, export

class Calls(Model):
    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[{"name": t.name, "parameters": {"password": {"type": "string"}}} for t in tools])
    def _generate(self, *args, **kwargs):
        result = super()._generate(*args, **kwargs)
        if (reply := result.generations[0].message).content == "CALL":
            arguments = {"to": "שלום " * 100, "api_key": "SECRET"}
            reply.content, reply.tool_calls = "", [{"name": "send", "args": arguments, "id": "c", "type": "tool_call"}]
        return result

@tool
async def send(to: str, api_key: str) -> dict:
    'Send.'
    return {"sent": [to], "password": "SECRET", "none": None}

NAMES = {
    "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions", "gen_ai.tool.definitions",
    "gen_ai.tool.call.arguments", "gen_ai.tool.call.result",
}

def plain(value):
    # The SDK keeps a list as a tuple, and a mapping as one of its own.
    if hasattr(value, "items"):
        return {key: plain(item) for key, item in value.items()}
    return [plain(item) for item in value] if isinstance(value, (list, tuple)) else value

async def turn(policy):
    memory.clear()
    bootstrap._content = policy
    asks = CugaAgent(model=Calls(answers=["CALL", "שלום"]), tools=[send], execution_mode="function_calling")
    await asks.invoke("שלום " * 100, thread_id="t")
    found = {}
    for sent in (lambda s: s, lambda s: export._filtered(s, policy)):
        rows = []
        for s in sorted(recorded(), key=lambda s: s.start_time):
            if s.name.startswith(("invoke_agent", "chat", "execute_tool")):
                attributes = sent(s).attributes
                rows += [(s.name, name, attributes[name]) for name in sorted(NAMES & set(attributes))]
        found[len(found)] = rows
    assert "SECRET" not in text()
    assert plain(found[0]) == plain(found[1]), found
    return found[0]

async def main():
    policy = bootstrap.content()
    assert policy.as_json and policy.max_length == MAX, policy  # from the setting
    as_text, structured = await turn(policy), await turn(replace(policy, as_json=False))
    assert {name for _, name, _ in structured} == NAMES, structured
    assert not [row for row in structured if isinstance(row[2], str)], structured
    assert not [row for row in as_text if not isinstance(row[2], str)], as_text
    for one_text, one_value in zip(as_text, structured, strict=True):
        assert one_text[:2] == one_value[:2] and json.loads(one_text[2]) == plain(one_value[2]), (one_text, one_value)
    everything = "".join(row[2] for row in as_text)
    assert "שלום" in everything and ("[truncated]" in everything) == bool(MAX)
""",
        env={
            **ENV,
            "DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT": "json",
            "DYNACONF_OBSERVABILITY__OTEL__MAX_CONTENT_LENGTH": str(max_length),
        },
    )


def test_the_input_and_output_of_the_checks_of_an_agent(run_steps):
    run_steps(
        """
NOTHING = {"decision": "no_match"}
NO_POLICY = {**NOTHING, "reasoning": "No policies matched the current context"}
LOOKUP = "print(await lookup())"
BOTH = {"question": "TEXT-QUESTION", "answer": "TEXT-ANSWER"}  # the check of an answer judges both

def why(name, target="intent"):
    return {"confidence": 1.0, "reasoning": f"Keyword-triggered policy '{name}' matched for target '{target}'"}

async def main():
    asked = agent(CODE, "TEXT-ANSWER")
    await asked.invoke("TEXT-QUESTION", thread_id="t")
    assert values("policy_check") == [("TEXT-QUESTION", NO_POLICY), (LOOKUP, NOTHING), (BOTH, NO_POLICY)]
    ((question, prepared),) = values("prepare_context")
    assert question == "TEXT-QUESTION" and prepared["tools"] == ["lookup"] and "Look up." in prepared["prompt"]
    assert values("prepare_final_answer") == [("TEXT-ANSWER", "TEXT-ANSWER")]
    assert values("cuga.node CugaLite") == [(None, None)]  # the agent around it has the same

    memory.clear()  # the next turn of the conversation: its own question
    asked._model.answers, asked._model.turn = ["x"], None
    await asked.invoke("TEXT-SECOND", thread_id="t")
    assert [values(name)[0][0] for name in ("policy_check", "prepare_context")] == ["TEXT-SECOND"] * 2

    memory.clear()
    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", keywords=["forbidden"], response="TEXT-NO password=SECRET", policy_id="id-no")
    await guard.invoke("forbidden", thread_id="blocked")
    blocked = {"decision": "blocked", "policy": "No", "policy_id": "id-no", **why("No"), "message": "TEXT-NO password=***"}
    assert values("policy_check")[0] == ("forbidden", blocked), values("policy_check")
    assert values("prepare_context") == [("forbidden", {"final_answer": "TEXT-NO password=***"})]

    memory.clear()
    guided = agent("answer")
    await guided.policies.add_playbook(name="Steps", content="TEXT-STEPS", keywords=["help"], policy_id="id-steps")
    await guided.policies.add_tool_guide(
        name="Guide", content="TEXT-GUIDE", target_tools=["lookup"], policy_id="id-guide"
    )
    await guided.policies.add_output_formatter(
        name="Nice", format_config="x", keywords=["answer"], policy_id="id-nice"
    )
    await guided.invoke("help", thread_id="guided")
    guide = {"decision": "applied", "policy": "Guide", "policy_id": "id-guide", "confidence": 1.0, "reasoning": "Tool guide policy matched", "guidance": "TEXT-GUIDE"}
    steps = {"decision": "applied", "policy": "Steps", "policy_id": "id-steps", **why("Steps"), "guidance": "TEXT-STEPS"}
    steps["further_decisions"] = [guide]
    formatted = {"decision": "applied", "policy": "Nice", "policy_id": "id-nice", **why("Nice", "agent_response"), "answer": "TEXT-FORMATTED"}
    assert values("policy_check") == [("help", steps), ({"question": "help", "answer": "answer"}, formatted)], values("policy_check")
    assert "SECRET" not in text()
"""
    )


@pytest.mark.parametrize("supervisor", [False, True])
def test_the_input_and_output_of_an_approval(run_steps, supervisor):
    run_steps(
        f"SUPERVISOR = {supervisor}"
        + """
async def main():
    if SUPERVISOR:
        code = "print(await delegate_to_crm(task='x', password='SECRET'))"
        model = Model(answers=[f"```python\\n{code}\\n```", "x"])
        asks = await guarded(CugaSupervisor(agents={"crm": agent("x")}, model=model, name="desk"), "delegate_to_crm")
    else:
        code = "print(await lookup(password='SECRET'))"
        asks = await guarded(agent(f"```python\\n{code}\\n```", "x"), "lookup")
    code = code.replace("SECRET", "***")
    WHY = (1.0, "Generated code uses tools that require approval")
    for confirmed in (True, False):
        asks._model.turn = None
        memory.clear()
        await asks.invoke("TEXT-QUESTION", thread_id=str(confirmed))
        question, (checked, found) = values("policy_check")
        assert question[0] == "TEXT-QUESTION" and question[1]["decision"] == "no_match", question
        assert (found.pop("confidence"), found.pop("reasoning")) == WHY, found
        message, policy_id = found.pop("message"), found["policy_id"]
        assert policy_id in [s.attributes.get("cuga.policy.id") for s in recorded()]
        assert (checked, found) == (code, {"decision": "approval_required", "policy": "Ask", "policy_id": policy_id}), found
        assert message.startswith("## ✋ Ask") and "May I?" in message and code in message, message
        (_, prepared), *_ = values("prepare_context")
        assert ("delegate_to_crm" if SUPERVISOR else "lookup") in prepared["tools"], prepared["tools"]
        assert "SECRET" not in text()
        memory.clear()
        await asks.invoke(None, thread_id=str(confirmed), action_response=user_says(confirmed))
        answer = {"decision": "approved" if confirmed else "denied", "policy": "Ask", "policy_id": policy_id}
        answer |= {"confidence": WHY[0], "reasoning": WHY[1]}
        assert (code, answer) in values("policy_check"), values("policy_check")
        assert "SECRET" not in text()
"""
    )


def test_the_input_and_output_of_checks_that_fail(run_steps):
    run_steps(
        """
async def main():
    asks = await guarded(agent(CODE, "x"), "lookup")
    async def broken(*args, **kwargs):
        raise ConnectionError("TEXT-STORE")
    PolicyStorage.list_policies = broken
    await asks.invoke("TEXT-QUESTION", thread_id="t")
    (question, failed), (code, asked) = values("policy_check")
    why = "Error during policy matching: TEXT-STORE"
    failed_check = {"decision": "failed", "reasoning": why, "error": "ConnectionError"}
    assert (question, failed) == ("TEXT-QUESTION", failed_check), failed
    # Nothing was measured, so there is no confidence.
    assert "confidence" not in asked and "could not be checked" in asked["reasoning"], asked
    assert not [s.name for s in recorded() if "cuga.policy.confidence" in s.attributes]
    assert code == "print(await lookup())" and asked["decision"] == "approval_required", asked
    assert asked["error"] == "ConnectionError" and "needs your approval" in asked["message"], asked
"""
    )


def test_the_input_and_output_of_a_tool_guard(run_steps):
    # Without a guard there is no span, and nobody asks for the input.
    run_steps(
        """
from cuga.backend.observability.otel import bootstrap

read = []
def checked(call):
    read.append(call["name"])
    return {"tool": call["name"], "arguments": call["arguments"]}

@hooks.checks_policies("tool", "tool_guide", checked=checked, blocked_by_result=True)
async def guard(name, arguments, fails=False):
    if name == "free":
        return None
    if name != "late":
        hooks.tool_has_guard()
    if fails:
        hooks.policy_failed(fails)
    return None if name == "allowed" else "TEXT-DENIAL password=SECRET"

async def main():
    arguments = {"to": "TEXT-TO", "api_key": "SECRET"}
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await guard("free", arguments)
        assert not read and not values("policy_check")
        for name, fails in (("allowed", False), ("forbidden", False), ("broken", ValueError("x")), ("late", False)):
            await guard(name, arguments, fails=fails)
        await guard("allowed", arguments, fails="guard_unavailable")
        bootstrap._content = type(bootstrap.content())()  # content off
        await guard("allowed", arguments)
    assert read == ["allowed", "forbidden", "broken", "late", "allowed"], read
    denied = {"decision": "blocked", "message": "TEXT-DENIAL password=***"}
    expected = [
        ("allowed", {"decision": "no_match"}),
        ("forbidden", denied),
        ("broken", {**denied, "error": "ValueError"}),
        ("late", denied),
        ("allowed", {"decision": "failed", "error": "guard_unavailable"}),
    ]
    expected = [({"tool": tool, "arguments": {"to": "TEXT-TO", "api_key": "***"}}, found) for tool, found in expected]
    assert values("policy_check") == [*expected, (None, None)], values("policy_check")
    assert "SECRET" not in text()
"""
    )


def test_a_failure_to_record_a_value_does_not_reach_the_agent(run_steps):
    run_steps(
        """
def fails(call):
    raise KeyError("x")

@hooks.checks_policies("tool", "tool_guide", checked=fails, blocked_by_result=True)
async def guard(result):
    hooks.policy_failed("guard_unavailable")
    return result

async def main():
    with hooks.agent_run("cuga.invoke", "x", "t"):
        assert await guard("denied") == "denied"
        assert values("policy_check")[0][0] is None
        def broken(*args, **kwargs):
            raise RuntimeError("x")
        spans.show = spans._found = broken
        assert await guard(None) is None and await guard("denied") == "denied"
"""
    )


def test_the_guard_of_a_tool_says_which_call_it_checked(run_steps):
    # The real function: ToolGuard has no policy code for the tool that it can load, so it blocks the call.
    run_steps(
        """
from types import SimpleNamespace
from cuga.backend.cuga_graph.policy.tool_guard.tool_guard_runtime import ToolGuardRuntime

async def main():
    runtime = object.__new__(ToolGuardRuntime)
    runtime._initialized = True
    runtime.invalid_tool_guards = {"look": [SimpleNamespace(name="g", target_apps=None)]}
    with hooks.agent_run("cuga.invoke", "x", "t"):
        denial = await runtime.guard_tool_call("app", "look", {"at": "TEXT-AT"})
    found = {"decision": "blocked", "message": denial, "error": "guard_unavailable"}
    assert values("policy_check") == [({"tool": "look", "arguments": {"at": "TEXT-AT"}}, found)], values("policy_check")
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_the_input_and_output_of_the_steps_of_the_server(run_steps, capture):
    # The real steps, for each kind of sender. Never the whole state.
    run_steps(
        f"capture = {capture}"
        + """
from langgraph.graph import END, START, StateGraph
from cuga.backend.cuga_graph.nodes.answer.final_answer import FinalAnswerNode
from cuga.backend.cuga_graph.nodes.answer.final_answer_agent.final_answer_agent import FinalAnswerAgent
from cuga.backend.cuga_graph.nodes.entry_router import EntryRouter
from cuga.backend.cuga_graph.state.agent_state import AgentState

def names():
    return {name for s in recorded() for name in s.attributes if name.startswith(("input.", "output."))}

async def main():
    def next_step(sender, **answers):
        async def step(state):
            return {"sender": sender, **answers}
        return step
    for sender, final_answer, planner_answer, answer in (
        ("CugaLite", "TEXT-RAW", "old", "TEXT-RAW (done)"),
        # The answer of a supervisor is ready: no function is applied to it again.
        ("CugaSupervisor", "", "TEXT-RAW", "TEXT-RAW"),
        # A model writes this one from what the planner says.
        ("BrowserPlannerAgent", "old", "TEXT-RAW", "TEXT-FORMATTED (done)"),
        # No answer: the other field is of an earlier turn.
        ("CugaLite", "", "old", None),
        ("BrowserPlannerAgent", "old", "", "TEXT-FORMATTED (done)"),
    ):
        memory.clear()
        built = StateGraph(AgentState)
        built.add_node("EntryRouter", EntryRouter().node)
        built.add_node("CugaLite", next_step(sender, final_answer=final_answer, last_planner_answer=planner_answer))
        final = FinalAnswerNode(FinalAnswerAgent.create(), answer_function=lambda text: text + " (done)")
        built.add_node("FinalAnswerAgent", final.node)
        built.add_node("CugaSupervisor", next_step(sender))
        built.add_node("CugaBrowser", next_step(sender))
        built.add_edge(START, "EntryRouter")
        built.add_edge("CugaLite", "FinalAnswerAgent")
        built.add_edge("FinalAnswerAgent", END)
        with hooks.agent_run("cuga.invoke", "x", "t"):
            await built.compile().ainvoke(AgentState(input="TEXT-QUESTION", url=""))
        if not capture:
            assert "route" in tree() and not names() and "TEXT" not in text(), text()
            continue
        assert values("route") == [("TEXT-QUESTION", "CugaLite")], values("route")
        raw = "TEXT-RAW" if "TEXT-RAW" in (final_answer, planner_answer) else None
        ((given, final),) = values("prepare_final_answer")
        assert given == raw and (answer is None or final == answer), (sender, given, final)
""",
        capture=capture,
    )


def test_a_step_that_does_not_return_has_only_an_input(run_steps):
    run_steps(
        """
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from cuga.backend.cuga_graph.state.agent_state import AgentState

async def main():
    for error in (GraphInterrupt(), ValueError("x"), None):
        async def prepare(state):
            if error:
                raise error
            return state.model_copy(update={"input": "changed"})  # an object, and nothing of what is recorded
        built = StateGraph(AgentState)
        built.add_node("prepare", prepare)
        built.add_edge(START, "prepare")
        built.add_edge("prepare", END)
        memory.clear()
        with hooks.agent_run("cuga.invoke", "x", "t"):
            try:
                await built.compile().ainvoke(AgentState(input="TEXT-QUESTION", url=""))
            except ValueError as e:
                assert e is error
        assert values("prepare_context") == [("TEXT-QUESTION", None)], (error, values("prepare_context"))
"""
    )


@pytest.mark.parametrize("supervisor", [False, True])
def test_a_turn_is_the_same_when_no_content_can_be_recorded(run_steps, supervisor):
    # Everything that asks for content fails, in each step of a whole turn: the models and the user see no difference.
    run_steps(
        f"SUPERVISOR = {supervisor}"
        + """
from unittest.mock import patch
from cuga.backend.hooks import AgentHooks, HookResult
from cuga.backend.observability.otel import bootstrap

class Watch(AgentHooks):
    def after_tool_call(self, tool, args, result):
        return "TEXT-NOTE"
    def before_reply(self, answer):
        return HookResult(answer=answer + " TEXT-REWRITTEN")

class Listening(Model):
    def _generate(self, messages, *args, **kwargs):
        # Without the prompt: it has the time of day.
        heard.append([str(m.content) for m in messages if m.type != "system"])
        return super()._generate(messages, *args, **kwargs)

heard = []

async def turn(thread_id):
    heard.clear()
    asks = CugaAgent(model=Listening(answers=[CODE, "answer"]), tools=[lookup], hooks=[Watch()])
    if SUPERVISOR:
        delegate = "```python\\nprint(await delegate_to_crm(task='x'))\\n```"
        asks = CugaSupervisor(agents={"crm": asks}, model=Listening(answers=[delegate, "answer"]), name="desk")
    if thread_id == "off":  # all agents of this process have the same store
        await asks.policies.add_playbook(name="Steps", content="TEXT-STEPS", keywords=["help"])
        await asks.policies.add_output_formatter(name="Nice", format_config="x", keywords=["answer"])
    result = await asks.invoke("help", thread_id=thread_id)
    return result.answer, result.error, list(heard)

async def main():
    with patch.object(hooks, "is_enabled", return_value=False):
        expected = await turn("off")
    assert expected[0].startswith("TEXT-FORMATTED") and expected[1] is None and len(expected[2]) > 1, expected
    assert not recorded()
    assert await turn("on") == expected
    names = sorted(s.name for s in recorded())
    assert "input.value" in text() and "output.value" in text()

    def broken(*args, **kwargs):
        raise RuntimeError("TEXT-BROKEN")
    for owner, function in ((spans, "_content"), (bootstrap, "content")):
        memory.clear()
        with patch.object(owner, function, broken):
            assert await turn(function) == expected, function
        assert sorted(s.name for s in recorded()) == names, function  # only the content is missing
        assert "input.value" not in text() and "TEXT-BROKEN" not in text(), text()
"""
    )


LITELLM = """
import time
import litellm
from litellm.integrations.arize.arize import ArizeLogger
from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig
from opentelemetry import trace
from cuga.backend.hooks import AgentHooks
from cuga.backend.observability.otel import bootstrap, export

config = OpenTelemetryConfig(exporter="in_memory")
if CALLBACK == "arize":
    litellm.callbacks, WRITTEN = [ArizeLogger(config=config, callback_name="arize")], ("input.value", "output.value")
elif CALLBACK == "otel":
    litellm.callbacks, WRITTEN = [OpenTelemetry(config=config)], ("gen_ai.input.messages", "gen_ai.output.messages")
written = set()

def ask_a_model(on_this_span=True):
    span = trace.get_current_span()
    question = [{"role": "user", "content": "LIBRARY-PROMPT"}]
    litellm.completion(model="gpt-4o", messages=question, mock_response="LIBRARY-ANSWER")
    if CALLBACK and on_this_span:
        wait_for(lambda: "LIBRARY-ANSWER" in str(span.attributes.get(WRITTEN[1])))
        assert "LIBRARY-PROMPT" in span.attributes[WRITTEN[0]]
        written.add(span.name)

def wait_for(condition):  # litellm writes in the background
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, [s.name for s in recorded()]
        time.sleep(0.02)
"""


@pytest.mark.parametrize("callback", [None, "arize", "otel"])
def test_the_values_of_a_step_are_not_those_of_a_library(run_steps, callback):
    # A callback of litellm writes the prompt and the answer of its model call on the current span. The recorder is the
    # provider of a host application; ``_filtered`` is what CUGA's own exporter sends.
    run_steps(
        f"CALLBACK = {callback!r}"
        + LITELLM
        + """
@tool
async def ask_it(about: str) -> str:
    'Ask.'
    ask_a_model()
    return "TEXT-RESULT"

class Asks(AgentHooks):
    def on_user_message(self, message, thread_id):
        ask_a_model()
    def before_tool_call(self, tool, args):
        ask_a_model()
        raise ValueError("x")  # so it has no output

@hooks.checks_policies(checked=lambda call: call["question"])
async def check(question):
    ask_a_model()

async def main():
    code = "```python\\nprint(await ask_it(about='TEXT-ABOUT'))\\n```"
    asked = CugaAgent(model=Model(answers=[code, "x"]), tools=[ask_it], hooks=[Asks()])
    await asked.invoke("TEXT-QUESTION", thread_id="t")
    with hooks.agent_run("cuga.invoke", "TEXT-SECOND", "second"):
        ask_a_model()
        await check("TEXT-CHECKED")
        await check("")
        # A step that is still open when the agent run ends: nobody reports its end.
        spans.open_run("step", "left", {}, from_callback=True, given=lambda: "TEXT-LEFT").span.set_attributes(
            {"input.value": "LIBRARY-PROMPT", "output.value": "LIBRARY-ANSWER"}
        )
    steps = {"execute_tool ask_it", "run_hook on_user_message", "run_hook before_tool_call", "policy_check"}
    assert not CALLBACK or steps < written, written
    captured = bootstrap.content()
    for s in recorded():
        if s.instrumentation_scope.name != "cuga":  # litellm's own spans are as it wrote them
            continue
        own = {k: v for k, v in s.attributes.items() if export.is_own_name(k)}
        named = {k: v for k, v in s.attributes.items() if k.startswith(("gen_ai.", "input.", "output."))}
        assert "LIBRARY" not in s.to_json(), s.to_json()
        # litellm writes "chat" here.
        assert named.get("gen_ai.operation.name") in (None, s.name.split(" ")[0]), s.to_json()
        if s.name.startswith(("invoke_agent", "chat", "execute_tool", "cuga.node")):
            assert not [k for k in own if k in export._STEP_VALUES and own[k]], (s.name, own)
        sent = {k: v for k, v in export._filtered(s, captured).attributes.items() if export.is_own_name(k)}
        # What a library wrote is empty here, and not sent. An empty text of CUGA itself is.
        assert set(own) - set(sent) == {k for k in own if own[k] == "" and k not in sent}, (sent, own)
        assert not [k for k in sent if sent[k] == "" and k != "input.value"], sent
        off = export._filtered(s, export.ContentPolicy()).attributes
        assert not [k for k in off if export.is_own_name(k) and not off[k]], off
    attributes = json.loads(one("execute_tool ask_it").to_json())["attributes"]
    assert attributes["gen_ai.tool.call.arguments"] == {"about": "TEXT-ABOUT"}, attributes
    assert attributes["gen_ai.tool.call.result"] == "TEXT-RESULT", attributes
    agents = [json.loads(s.to_json())["attributes"] for s in recorded() if s.name.startswith("invoke_agent")]
    asked = {a["gen_ai.input.messages"][0]["parts"][0]["content"] for a in agents}
    assert asked == {"TEXT-QUESTION", "TEXT-SECOND"}, asked
    checks = sorted((s for s in recorded() if s.name == "policy_check"), key=lambda s: s.start_time)
    assert [s.attributes["input.value"] for s in checks][-2:] == ["TEXT-CHECKED", ""]
    assert export._filtered(checks[-1], captured).attributes["input.value"] == ""
    assert one("left").attributes["input.value"] == "TEXT-LEFT"
    failed = one("run_hook before_tool_call").attributes
    assert json.loads(failed["input.value"]) == {"tool": "ask_it", "args": {"about": "TEXT-ABOUT"}}
    assert not failed.get("output.value")
"""
    )


@pytest.mark.parametrize("own_span", [True, False], ids=["a span of the tool", "the switch of litellm"])
def test_a_model_call_of_a_tool_can_have_its_own_span(run_steps, own_span):
    # What the guide advises for a tool that calls a model itself.
    env = {} if own_span else {"USE_OTEL_LITELLM_REQUEST_SPAN": "true"}
    run_steps(
        f"CALLBACK, OWN = 'otel', {own_span}"
        + LITELLM
        + """
@tool
async def ask_it() -> str:
    'Ask.'
    if OWN:
        with trace.get_tracer("my-app").start_as_current_span("summarize"):
            ask_a_model()
    else:
        ask_a_model(on_this_span=False)
    return "TEXT-RESULT"

async def main():
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await ask_it.ainvoke({})
    name = "summarize" if OWN else "litellm_request"
    wait_for(lambda: name in [s.name for s in recorded()])
    model_call, around = one(name), one("execute_tool ask_it")
    assert model_call.parent.span_id == around.context.span_id
    messages = str([model_call.attributes[k] for k in WRITTEN])
    assert "LIBRARY-PROMPT" in messages and "LIBRARY-ANSWER" in messages, messages
    assert "LIBRARY" not in around.to_json() and around.attributes["gen_ai.tool.call.result"] == "TEXT-RESULT"
""",
        env={**ENV, **env},
    )


# --- Values that a span needs to be complete

KEYS = """
def sent(name):
    # The attributes of the only span with this name, as the exporter would send them.
    assert "SECRET" not in text(), text()
    assert capture or "TEXT" not in text(), text()
    return json.loads(one(name).to_json())["attributes"]
"""

ANSWERS = """
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk

class Says(Model):
    # Gives the messages in ``answers`` as they are.
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self.answers[0])])

class Streams(Says):
    streaming: bool = False

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        for part in self.answers:
            yield ChatGenerationChunk(message=part)

async def ask(model, sent_messages="x"):
    memory.clear()
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await model.ainvoke(sent_messages)
    found = sent("chat m")
    assert capture or not [name for name in found if name.endswith("messages")], found
    return found

async def parts(model):
    found = await ask(model)
    if not capture:
        return None
    (answer,) = found["gen_ai.output.messages"]
    # The conventions have the finish reason as an option. CUGA does not invent one.
    assert set(answer) == {"role", "parts"} and "gen_ai.response.finish_reasons" not in found, found
    return answer["parts"]
"""


@pytest.mark.parametrize("capture", [False, True])
def test_the_thinking_of_a_model(run_steps, capture):
    run_steps(
        f"capture = {capture}"
        + KEYS
        + ANSWERS
        + """
THINKING, SAID = {"type": "reasoning", "content": "TEXT-WHY password=***"}, {"type": "text", "content": "TEXT-ANSWER"}
WHY = "TEXT-WHY password=SECRET"
TWO_WAYS = {"reasoning_content": WHY, "thinking_blocks": [{"type": "thinking", "thinking": WHY}]}

async def main():
    cases = [AIMessage("TEXT-ANSWER", additional_kwargs=extra) for extra in (
        {"reasoning_content": WHY}, {"reasoning": WHY}, TWO_WAYS, {"thinking_blocks": TWO_WAYS["thinking_blocks"]},
        {"reasoning": {"id": "r", "summary": [{"type": "summary_text", "text": WHY}]}},
    )]
    text_block = {"type": "text", "text": "TEXT-ANSWER"}
    in_blocks = (
        ({"type": "thinking", "thinking": WHY}, TWO_WAYS),
        ({"type": "thinking", "thinking": WHY}, {"reasoning_content": "TEXT-SHORTER"}),  # the content counts
        ({"type": "reasoning_content", "reasoning_content": {"text": WHY, "signature": "x"}}, {}),  # Bedrock Converse
        ({"type": "reasoning", "summary": [{"type": "summary_text", "text": WHY}]}, {}),
        ({"type": "reasoning"}, TWO_WAYS),  # an empty one: the text is only beside the content
    )
    cases += [AIMessage([block, text_block], additional_kwargs=extra) for block, extra in in_blocks]
    for case in cases:
        found = await parts(Says(answers=[case]))
        assert found == ([THINKING, SAID] if capture else None), (case, found)

    # A streamed answer. The two halves of the key are in different chunks.
    chunks = [AIMessageChunk("", additional_kwargs={"reasoning_content": part}) for part in ("TEXT-WHY pass", "word=SECRET")]
    found = await parts(Streams(streaming=True, answers=[*chunks, AIMessageChunk("TEXT-ANSWER")]))
    assert found == ([THINKING, SAID] if capture else None), found

    # The limit for the length of a text counts here too.
    from dataclasses import replace
    from cuga.backend.observability.otel import bootstrap
    policy = bootstrap.content()
    bootstrap._content = replace(policy, max_length=256)
    found = await parts(Says(answers=[AIMessage("", additional_kwargs={"reasoning_content": "TEXT " * 100})]))
    assert not capture or (len(found[0]["content"]) == 256 and found[0]["content"].endswith("...[truncated]")), found
    bootstrap._content = policy

    # In a later call, it is not repeated.
    history = [HumanMessage("x"), cases[0], HumanMessage("y")]
    found = await ask(Says(answers=[AIMessage("x")]), history)
    if capture:
        assert found["gen_ai.input.messages"][1] == {"role": "assistant", "parts": [SAID]}, found

    # CUGA's own client, with an answer as DeepSeek or Mistral gives it.
    import httpx
    from cuga.backend.llm.models import _get_reasoning_chat_openai
    reply = {"role": "assistant", "content": "TEXT-ANSWER", "reasoning_content": WHY}
    choice = {"index": 0, "message": reply, "finish_reason": "length"}
    whole = {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice]}
    answers = httpx.MockTransport(lambda _: httpx.Response(200, json=whole))
    client = httpx.AsyncClient(transport=answers)
    found = await ask(_get_reasoning_chat_openai()(model="m", api_key="x", http_async_client=client))
    assert found["gen_ai.response.finish_reasons"] == ["length"], found
    if capture:
        (answer,) = found["gen_ai.output.messages"]
        assert answer == {"role": "assistant", "parts": [THINKING, SAID], "finish_reason": "length"}, answer
""",
        capture=capture,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_a_refusal_and_tool_calls_that_are_not_valid(run_steps, capture):
    run_steps(
        f"capture = {capture}"
        + KEYS
        + ANSWERS
        + """
async def main():
    refused = {"type": "refusal", "content": "TEXT-NO password=***"}
    for case in (
        AIMessage("", additional_kwargs={"refusal": "TEXT-NO password=SECRET"}),
        AIMessage([{"type": "refusal", "refusal": "TEXT-NO password=SECRET"}], additional_kwargs={"refusal": "TEXT-NO password=SECRET"}),
    ):
        found = await parts(Says(answers=[case]))
        assert found == ([refused] if capture else None), found

    # The arguments are as the model wrote them: here the closing bracket is missing.
    arguments = '{"to": "TEXT-TO", "api_key": "SECRET"'
    call = {"name": "send", "args": arguments, "id": "c", "error": f"TEXT-ERROR {arguments}", "type": "invalid_tool_call"}
    unnamed = {"name": None, "args": "", "id": None, "error": None, "type": "invalid_tool_call"}
    found = await parts(Says(answers=[AIMessage("", invalid_tool_calls=[call, unnamed])]))
    hidden = '{"to": "TEXT-TO", "api_key": "***"'
    expected = [
        {"type": "tool_call", "id": "c", "name": "send", "arguments": hidden, "error": f"TEXT-ERROR {hidden}"},
        {"type": "tool_call", "name": "unknown", "arguments": ""},
    ]
    if capture:
        assert [{k: v for k, v in part.items() if v is not None} for part in found] == expected, found
""",
        capture=capture,
    )


REPLIES = """
from cuga import InteractionResume, UserInteraction
from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import SelectOption

@tool
async def review_table(owner: str) -> UserInteraction:
    'Open the editor.'
    return UserInteraction(kind="table", data={"draft": "TEXT-DRAFT", "api_key": "SECRET"})
review_table.metadata = {"user_interaction": True}

INTERNAL = {
    "user_id": "HIDDEN-ID", "session_id": "HIDDEN-ID", "client_info": {"agent": "HIDDEN-ID"}, "response_time_ms": 1,
    "additional_data": {"tool": "HIDDEN-ID"}, "metadata": {"status": "HIDDEN-ID"},
}

def reply(name="invoke_agent CugaAgent"):
    # The parts of the question. The answer of the user is the only one of the run.
    found = sent(name).get("gen_ai.input.messages")
    assert "HIDDEN-ID" not in text() and (capture or found is None), text()
    if not capture:
        return None
    (question,) = found
    assert question["role"] == "user", question
    return question["parts"]

def expect(found, *parts):
    assert found == (list(parts) if capture else None), found

async def run(asks, how, *args, **options):
    memory.clear()
    if how == "invoke":
        return await asks.invoke(*args, **options)
    async for _ in asks.stream(*args, **options):
        pass
    return await asks.get_pending_interaction(options["thread_id"]) if hasattr(asks, "get_pending_interaction") else None
"""


@pytest.mark.parametrize("capture", [False, True])
def test_what_the_user_answered_when_a_run_goes_on(run_steps, capture):
    run_steps(
        f"capture = {capture}"
        + KEYS
        + REPLIES
        + """
async def main():
    CALL = "```python\\nprint(await review_table(owner='x'))\\n```"
    for mode in ("invoke", "stream"):
        asks = CugaAgent(model=Model(answers=[CALL, "x"]), tools=[review_table])
        await run(asks, mode, "x", thread_id=mode)
        # What the tool asks for. It waits, it did not fail.
        call = sent("execute_tool review_table")
        assert call["cuga.outcome"] == "paused" and one("execute_tool review_table").status.status_code.name == "UNSET"
        asked = {"kind": "table", "data": {"draft": "TEXT-DRAFT", "api_key": "***"}}
        assert call.get("gen_ai.tool.call.result") == (asked if capture else None), call
        assert "gen_ai.tool.call.result" not in sent("execute_tool execute_code")

        pending = await asks.get_pending_interaction(mode)
        given = InteractionResume(id=pending.id, status="resolved", result={"note": "TEXT-NOTE", "api_key": "SECRET"})
        done = {"type": "user_reply", "status": "resolved", "result": {"note": "TEXT-NOTE", "api_key": "***"}}
        options = {"resume": given} if mode == "invoke" else {"action_response": given.to_action_response()}
        await run(asks, mode, None, thread_id=mode, **options)
        expect(reply(), done)

    asks = await guarded(agent(CODE, "x"), "lookup")
    for mode in ("invoke", "stream"):
        asks._model.turn = None
        await run(asks, mode, "x", thread_id=mode)
        answer = user_says(True).model_copy(update=INTERNAL)
        await run(asks, mode, None, thread_id=mode, action_response=answer)
        expect(reply(), {"type": "user_reply", "confirmed": True})

    delegate = "```python\\nprint(await delegate_to_crm(task='x'))\\n```"
    model = Model(answers=[delegate, "x"])
    desk = await guarded(CugaSupervisor(agents={"crm": agent("x")}, model=model, name="desk"), "delegate_to_crm")
    await run(desk, "invoke", "x", thread_id="d")
    await run(desk, "invoke", None, thread_id="d", action_response=user_says(False))
    expect(reply("invoke_agent desk"), {"type": "user_reply", "confirmed": False})
""",
        capture=capture,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_what_the_user_answered_in_a_turn_of_the_server(run_steps, capture):
    # The real event stream, with a loop that ends at once.
    run_steps(
        f"capture = {capture}"
        + KEYS
        + REPLIES
        + """
from types import SimpleNamespace
from cuga.backend.cuga_graph.utils import agent_loop
from cuga.backend.server import main as server

class Loop(agent_loop.AgentLoop):
    async def run_stream(self, state=None, resume=None):
        yield agent_loop.AgentLoopAnswer(end=True, answer="x", tools=[])
agent_loop.AgentLoop = Loop

async def read(state):
    return SimpleNamespace(values={}, next=("WaitForResponse",))
server.app_state.agent_id = "cuga-default"
server.app_state.agent = SimpleNamespace(graph=SimpleNamespace(aget_state=read), policy_system=None)

async def main():
    option = SelectOption(value="TEXT-A", label="TEXT-LABEL", description="HIDDEN-ID")
    for answer, expected in (
        ({"text_response": "TEXT-REPLY password=SECRET"}, {"type": "text", "content": "TEXT-REPLY password=***"}),
        ({"button_clicked": True}, {"type": "user_reply", "button_clicked": True}),
        (
            {"selected_values": ["TEXT-A"], "selected_options": [option]},
            {
                "type": "user_reply", "selected_values": ["TEXT-A"],
                "selected_options": [{"value": "TEXT-A", "label": "TEXT-LABEL"}],
            },
        ),
    ):
        memory.clear()
        given = user_says(None).model_copy(update={**INTERNAL, **answer})
        options = {"thread_id": "t", "disable_history": True, "api_mode": True, "resume": given}
        async for _ in server.event_stream(None, **options):
            pass
        expect(reply(), expected)
""",
        capture=capture,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_what_an_outside_agent_asks_permission_for(run_steps, capture):
    run_steps(
        f"capture = {capture}"
        + KEYS
        + """
from cuga.backend.cuga_graph.nodes.cuga_supervisor.acp_client.permissions import PermissionOptionDTO, SafePermissionRequest
from cuga.backend.cuga_graph.nodes.cuga_supervisor.acp_protocol import ACPPermissionPause

async def asks():
    raise ACPPermissionPause("HIDDEN-ID", "coder", SafePermissionRequest.create(
        lifecycle_id="HIDDEN-ID", session_id="HIDDEN-ID", tool_call_id="HIDDEN-ID", title="TEXT-TITLE", kind="edit",
        description="TEXT-EDIT password=SECRET", locations=("TEXT-FILE",), ttl_seconds=1,
        options=(PermissionOptionDTO("HIDDEN-ID", "TEXT-ALLOW", "allow_once"),),
    ))

async def main():
    with hooks.agent_run("cuga.supervisor", "x", "t"):
        try:
            await hooks.call_tool("delegate_to_coder", asks, (), {})
        except ACPPermissionPause:
            pass
    call = sent("execute_tool delegate_to_coder")
    assert "HIDDEN-ID" not in text() and (call["cuga.outcome"], "error.type" in call) == ("paused", False)
    asked = {
        "kind": "edit", "title": "TEXT-TITLE", "description": "TEXT-EDIT password=***",
        "locations": ["TEXT-FILE"], "options": ["TEXT-ALLOW"],
    }
    assert call.get("gen_ai.tool.call.result") == (asked if capture else None), call
""",
        capture=capture,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_the_sources_of_a_final_answer(run_steps, capture):
    # The real final step, with the reply of the model that checks citations.
    run_steps(
        f"capture = {capture}"
        + KEYS
        + """
from types import SimpleNamespace
from cuga.backend.cuga_graph.nodes.answer import final_answer
from cuga.backend.knowledge import citation_check, sources

@tool
async def search() -> str:
    'Search.'
    page = SimpleNamespace(text="The TEXT-LIMIT is 500 dollars. password=SECRET", filename="TEXT.pdf", page=3, score=0.5)
    return sources.get_ledger("t", create=True).register(page, query="TEXT-QUERY")

async def main():
    async def judge(pairs, generate):
        return [("supported", "500 dollars. password=SECRET")]
    citation_check._llm_judgements = judge
    final_answer._citation_check_llm = lambda: SimpleNamespace(generate=None)
    sources.effective_citation_check = lambda: "llm"
    CALL = "```python\\nprint(await search())\\n```"
    asks = CugaAgent(model=Model(answers=[CALL, "The TEXT-LIMIT is 500 dollars. [s1]"]), tools=[search])
    result = await asks.invoke("x", thread_id="t")
    (source,) = result.sources
    assert source["snippet"].endswith("password=SECRET") and source["query"] == "TEXT-QUERY", source  # the caller has all
    (found,) = values("prepare_final_answer")
    if capture:
        assert found[1] == {"answer": "The TEXT-LIMIT is 500 dollars. [1]", "sources": [{
            "n": 1, "filename": "TEXT.pdf", "page": 3, "snippet": "The TEXT-LIMIT is 500 dollars. password=***",
            "support": "supported", "support_quote": "500 dollars. password=***",
        }]}, found
    else:
        assert found == (None, None)
    sent("prepare_final_answer")
""",
        capture=capture,
    )


@pytest.mark.parametrize("capture", [False, True])
def test_the_policy_that_the_model_chose_and_that_did_not_apply(run_steps, capture):
    run_steps(
        f"capture = {capture}"
        + KEYS
        + """
chosen = {}

async def main():
    def get_chain(prompt, llm, schema=None, **options):
        from langchain_core.runnables import RunnableLambda
        async def choose(inputs):
            return PolicyConflictResolution(reasoning="TEXT-REASON", **chosen)
        return RunnableLambda(choose)
    BaseAgent.get_chain = staticmethod(get_chain)
    asked = agent("x")
    await asked.policies.add_playbook(
        name="Steps password=SECRET", content="x", natural_language_trigger=["help"], keywords=["other"], threshold=0.6,
        policy_id="steps",
    )
    near = {"policy": "Steps password=***", "policy_id": "steps"}
    for index, confidence, candidate in (
        (1, 0.5, {**near, "confidence": 0.5, "threshold": 0.6}),
        (1, 0.9, {**near, "confidence": 0.9}),  # sure enough, but the word is not in the question
        (None, 0.9, None),
    ):
        memory.clear()
        chosen.update(matched_policy_index=index, confidence=confidence)
        await asked.invoke("help", thread_id=str((index, confidence)))
        assert "SECRET" not in text() and (capture or "TEXT" not in text()), text()
        check = next(s for s in recorded() if s.name == "policy_check" and s.attributes["cuga.policy.stage"] == "input")
        assert check.attributes["cuga.outcome"] == "no_match"
        # It did not apply, so no attribute names it.
        named = [n for n in ("name", "id", "confidence") if "cuga.policy." + n in check.attributes]
        assert not named and (capture or "steps" not in check.to_json().lower()), check.to_json()
        output = values("policy_check")[0][1]
        if capture:
            assert output["decision"] == "no_match" and "TEXT-REASON" in output["reasoning"], output
            assert output.get("candidate_policy") == candidate, output
        else:
            assert output is None
""",
        capture=capture,
    )


CHOOSES = """
chosen, listed = {}, []

def choose_as_told():
    # The model that chooses between policies says what ``chosen`` has. ``listed``: the policies in its prompt, in order.
    def get_chain(prompt, llm, schema=None, **options):
        from langchain_core.runnables import RunnableLambda
        async def choose(inputs):
            listed[:] = sorted(("Refunds", "Returns"), key=inputs["user_prompt"].index)
            return PolicyConflictResolution(**chosen)
        return RunnableLambda(choose)
    BaseAgent.get_chain = staticmethod(get_chain)
"""


def test_which_of_two_policies_was_the_candidate(run_steps):
    # The model gives the number of a policy in its prompt. The priority changes that order.
    run_steps(
        CHOOSES
        + """
async def main():
    choose_as_told()
    limits, orders = {"Refunds": 0.9, "Returns": 0.7}, set()
    for first in limits:
        asked = agent("x")
        for name, limit in limits.items():
            await asked.policies.add_playbook(
                name=name, content="x", natural_language_trigger=["help"], threshold=limit, policy_id=f"id-{name}",
                priority=10 if name == first else 1,
            )
        for number, confidence in ((1, 0.4), (2, 0.6), (2, 0.0)):
            memory.clear()
            chosen.update(matched_policy_index=number, confidence=confidence, reasoning="TEXT-REASON")
            await asked.invoke("help", thread_id=str((first, number, confidence)))
            name = listed[number - 1]
            orders.add(tuple(listed))
            assert values("policy_check")[0][1]["candidate_policy"] == {
                "policy": name, "policy_id": f"id-{name}", "confidence": confidence, "threshold": limits[name],
            }, (listed, values("policy_check")[0])
    assert len(orders) == 2, orders
"""
    )


@pytest.mark.parametrize("content_format", ["structured", "json"])
def test_the_limit_and_the_keys_in_the_values_that_make_a_span_complete(run_steps, content_format):
    run_steps(
        "capture = True\n"
        + KEYS
        + ANSWERS
        + REPLIES
        + CHOOSES
        + """
import re
from dataclasses import replace
from cuga.backend.observability.otel import bootstrap

LONG = "password=SECRET " + "z" * 1000

def texts(value):
    if isinstance(value, str) and value[:1] in ("{", "["):
        value = json.loads(value)
    if isinstance(value, dict):
        value = list(value.values())
    return [t for item in value for t in texts(item)] if isinstance(value, (list, tuple)) else [value]

def check(name, key, count=1):
    # Each long text is cut to the limit, and its key is hidden.
    long = [t for t in texts(sent(name)[key]) if "zzz" in str(t)]
    assert len(long) == count and all(len(t) == 300 and "password=***" in t for t in long), (name, long)

async def main():
    bootstrap._content = replace(bootstrap.content(), max_length=300)
    refused = {"reasoning_content": LONG, "refusal": LONG}
    call = {"name": "send", "args": '{"x": "' + LONG, "id": "c", "error": LONG, "type": "invalid_tool_call"}
    memory.clear()
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await Says(answers=[AIMessage(LONG, additional_kwargs=refused, invalid_tool_calls=[call])]).ainvoke("x")
    answer = one("chat m").attributes["gen_ai.output.messages"]
    (answer,) = json.loads(answer) if isinstance(answer, str) else answer
    assert [part["type"] for part in answer["parts"]] == ["reasoning", "text", "refusal", "tool_call"], answer
    for part in answer["parts"]:
        for name in {"content", "arguments", "error"} & set(part):
            assert len(part[name]) == 300 and "password=***" in part[name], part
    assert "SECRET" not in text()

    @tool
    async def ask_user() -> UserInteraction:
        'Ask.'
        return UserInteraction(kind="table", data={"draft": LONG})
    ask_user.metadata = {"user_interaction": True}
    memory.clear()
    asks = CugaAgent(model=Model(answers=["```python\\nprint(await ask_user())\\n```", "x"]), tools=[ask_user])
    await asks.invoke("x", thread_id="t")
    check("execute_tool ask_user", "gen_ai.tool.call.result")
    pending = await asks.get_pending_interaction("t")
    memory.clear()
    await asks.invoke(None, thread_id="t", resume=InteractionResume(id=pending.id, status="resolved", result={"n": LONG}))
    check("invoke_agent CugaAgent", "gen_ai.input.messages")

    choose_as_told()
    chosen.update(matched_policy_index=1, reasoning=LONG)
    asked = agent("x")
    for name in ("Refunds", "Returns"):
        await asked.policies.add_playbook(name=name, content="x", natural_language_trigger=["help"], threshold=0.5)
    for confidence, decision in ((0.1, "no_match"), (0.9, "applied")):
        memory.clear()
        chosen["confidence"] = confidence
        await asked.invoke("help", thread_id=decision)
        found = values("policy_check")[0][1]
        assert found["decision"] == decision and "SECRET" not in text(), found
        assert len(found["reasoning"]) == 300 and "password=***" in found["reasoning"], found
""",
        env={**ENV, "DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT": content_format},
    )


def test_no_policy_is_the_candidate_when_the_model_fails(run_steps):
    # The engine then takes the first policy, with its own threshold as the confidence. Nothing chose that one.
    run_steps(
        """
async def main():
    def get_chain(prompt, llm, schema=None, **options):
        if schema is not PolicyConflictResolution:
            return real_chain(prompt, llm, schema, **options)
        raise ConnectionError("TEXT-DOWN")
    BaseAgent.get_chain = staticmethod(get_chain)
    asked = agent("x")
    await asked.policies.add_playbook(
        name="Steps", content="x", natural_language_trigger=["help"], keywords=["other"], threshold=0.6, policy_id="steps"
    )
    await asked.invoke("help", thread_id="t")
    found = values("policy_check")[0][1]
    assert found["decision"] == "failed" and "candidate_policy" not in found, found
    assert "'Steps'" in found["reasoning"] and "TEXT-DOWN" in found["reasoning"], found
"""
    )


def test_a_confidence_of_zero(run_steps):
    # The model can say 0.0. It is not measured when the model fails, or when nothing could be checked.
    run_steps(
        CHOOSES
        + """
async def main():
    choose_as_told()
    works = BaseAgent.get_chain
    chosen.update(matched_policy_index=1, confidence=0.0, reasoning="x")
    asked = agent("x")
    await asked.policies.add_playbook(name="Refunds or Returns", content="x", natural_language_trigger=["help"], threshold=0.0)
    def fails(prompt, llm, schema=None, **options):
        raise ConnectionError("x")
    for chain, expected in ((works, 0.0), (fails, None)):
        BaseAgent.get_chain = staticmethod(chain)
        memory.clear()
        result = await asked.invoke("help", thread_id=str(expected))
        assert [d.confidence for d in result.policy_decisions] == [0.0], result.policy_decisions
        check = next(s for s in recorded() if s.name == "policy_check" and s.attributes["cuga.policy.stage"] == "input")
        assert check.attributes["cuga.outcome"] == "applied"
        assert check.attributes.get("cuga.policy.confidence") == expected, check.to_json()
        assert values("policy_check")[0][1].get("confidence") == expected, values("policy_check")[0]

    # The user denies code that could not be checked.
    BaseAgent.get_chain = staticmethod(works)
    chosen.update(matched_policy_index=None)
    asks = agent(CODE, "x")
    real = PolicyAgent.check_tool_approval_for_code
    async def broken(*args, **kwargs):
        raise ConnectionError("x")
    PolicyAgent.check_tool_approval_for_code = broken
    await asks.invoke("x", thread_id="ask")
    memory.clear()
    await asks.invoke(None, thread_id="ask", action_response=user_says(False))
    (denied,) = [s for s in recorded() if s.attributes.get("cuga.outcome") == "denied" and s.name == "policy_check"]
    assert "cuga.policy.confidence" not in denied.attributes, denied.to_json()
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_a_span_of_cuga_is_the_same_with_the_provider_of_an_application(run_steps, capture):
    # The recorder is that provider. What a library wrote is empty there, what the application added stays.
    run_steps(
        f"CALLBACK, capture = 'arize', {capture}"
        + LITELLM
        + """
ADDED = {
    "app.team": "blue", "langfuse.trace.name": "checkout", "langfuse.observation.metadata.team": "blue", "error": True,
    "llm.model_name": "m",
}

@tool
async def ask_it() -> str:
    'Ask.'
    trace.get_current_span().set_attributes(ADDED)
    ask_a_model()
    return "TEXT-RESULT"

async def main():
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await ask_it.ainvoke({})
    call = one("execute_tool ask_it")
    found = dict(call.attributes)
    assert "LIBRARY" not in str(found) and "llm.input_messages.0.message.content" in found, found
    assert {name: found[name] for name in ADDED if name != "llm.model_name"} == {
        name: value for name, value in ADDED.items() if name != "llm.model_name"
    }, found
    assert found["llm.model_name"], found
    sent = export._filtered(call, bootstrap.content()).attributes
    assert not [name for name in sent if sent[name] == ""] and "llm.input_messages.0.message.content" not in sent, sent
    assert (found.get("gen_ai.tool.call.result") == "TEXT-RESULT") == capture, found
""",
        capture=capture,
    )
