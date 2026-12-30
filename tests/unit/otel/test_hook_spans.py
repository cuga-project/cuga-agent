"""Each call of a lifecycle hook that does something is a ``run_hook`` span below what it is about."""

from __future__ import annotations

import textwrap

import pytest

from .test_agent_spans import SDK

pytestmark = pytest.mark.unit

ENV = {"DYNACONF_POLICY__ENABLED": "false", "DYNACONF_EVOLVE__ENABLED": "false", "CUGA_DBS_DIR": "."}

HOOKS = """
from cuga.backend.hooks import AgentHooks, HookBlocked, HookResult

def ask(*answers, hooks=(), **options):
    memory.clear()
    asked = CugaAgent(model=Model(answers=list(answers) or [CODE, "TEXT-ANSWER"]), tools=[lookup], hooks=list(hooks), **options)
    result = asyncio.run(asked.invoke("TEXT-QUESTION", thread_id="t"))
    known = {s.context.span_id for s in recorded()}
    assert not [s.name for s in recorded() if s.parent and s.parent.span_id not in known]
    return result

def calls():
    # (hook, class, outcome, name of the parent), in the order of time
    names = {s.context.span_id: s.name for s in recorded()}
    found = []
    for s in sorted(recorded(), key=lambda s: s.start_time):
        if s.name.startswith("run_hook"):
            hook = s.attributes["cuga.hook.name"]
            assert s.name == f"run_hook {hook}" and s.attributes["gen_ai.operation.name"] == "run_hook"
            assert s.attributes["gen_ai.conversation.id"] == "t"
            found.append((hook, s.attributes["cuga.hook.class"], s.attributes.get("cuga.outcome"), names[s.parent.span_id]))
    return found
"""


@pytest.fixture
def run_hooks(run_traced, the_agent):
    return lambda code, env=None, **options: run_traced(
        SDK + HOOKS + code, env={**ENV, **(env or {})}, imports=the_agent, **options
    )


@pytest.mark.parametrize("capture", [False, True])
def test_the_nine_hooks(run_hooks, capture):
    run_hooks(
        f"capture = {capture}"
        + """
class All(AgentHooks):
    def session_start(self, thread_id):
        return HookResult(details=["TEXT-START"])
    def on_user_message(self, message, thread_id):
        return HookResult(details=["TEXT-MESSAGE"])
    def before_llm_call(self, thread_id):
        return "TEXT-INJECT password=hunter22"
    def after_llm_call(self, text):
        return HookResult(details=["TEXT-CALL"])
    def after_plan(self, code):
        return HookResult(details=["TEXT-PLAN"])
    def before_tool_call(self, tool, args):
        return HookResult(details=["TEXT-BEFORE"])
    def after_tool_call(self, tool, args, result):
        return "TEXT-NOTE"
    def before_reply(self, answer):
        return HookResult(answer="TEXT-REWRITTEN")
    def on_task_end(self, answer):
        return HookResult(details=["TEXT-END"])

result = ask(hooks=[All(), AgentHooks()])  # the second one does nothing
assert result.answer == "TEXT-REWRITTEN", result
agent, loop, look = "invoke_agent CugaAgent", "cuga.node CugaLite", "execute_tool lookup"
found = calls()
assert found == [
    ("session_start", "All", "observe", agent),
    ("on_user_message", "All", "observe", agent),
    ("before_llm_call", "All", "inject", loop),
    ("after_llm_call", "All", "observe", loop),
    ("after_plan", "All", "observe", loop),
    ("before_tool_call", "All", "observe", look),
    ("after_tool_call", "All", "note", look),
    ("before_llm_call", "All", "inject", loop),
    ("after_llm_call", "All", "observe", loop),
    ("before_reply", "All", "rewrite", agent),
    ("on_task_end", "All", "observe", agent),
], found
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
values = {s.name: dict(s.attributes) for s in recorded()}
if capture:
    note = json.loads(one("run_hook after_tool_call").to_json())["attributes"]
    assert note["cuga.hook.input"] == {"tool": "lookup", "args": {}, "result": {"found": 1}}, note
    assert note["cuga.hook.output"] == {"message": "TEXT-NOTE"}, note
    assert "password=***" in str(values["run_hook before_llm_call"]["cuga.hook.output"])
    assert "hunter22" not in "".join(s.to_json() for s in recorded() if s.name.startswith("run_hook"))
else:
    assert "TEXT" not in text() and "hunter22" not in text()
    assert not [k for v in values.values() for k in v if k in ("cuga.hook.input", "cuga.hook.output")]
""",
        capture=capture,
    )


def test_hooks_that_block(run_hooks):
    run_hooks(
        """
class Says(AgentHooks):
    def before_tool_call(self, tool, args):
        return "TEXT-NO"

class Raises(AgentHooks):
    def before_tool_call(self, tool, args):
        raise HookBlocked("TEXT-NO")

class Plan(AgentHooks):
    asked = 0
    def after_plan(self, code):
        self.asked += 1
        return "TEXT-NO" if self.asked == 1 else None

for hook in (Says(), Raises()):
    ask("```python\\ntry:\\n    await lookup()\\nexcept Exception as e:\\n    print(e)\\n```", "x", hooks=[hook])
    assert calls() == [("before_tool_call", type(hook).__name__, "block", "execute_tool lookup")], calls()
    assert one("execute_tool lookup").attributes["cuga.outcome"] == "blocked"
    assert {s.status.status_code.name for s in recorded()} == {"UNSET"} and "TEXT" not in text()

ask(CODE, CODE, "x", hooks=[Plan()])
assert [found[2] for found in calls()] == ["block", "observe"], calls()
assert tree()["execute_tool execute_code"] == "cuga.node CugaLite"  # only the second one ran
"""
    )


def test_a_hook_that_answers_and_one_that_sends_the_agent_back(run_hooks):
    run_hooks(
        """
class Answers(AgentHooks):
    def on_user_message(self, message, thread_id):
        return HookResult(answer="TEXT-GUARD")

assert ask(hooks=[Answers()]).answer == "TEXT-GUARD"
assert calls() == [("on_user_message", "Answers", "answer", "invoke_agent CugaAgent")], calls()
assert not [name for name in tree() if name.startswith("chat")]

class Again(AgentHooks):
    asked = 0
    def before_reply(self, answer):
        self.asked += 1
        return "TEXT-AGAIN" if self.asked == 1 else None

ask("one", "two", hooks=[Again()])
agent = "invoke_agent CugaAgent"
assert calls() == [("before_reply", "Again", outcome, agent) for outcome in ("followup", "observe")], calls()
# The second attempt is in the same run of the agent, after the hook.
assert tree()[agent] is None and tree()["cuga.node CugaLite"] == [agent] * 2, tree()
second = max(s.start_time for s in recorded() if s.name == "cuga.node CugaLite")
assert min(s.end_time for s in recorded() if s.name.startswith("run_hook")) <= second
assert one(agent).attributes["cuga.outcome"] == "answered"
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_a_hook_that_fails_does_not_stop_the_agent(run_hooks, capture):
    run_hooks(
        f"capture = {capture}"
        + """
class Broken(AgentHooks):
    def before_llm_call(self, thread_id):
        raise ValueError("TEXT-BROKEN")
    def after_plan(self, code):
        raise HookBlocked("TEXT-WRONG")  # only before_tool_call can block this way

assert ask(hooks=[Broken()]).answer == "TEXT-ANSWER"
assert {found[2] for found in calls()} == {None}, calls()
errors = {
    s.name: s.attributes["error.type"] for s in recorded()
    if s.name.startswith("run_hook") and s.status.status_code.name == "ERROR"
}
assert errors == {"run_hook before_llm_call": "ValueError", "run_hook after_plan": "HookBlocked"}, errors
assert len(errors) == len({s.name for s in recorded() if s.status.status_code.name == "ERROR"})
assert one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "answered"
if capture:
    assert "TEXT-WRONG" in one("run_hook after_plan").to_json()
else:
    assert "TEXT" not in text()
""",
        capture=capture,
    )


def test_the_work_of_a_hook(run_hooks):
    # What a hook calls is below it, and does not change the outcome of the agent. A graph in a hook has no steps.
    run_hooks(
        """
from typing import TypedDict
from langgraph.graph import END, START, StateGraph

class State(TypedDict):
    x: int

def prepare(state):
    from cuga.backend.observability.otel.hooks import graph_failed
    graph_failed("x")
    Model(answers=["x"]).invoke("x")
    return state

graph = StateGraph(State)
graph.add_node("prepare", prepare)
graph.add_edge(START, "prepare")
graph.add_edge("prepare", END)
graph = graph.compile()

class Asks(AgentHooks):
    def after_plan(self, code):
        graph.invoke({"x": 1})

ask(hooks=[Asks()])
found = tree()
assert sorted(found["chat m"]) == ["cuga.node CugaLite"] * 2 + ["run_hook after_plan"], found
assert found["prepare_context"] == "cuga.node CugaLite", found
assert one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "answered"
"""
    )


def test_the_hook_after_the_model_call_of_a_review_is_below_the_review(run_hooks):
    run_hooks(
        """
class Watch(AgentHooks):
    def after_llm_call(self, text):
        return HookResult(details=["x"])

ask("Done.", '{"auto_continue": false}', hooks=[Watch()])
parents = sorted(found[3] for found in calls())
assert parents == ["cuga.node CugaLite", "review auto_continue"], (parents, tree())
""",
        env={"DYNACONF_ADVANCED_FEATURES__CUGA_LITE_NL_AUTO_CONTINUE": "true"},
    )


def test_hooks_outside_of_an_agent_run_and_with_tracing_off(run_python, otel_on, run_hooks):
    code = """
    from cuga.backend.hooks import AgentHooks, HookBlocked, HookRegistry
    from cuga.backend.observability.otel import bootstrap, hooks

    class Host(AgentHooks):
        def before_tool_call(self, tool, args):
            raise HookBlocked("no")
        def after_plan(self, code):
            raise ValueError("x")
        def before_reply(self, answer):
            return "again"

    def calls():
        registry = HookRegistry([Host()])
        assert registry.after_plan("x") is None and registry.before_reply("x").message == "again"
        try:
            registry.before_tool_call("t", {})
        except HookBlocked as e:
            assert str(e) == "no"
        else:
            raise AssertionError
    """
    run_python(
        code
        + """
    import sys
    calls()
    assert hooks.run_hook("after_plan", "Host", {}) is None
    assert "cuga.backend.observability.otel.spans" not in sys.modules
    """,
        fresh=True,
    )
    run_hooks(textwrap.dedent(code) + "\ncalls()\nassert not recorded()\n")
