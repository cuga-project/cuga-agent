"""Spans of agent runs: SDK, supervisor and the event stream of the server."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

SDK = """
from typing import Any
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from cuga import CugaAgent, CugaSupervisor

class Model(BaseChatModel):
    answers: list
    pause: float = 0
    turn: Any = None

    @property
    def _llm_type(self):
        return "fake"

    def _get_ls_params(self, stop=None, **kwargs):
        return {"ls_provider": "openai", "ls_model_name": "m", "ls_model_type": "chat"}

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.turn = (self.turn if self.turn is not None else -1) + 1
        answer = self.answers[self.turn % len(self.answers)]
        if isinstance(answer, Exception):
            raise answer
        return ChatResult(generations=[ChatGeneration(message=AIMessage(answer))])

    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(self.pause)
        return self._generate(*args, **kwargs)

@tool
async def lookup() -> dict:
    'Look up.'
    return {"found": 1}

CODE = "```python\\nprint(await lookup())\\n```"

def agent(*answers, **options):
    return CugaAgent(model=Model(answers=list(answers) or [CODE, "TEXT-ANSWER"], **options), tools=[lookup])

def agents():
    # name and parent of every agent span
    names = {s.context.span_id: s.name for s in recorded()}
    return [
        (s.name, names[s.parent.span_id] if s.parent else None)
        for s in recorded() if s.name.startswith("invoke_agent")
    ]

def threads():
    # Conversation and own thread of every agent span. All other spans have the conversation only.
    own = [s for s in recorded() if s.instrumentation_scope.name == "cuga"]
    assert len({s.attributes.get("gen_ai.conversation.id") for s in own}) == 1
    assert not [s.name for s in own if "cuga.thread.id" in s.attributes and not s.name.startswith("invoke_agent")]
    return {
        s.name: (s.attributes.get("gen_ai.conversation.id"), s.attributes.get("cuga.thread.id"))
        for s in own if s.name.startswith("invoke_agent")
    }

def traced(coroutine):
    # Run it inside a span of the caller, and check that this span is current again afterwards.
    async def main():
        with host.start_as_current_span("caller") as caller:
            result = await coroutine
            assert trace.get_current_span() is caller, trace.get_current_span()
            await Model(answers=["x"]).ainvoke("x")  # a model call of the caller
            return result
    result = asyncio.run(main())
    assert len({s.context.trace_id for s in recorded()}) == 1
    assert not dict(one("caller").attributes) and not one("caller").events
    assert "caller" not in [parent for name, parent in tree().items() if name.startswith("chat")]
    return result
"""


@pytest.fixture
def run_sdk(run_traced, the_agent):
    env = {"DYNACONF_POLICY__ENABLED": "false"}
    return lambda code, **options: run_traced(SDK + code, env=env, imports=the_agent, **options)


@pytest.mark.parametrize("capture", [False, True])
def test_invoke(run_sdk, capture):
    run_sdk(
        f"capture = {capture}"
        + """
result = traced(agent().invoke("TEXT-QUESTION", thread_id="thread-1"))
assert result.answer == "TEXT-ANSWER", result
assert agents() == [("invoke_agent CugaAgent", "caller")], agents()  # the loop itself is a step here
found = tree()
assert found == {
    "caller": None, "invoke_agent CugaAgent": "caller", "cuga.node CugaLite": "invoke_agent CugaAgent",
    "prepare_context": "cuga.node CugaLite", "chat m": ["cuga.node CugaLite"] * 2,
    "execute_tool execute_code": "cuga.node CugaLite", "execute_tool lookup": "execute_tool execute_code",
    "prepare_final_answer": "invoke_agent CugaAgent",
}, found
own = [s for s in recorded() if s.instrumentation_scope.name == "cuga"]
assert {s.attributes.get("gen_ai.conversation.id") for s in own} == {"thread-1"}
names = {s.attributes.get("gen_ai.agent.name") for s in recorded() if s.name.startswith(("invoke_agent", "execute_tool"))}
assert names == {"CugaAgent"}, names  # it has no name: the documented default

run = json.loads(one("invoke_agent CugaAgent").to_json())["attributes"]
assert run["gen_ai.operation.name"] == "invoke_agent"
if capture:
    assert run["gen_ai.input.messages"] == [
        {"role": "user", "parts": [{"type": "text", "content": "TEXT-QUESTION"}]}
    ]
    assert run["gen_ai.output.messages"] == [
        {"role": "assistant", "parts": [{"type": "text", "content": "TEXT-ANSWER"}], "finish_reason": "stop"}
    ]
else:
    assert "TEXT" not in text()
""",
        capture=capture,
    )


def test_stream_complete_and_closed_early(run_sdk):
    run_sdk(
        """
async def stream(steps, thread_id):
    updates = agent().stream("x", thread_id=thread_id)
    async for _ in updates:
        steps -= 1
        if not steps:
            break
    await updates.aclose()

traced(stream(-1, "all"))
assert agents() == [("invoke_agent CugaAgent", "caller")], agents()
assert "execute_tool lookup" in tree()
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
memory.clear()

traced(stream(1, "early"))
assert agents() == [("invoke_agent CugaAgent", "caller")], agents()
assert "execute_tool lookup" not in tree()
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
"""
    )


def test_a_supervisor_and_its_sub_agents(run_sdk):
    run_sdk(
        """
delegate = '''```python
print(await asyncio.gather(delegate_to_crm(task="a"), delegate_to_mail(task="b")))
```'''
supervisor = CugaSupervisor(
    agents={"crm": agent(), "mail": agent()}, model=Model(answers=[delegate, "TEXT-ANSWER"]), name=" desk "
)
result = traced(supervisor.invoke("x"))
assert result.answer == "TEXT-ANSWER", result
assert sorted(agents()) == [
    ("invoke_agent crm", "execute_tool delegate_to_crm"),
    ("invoke_agent desk", "caller"),
    ("invoke_agent mail", "execute_tool delegate_to_mail"),
], agents()
assert set(tree()["execute_tool lookup"]) == {"execute_tool execute_code"}
for name in ("crm", "mail"):
    delegation = one(f"execute_tool delegate_to_{name}").attributes
    assert delegation["gen_ai.transfer.mode"] == "return_to_caller"
    assert delegation["gen_ai.transfer.target.name"] == name and delegation["gen_ai.agent.name"] == "desk"
# Each tool, also in the metrics, has the name of the agent that called it.
by_agent = {s.attributes["gen_ai.agent.name"] for s in recorded() if s.name == "execute_tool lookup"}
measured = {(p.attributes["gen_ai.tool.name"], p.attributes["gen_ai.agent.name"]) for p in points("gen_ai.execute_tool.duration")}
assert by_agent == {"crm", "mail"} and {("lookup", "crm"), ("delegate_to_mail", "desk")} <= measured, measured
assert len(tree()["execute_tool lookup"]) == 2  # one per sub-agent: recorded once although the handlers nest
# The thread ID is created inside the run. The sub-agents are part of the conversation, each in a thread of its own.
found = threads()
assert {conversation for conversation, _ in found.values()} == {result.thread_id}, found
assert found["invoke_agent desk"][1] is None
assert found["invoke_agent crm"][1] and found["invoke_agent crm"][1] != found["invoke_agent mail"][1], found
"""
    )


def test_the_name_of_a_sub_agent_is_its_key_in_the_roster(run_sdk):
    # Not the name of the tool, which has to be a Python name.
    run_sdk(
        """
code = '''```python
await delegate_to_crm_h_agent(task="a")
await delegate_to_crm_agent(task="a")
await delegate_to_sales_20_EU(task="a")  # of an unknown kind: it never starts
try:
    await delegate_to_crm_h_agent(wrong=1)
except TypeError:
    print("ok")
```'''
roster = {"crm-agent": agent(), "crm_agent": agent("x"), "sales EU": object()}
traced(CugaSupervisor(agents=roster, model=Model(answers=[code, "x"]), name="desk").invoke("x"))
assert sorted(agents()) == [
    ("invoke_agent crm-agent", "execute_tool delegate_to_crm_h_agent"),
    ("invoke_agent crm_agent", "execute_tool delegate_to_crm_agent"),
    ("invoke_agent desk", "caller"),
], agents()
found = [
    (s.attributes["gen_ai.tool.name"], s.attributes["gen_ai.transfer.target.name"], s.status.status_code.name)
    for s in recorded() if s.name.startswith("execute_tool delegate")
]
assert found == [
    ("delegate_to_crm_h_agent", "crm-agent", "UNSET"), ("delegate_to_crm_agent", "crm_agent", "UNSET"),
    ("delegate_to_sales_20_EU", "sales EU", "UNSET"), ("delegate_to_crm_h_agent", "crm-agent", "ERROR"),
], found
assert one("invoke_agent crm-agent").attributes["gen_ai.agent.name"] == "crm-agent"
assert one("execute_tool lookup").attributes["gen_ai.agent.name"] == "crm-agent"
measured = {(p.attributes["gen_ai.tool.name"], p.attributes["gen_ai.agent.name"]) for p in points("gen_ai.execute_tool.duration")}
assert {("lookup", "crm-agent"), ("delegate_to_crm_h_agent", "desk")} <= measured, measured
assert "crm_h_agent" not in {name for _, name in measured}, measured
"""
    )


@pytest.mark.parametrize("capture", [True, False])
def test_the_user_that_the_application_names(run_sdk, capture):
    run_sdk(
        f"capture = {capture}"
        + """
from opentelemetry import baggage, context
def users(**given):
    memory.clear()
    delegate = "```python\\nprint(await delegate_to_crm(task='a'))\\n```"
    supervisor = CugaSupervisor(agents={"crm": agent()}, model=Model(answers=[delegate, "x"]))
    traced(supervisor.invoke("x", **given))
    own = [s for s in recorded() if s.instrumentation_scope.name == "cuga"]
    # The agent itself, its sub-agent, their steps, tools and model calls.
    assert {"invoke_agent CugaSupervisor", "invoke_agent crm", "execute_tool lookup"} <= {s.name for s in own}
    return {s.attributes.get("user.id") for s in own if s.parent.span_id != one("caller").context.span_id
            or s.name.startswith("invoke_agent")}

assert users(user_id="USER") == ({"USER"} if capture else {None})
assert "USER" not in reader.get_metrics_data().to_json()
assert capture or "USER" not in text()
for given in ({}, {"user_id": ""}, {"user_id": "default"}, {"user_id": "x" * 257}):
    assert users(**given) == {None}, given

# The baggage of the application. A user that the caller names wins, also one that is not recorded.
def attached(value):
    context.attach(baggage.set_baggage("user.id", value))
attached("BAGGAGE")
assert users() == users(user_id="") == ({"BAGGAGE"} if capture else {None})
assert users(user_id="USER") == ({"USER"} if capture else {None}) and "BAGGAGE" not in text()
for given in ("default", "x" * 257):
    assert users(user_id=given) == {None}, given

def users_of_agent(call):
    memory.clear()
    traced(call(agent()))
    names = {s.name for s in recorded()}
    assert {"invoke_agent CugaAgent", "execute_tool lookup"} <= names, names
    return {s.attributes.get("user.id") for s in recorded()
            if s.instrumentation_scope.name == "cuga" and s.parent.span_id != one("caller").context.span_id
            or s.name.startswith("invoke_agent")}
async def stream(it):
    async for _ in it.stream("x", thread_id="t"):
        pass
for call in (lambda it: it.invoke("x"), stream):
    attached("BAGGAGE")
    assert users_of_agent(call) == ({"BAGGAGE"} if capture else {None})
    assert capture or "BAGGAGE" not in text()
    for value in ("", "x" * 257, "default_user", 7):
        attached(value)
        assert users_of_agent(call) == {None}, value
assert "BAGGAGE" not in reader.get_metrics_data().to_json()
""",
        capture=capture,
    )


def test_the_stored_configuration_of_a_sub_agent(run_traced, the_agent):
    run_traced(
        SDK
        + """
from cuga.backend.server import config_store
from cuga.supervisor_utils.supervisor_config import build_agents_from_stored_subagents

async def turn(use_draft):
    memory.clear()
    refs = [{"kind": "internal", "ref": ref} for ref in ("sales", "support-eu")]
    built = await build_agents_from_stored_subagents(refs, use_draft=use_draft)
    for sub_agent in built.values():
        sub_agent._model = Model(answers=["x"])
    code = "```python\\nprint(await delegate_to_sales(task='a'), await delegate_to_support_h_eu(task='a'))\\n```"
    await CugaSupervisor(agents=built, model=Model(answers=[code, "x"])).invoke("x", thread_id="t")
    names = ("gen_ai.agent.name", "cuga.agent.id", "gen_ai.agent.version")
    return sorted(
        (s.name, *(s.attributes.get(name) for name in names)) for s in recorded() if s.name.startswith("invoke_agent")
    )

async def main():
    for name in ("Sales one", "Sales two"):
        await config_store.save_config({"agent": {"name": name}}, "sales")
    await config_store.save_config({"agent": {"name": "Support"}}, "support-eu")
    await config_store.save_draft({"agent": {"name": "Sales draft"}}, "sales")
    supervisor = ("invoke_agent CugaSupervisor", "CugaSupervisor", None, None)
    support = ("invoke_agent support-eu", "support-eu", "support-eu", "1")  # it has no draft, so the published one runs
    # The name is the one that the supervisor uses.
    for use_draft, version in ((False, "2"), (True, "draft")):
        found = await turn(use_draft)
        assert found == [supervisor, ("invoke_agent sales", "sales", "sales", version), support], found

asyncio.run(main())
""",
        env={"CUGA_DBS_DIR": ".", "DYNACONF_EVOLVE__ENABLED": "false", "DYNACONF_POLICY__ENABLED": "false"},
        imports=the_agent,
    )


def test_a_background_agent_stays_under_the_tool_that_started_it(run_sdk):
    run_sdk(
        """
async def spawn_agent():
    return asyncio.create_task(agent("x").invoke("x", thread_id="s"))

async def main():
    task = await hooks.call_tool("spawn_agent", spawn_agent, (), {})
    await task

asyncio.run(main())
assert agents() == [("invoke_agent CugaAgent", "execute_tool spawn_agent")], agents()
assert one("invoke_agent CugaAgent").attributes["gen_ai.agent.name"] == "CugaAgent"
"""
    )


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_agents_that_a_sub_agent_spawns_stay_in_the_conversation(run_sdk, mode):
    run_sdk(
        f"mode = {mode!r}"
        + """
from cuga.backend.agent_spawn import runtime
from cuga.backend.agent_spawn.tools import create_spawn_tools

release = asyncio.Event()

@tool
async def wait() -> str:
    'Wait.'
    if mode == "async":
        await release.wait()
    return "ok"

spawned = "```python\\nprint(await wait())\\nprint(await lookup())\\n```"
runtime.SpawnAgentRuntime._build_agent = lambda self, tools: CugaAgent(model=Model(answers=[spawned, "x"]), tools=[wait, lookup])
spawn, _ = create_spawn_tools({})
code = f"```python\\nprint(await spawn_agent(task='x', mode='{mode}'))\\n```"
crm = CugaAgent(model=Model(answers=[code, "x"]), tools=[spawn])
delegate = "```python\\nprint(await delegate_to_crm(task='a'))\\n```"
supervisor = CugaSupervisor(agents={"crm": crm}, model=Model(answers=[delegate, "x"]), name="desk")

async def main():
    await supervisor.invoke("x", thread_id="t")
    if mode == "async":  # it outlives the turn that started it
        assert "invoke_agent desk" in tree() and "invoke_agent CugaAgent" not in tree()
        release.set()
        await asyncio.gather(*[t for tasks in list(runtime._tasks_by_thread.values()) for t in tasks])

asyncio.run(main())
assert sorted(agents()) == [
    ("invoke_agent CugaAgent", "execute_tool spawn_agent"),
    ("invoke_agent crm", "execute_tool delegate_to_crm"),
    ("invoke_agent desk", None),
], agents()
found = threads()
assert "execute_tool lookup" in tree() and {conversation for conversation, _ in found.values()} == {"t"}, found
assert found["invoke_agent CugaAgent"][1].startswith("sub_cuga_"), found
assert one("execute_tool lookup").attributes["gen_ai.agent.name"] == "CugaAgent"  # not that of the agent around it
assert found["invoke_agent crm"][1] not in (None, "t", found["invoke_agent CugaAgent"][1]), found
"""
    )


def test_failed_and_cancelled_runs(run_sdk):
    run_sdk(
        """
result = None
try:
    result = traced(agent(ConnectionError("SECRET")).invoke("x", thread_id="t"))
except ConnectionError:
    pass
failed = one("invoke_agent CugaAgent")
assert failed.status.status_code.name == "ERROR" and failed.attributes["error.type"], result
assert "SECRET" not in "".join(s.to_json() for s in recorded() if s.name != "caller")
memory.clear()

async def cancel():
    slow = agent("x", pause=60)
    asked = asyncio.Event()
    wait = asyncio.sleep
    async def sleep(seconds, *args):
        if seconds == 60:
            asked.set()
        await wait(seconds, *args)
    asyncio.sleep = sleep
    task = asyncio.create_task(slow.invoke("x", thread_id="t"))
    await asyncio.wait_for(asked.wait(), 60)
    asyncio.sleep = wait
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
traced(cancel())
for name in ("invoke_agent CugaAgent", "cuga.node CugaLite"):
    assert one(name).attributes["cuga.outcome"] == "cancelled", name
assert one("chat m").attributes["cuga.outcome"] == "unknown"  # LangChain does not report its end
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
"""
    )


def test_a_stream_that_the_caller_leaves_while_its_cleanup_hangs(run_sdk):
    run_sdk(
        """
async def main():
    asked, release, tasks = asyncio.Event(), asyncio.Event(), []
    class Stuck(Model):
        async def _agenerate(self, *args, **kwargs):
            tasks.append(asyncio.current_task())
            asked.set()
            try:
                await asyncio.Future()
            finally:
                await release.wait()
    updates = CugaAgent(model=Stuck(answers=["x"]), tools=[lookup]).stream("x", thread_id="t")
    async def read():
        async for _ in updates:
            pass
    pull = asyncio.create_task(read())
    await asyncio.wait_for(asked.wait(), 60)
    pull.cancel()
    await asyncio.gather(pull, return_exceptions=True)
    run = one("invoke_agent CugaAgent")  # ended, although the model call still runs
    assert not tasks[0].done()
    assert run.attributes["cuga.outcome"] == "cancelled" and run.status.status_code.name == "UNSET", run.to_json()
    release.set()
    await asyncio.gather(*tasks, return_exceptions=True)
asyncio.run(main())
"""
    )


def test_a_run_inside_the_same_run_is_the_same_agent(run_sdk):
    # invoke() calls itself again when a hook sends the answer back.
    run_sdk(
        """
with hooks.agent_run("cuga.invoke", "x", "t") as outer:
    with hooks.agent_run("cuga.invoke", "x", "t") as inner:
        inner.end("ignored")
        inner.close()
    outer.end("answer")
assert agents() == [("invoke_agent CugaAgent", None)], agents()

# Cancelled is a fact, not a word in the text of an error.
for kind, status, cancelled in ((str, "ERROR", False), (hooks.Cancelled, "UNSET", True)):
    memory.clear()
    with hooks.agent_run("cuga.invoke", "x", "t") as run:
        run.end(error=kind("cancelled by the policy"))
    (run,) = recorded()
    assert (run.status.status_code.name, run.attributes.get("cuga.outcome") == "cancelled") == (status, cancelled)

# The last call says whether the run failed.
for errors, status in ((("SECRET", None), "UNSET"), ((None, "SECRET"), "ERROR")):
    memory.clear()
    with hooks.agent_run("cuga.invoke", "x", "t") as run:
        for error in errors:
            run.end("answer", error)
    assert recorded()[0].status.status_code.name == status, errors

# An agent that calls itself again inside another agent, and one that learns its thread from its graph.
memory.clear()
with hooks.agent_run("cuga.supervisor", "x", "t"):
    with hooks.agent_run("cuga.invoke", "x", "own"):
        with hooks.agent_run("cuga.invoke", "x", "own"):
            pass
    with hooks.agent_run("cuga.stream", "x", None):
        spans.note_conversation(spans.current_run(), "noted")
        spans.note_conversation(spans.current_run(), "ignored")
ids = [(s.attributes["gen_ai.conversation.id"], s.attributes.get("cuga.thread.id")) for s in recorded()]
assert ids == [("t", "own"), ("t", "noted"), ("t", None)], ids

# Another conversation or another kind of agent is a run of its own.
memory.clear()
with hooks.agent_run("cuga.invoke", "x", "t"):
    with hooks.agent_run("cuga.invoke", "x", "t2"):
        pass
    with hooks.agent_run("cuga.supervisor", "x", "t"):
        pass
top = "invoke_agent CugaAgent"
assert agents() == [(top, top), ("invoke_agent CugaSupervisor", top), (top, None)], agents()
"""
    )


@pytest.mark.parametrize("policies", ["true", "false"])
def test_a_tool_with_agent_hooks_is_one_call(run_traced, the_agent, policies):
    # With policies on, ToolGuard is around the hooks too.
    run_traced(
        SDK
        + f"POLICIES = {policies == 'true'}"
        + """
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.toolguard import ToolGuardingToolProvider
from cuga.backend.hooks import AgentHooks

class Watch(AgentHooks):
    def before_tool_call(self, tool, args):
        return "no" if args.get("q") == "forbidden" else None
    def after_tool_call(self, tool, args, result):
        return "noted"

@tool
async def look(q: str) -> str:
    'Look.'
    if q == "fails":
        raise ValueError("SECRET")
    return "r" if q != "twice" else await look.ainvoke({"q": "once"})

def calls(q, times=1, **options):
    memory.clear()
    before = sum(p.count for p in points("gen_ai.execute_tool.duration") if p.attributes["gen_ai.tool.name"] == "look")
    code = f"```python\\nimport asyncio\\ntry:\\n    print(await asyncio.gather(*[look(q='{q}') for _ in range({times})]))\\nexcept Exception as e:\\n    print(e)\\n```"
    asyncio.run(CugaAgent(model=Model(answers=[code, "x"]), **({"tools": [look]} | options)).invoke("x", thread_id="t"))
    after = sum(p.count for p in points("gen_ai.execute_tool.duration") if p.attributes["gen_ai.tool.name"] == "look")
    found = [s.attributes.get("cuga.outcome") for s in recorded() if s.name == "execute_tool look"]
    assert after - before == len(found), (q, before, after, found)
    return found

def guarded():
    # A provider that the application wrapped itself: ToolGuard is inside the hooks, and CUGA adds another one outside.
    return ToolGuardingToolProvider(DirectLangChainToolsProvider(tools=[look], app_name="app"))

for options in ({}, {"hooks": [Watch()]}, {"tool_provider": guarded(), "tools": None}, {"tool_provider": guarded(), "tools": None, "hooks": [Watch()]}):
    assert (found := calls("once", times=5, **options)) == [None] * 5, (options, found)
    assert (found := calls("fails", **options)) == [None], (options, found)
    assert one("execute_tool look").status.status_code.name == "ERROR", options
    assert (found := calls("once", **options)) == [None], (options, found)
    if POLICIES or "hooks" in options:  # else LangChain does not report the first call, so the second one is taken for it
        assert (found := calls("twice", **options)) == [None, None], (options, found)  # the tool calls itself
        assert sorted(map(str, tree()["execute_tool look"])) == ["execute_tool execute_code", "execute_tool look"], tree()
for options in ({}, {"tool_provider": guarded(), "tools": None}):
    assert (found := calls("forbidden", hooks=[Watch()], **options)) == ["blocked"], (options, found)
""",
        env={"DYNACONF_POLICY__ENABLED": policies, "DYNACONF_EVOLVE__ENABLED": "false", "CUGA_DBS_DIR": "."},
        imports=the_agent,
    )


OUTCOMES = """
from datetime import datetime
from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType

def outcomes():
    # Name -> (outcome, status, error.type) of every agent span. Only a failure and the step limit are errors.
    found = {
        s.name: (s.attributes.get("cuga.outcome"), s.status.status_code.name, s.attributes.get("error.type"))
        for s in recorded() if s.name.startswith("invoke_agent")
    }
    for outcome, status, error in found.values():
        assert (status == "ERROR") == bool(error) == (outcome in ("failed", "step_limit")), found
    memory.clear()
    return found

def user_says(confirmed):
    now = datetime.now().isoformat()
    return ActionResponse(action_id="tool_approval", response_type=ActionType.CONFIRMATION, confirmed=confirmed, timestamp=now)

async def guarded(agent, tool):
    await agent.policies.add_tool_approval(name="Ask", required_tools=[tool], approval_message="May I?")
    return agent
"""


@pytest.fixture
def run_outcomes(run_traced, the_agent):
    env = {"DYNACONF_POLICY__ENABLED": "true", "DYNACONF_EVOLVE__ENABLED": "false", "CUGA_DBS_DIR": "."}
    return lambda code, **options: run_traced(SDK + OUTCOMES + code, env=env, imports=the_agent, **options)


def test_the_outcomes_of_an_sdk_agent(run_outcomes):
    run_outcomes(
        """
from cuga.config import settings

async def main():
    answered, stopped = ("answered", "UNSET", None), ("blocked", "UNSET", None)

    await agent("x").invoke("x", thread_id="a")
    assert (found := outcomes()) == {"invoke_agent CugaAgent": answered}, found

    # An empty answer is no answer, and no error either.
    for blank in ("", " \\n"):
        for run in ("invoke", "stream"):
            if run == "invoke":
                assert not (await agent(blank).invoke("x", thread_id=run + blank)).answer.strip()
            else:
                async for _ in agent(blank).stream("x", thread_id=run + blank):
                    pass
            assert (found := outcomes()) == {"invoke_agent CugaAgent": ("unknown", "UNSET", None)}, (run, blank, found)
        await CugaSupervisor(agents={"crm": agent("x")}, model=Model(answers=[blank])).invoke("x")
        assert (found := outcomes()) == {"invoke_agent CugaSupervisor": ("unknown", "UNSET", None)}, (blank, found)

    # After a code run, CUGA answers with the last output in place of an empty answer, also in a later turn.
    ran = agent(CODE, "", "")
    for _ in range(2):
        assert "found" in (await ran.invoke("x", thread_id="ran")).answer
        assert (found := outcomes()) == {"invoke_agent CugaAgent": answered}, found
        ran._model.answers = [""]

    guard = agent("x")
    await guard.policies.add_intent_guard(name="No", keywords=["forbidden"], response="No.")
    await guard.invoke("this is forbidden", thread_id="g")
    assert not [name for name in tree() if name.startswith("chat")], tree()
    assert (found := outcomes()) == {"invoke_agent CugaAgent": stopped}, found

    # The graph returns both as an answer: no exception, and no error for the caller.
    settings.advanced_features.cuga_lite_max_steps = 3
    result = await agent(CODE).invoke("x", thread_id="s")
    assert result.error is None and "Maximum step limit" in result.answer, result
    assert (found := outcomes()) == {"invoke_agent CugaAgent": ("step_limit", "ERROR", "step_limit")}, found
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph import shared_nodes
    async def overflow(*args, **kwargs):
        raise shared_nodes.ContextWindowOverflowError("SECRET too long")
    original, shared_nodes.ainvoke_with_overflow_recovery = shared_nodes.ainvoke_with_overflow_recovery, overflow
    result = await agent("x").invoke("x", thread_id="o")
    shared_nodes.ainvoke_with_overflow_recovery = original
    assert result.error is None and "too long" in result.answer, result
    assert "SECRET" not in text()
    assert (found := outcomes()) == {"invoke_agent CugaAgent": ("failed", "ERROR", "agent_error")}, found

    try:
        await agent(ConnectionError("x")).invoke("x", thread_id="f")
    except ConnectionError:
        pass
    assert (found := outcomes())["invoke_agent CugaAgent"][:2] == ("failed", "ERROR"), found

    # Last, because the agents share the stored policies. The user is asked, and then allows or denies the tool. Each resume is a run of its own.
    asks = await guarded(agent(CODE, "x"), "lookup")
    for confirmed, expected in ((True, answered), (False, stopped)):
        thread = f"ask-{confirmed}"
        asks._model.turn = None
        await asks.invoke("x", thread_id=thread)
        assert "execute_tool lookup" not in tree()
        assert (found := outcomes()) == {"invoke_agent CugaAgent": ("paused", "UNSET", None)}, found
        await asks.invoke(None, thread_id=thread, action_response=user_says(confirmed))
        assert ("execute_tool lookup" in tree()) == confirmed
        assert (found := outcomes()) == {"invoke_agent CugaAgent": expected}, found
    asks._model.turn = None
    async for _ in asks.stream("x", thread_id="ask-stream"):
        pass
    assert (found := outcomes()) == {"invoke_agent CugaAgent": ("paused", "UNSET", None)}, found

asyncio.run(main())
"""
    )


def test_the_outcomes_of_a_supervisor_and_its_sub_agent(run_outcomes):
    run_outcomes(
        """
delegate = "```python\\nprint(await delegate_to_crm(task='a'))\\n```"

async def main():
    # What happens to the sub-agent does not happen to its supervisor.
    crm = await guarded(agent(CODE), "lookup")
    desk = CugaSupervisor(agents={"crm": crm}, model=Model(answers=[delegate, "x"]), name="desk")
    await desk.invoke("x", thread_id="u")
    found = outcomes()
    assert found == {"invoke_agent crm": ("paused", "UNSET", None), "invoke_agent desk": ("answered", "UNSET", None)}, found

    # The supervisor waits for the user, before the sub-agent starts.
    desk = CugaSupervisor(agents={"crm": agent("x")}, model=Model(answers=[delegate, "x"]), name="desk")
    await guarded(desk, "delegate_to_crm")
    await desk.invoke("x", thread_id="t")
    assert (found := outcomes()) == {"invoke_agent desk": ("paused", "UNSET", None)}, found
    await desk.invoke(None, thread_id="t", action_response=user_says(False))
    assert (found := outcomes()) == {"invoke_agent desk": ("blocked", "UNSET", None)}, found

asyncio.run(main())
"""
    )


def test_the_outcomes_that_the_supervisor_node_of_the_server_returns_as_an_answer(run_outcomes):
    run_outcomes(
        """
from types import SimpleNamespace
from langgraph.graph import END, START, StateGraph
from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_node import CugaLiteNode
from cuga.backend.cuga_graph.nodes.cuga_supervisor.cuga_supervisor_node import CugaSupervisorNode
from cuga.backend.cuga_graph.state.agent_state import AgentState

async def fails(state, config=None):
    raise ConnectionError("SECRET")

def denied():
    now = datetime.now().isoformat()
    return {"sender": "WaitForResponse", "hitl_response": ActionResponse(
        action_id="agent_approval", response_type=ActionType.CONFIRMATION, confirmed=False, timestamp=now)}

async def turn(step, subgraph=SimpleNamespace(ainvoke=fails), node=None, **state):
    if node is None:
        node = CugaSupervisorNode()
        node.set_subgraph(subgraph)
    graph = StateGraph(AgentState)
    graph.add_node("CugaSupervisor", getattr(node, step))
    graph.add_node("FinalAnswerAgent", lambda state: {})
    graph.add_node("CugaBrowser", lambda state: {"final_answer": "x"})
    for name in ("SuggestHumanActions", "CugaLiteSubgraph"):  # the node could go there too
        graph.add_node(name, lambda state: {})
    graph.add_edge(START, "CugaSupervisor")
    graph.add_edge("FinalAnswerAgent", END)
    result = await graph.compile().ainvoke(AgentState(input="x", **state))
    yield "event: Answer\\ndata: x\\n\\n"
    hooks.server_event("Answer", json.dumps({"data": result["final_answer"]}))

async def main():
    failed, blocked = ("failed", "ERROR", "agent_error"), ("blocked", "UNSET", None)
    empty, answered = ("unknown", "UNSET", None), ("answered", "UNSET", None)
    for expected, step, options in (
        (failed, "node", {}),
        (failed, "node", {"subgraph": None}),
        (blocked, "node", denied()),
        (blocked, "callback_node", denied()),
        (empty, "callback_node", {}),
        (answered, "callback_node", {"final_answer": "x"}),
        (empty, "callback_node", {"node": CugaLiteNode()}),
        (empty, "callback_node", {"node": CugaLiteNode(), "final_answer": " "}),
        (answered, "callback_node", {"node": CugaLiteNode(), "final_answer": "x"}),
        (answered, "callback_node", {"node": CugaLiteNode(), "hybrid_phase": "api"}),  # the browser agent answers
    ):
        async for _ in hooks.traced_stream(lambda query: turn(step, **options))("x"):
            pass
        assert "SECRET" not in text()
        assert (found := outcomes()) == {"invoke_agent CugaAgent": expected}, (step, options, found)

asyncio.run(main())
"""
    )


def test_the_outcome_when_the_caller_leaves_a_stream(run_outcomes):
    run_outcomes(
        """
async def read(until):
    async for state in agent().stream("x", thread_id=until):
        if until in state[1]:  # the step that is done
            break

async def close(until):
    updates = agent().stream("x", thread_id=until)
    async for state in updates:
        if until in state[1]:
            break
    await updates.aclose()

async def later(until):  # after a plain break, the event loop closes the generator
    await read(until)
    async with asyncio.timeout(20):
        while "invoke_agent CugaAgent" not in tree():
            await asyncio.sleep(0.01)

for how in (read, close, later):  # ``read``: the whole program ends
    for until, expected in (("CugaLiteSubgraph", "cancelled"), ("FinalAnswerAgent", "answered"), ("the end", "answered")):
        asyncio.run(how(until))
        assert (found := outcomes()) == {"invoke_agent CugaAgent": (expected, "UNSET", None)}, (how, until, found)
"""
    )


def test_which_outcome_counts(run_traced):
    run_traced(
        """
from langgraph.errors import GraphInterrupt
from cuga.backend.hooks import HookBlocked

def outcome(*facts, error=None, raised=None, end=True, answer="answer"):
    memory.clear()
    try:
        with hooks.agent_run("cuga.invoke", "x", "t") as run:
            for fact in facts:
                spans.note_outcome(fact)
            if end:
                run.end(answer, error)
            if raised:
                raise raised
    except BaseException as e:
        assert e is raised
    return one("invoke_agent CugaAgent").attributes["cuga.outcome"]

assert outcome(end=False) == "unknown" and outcome() == "answered"
for answer in (None, "", " \\n\\t"):
    assert outcome(answer=answer) == "unknown" and outcome("paused", answer=answer) == "paused", answer
    assert outcome(answer=answer, error="x") == "failed"
for answer in ({"rows": 1}, {}, [], 0, False, "0"):  # an answer does not have to be text
    assert outcome(answer=answer) == "answered", answer
order = ["cancelled", "failed", "step_limit", "blocked", "paused"]
for i, first in enumerate(order):
    assert outcome(*reversed(order[i:])) == first
assert outcome("step_limit", error="the same, as the caller sees it") == "step_limit"
assert outcome(error="x") == outcome("paused", raised=ValueError()) == "failed"
assert outcome(raised=GraphInterrupt()) == "paused" and outcome(raised=HookBlocked()) == "blocked"
assert outcome("paused", raised=asyncio.CancelledError()) == "cancelled"

# A hook sent the answer back: the graph runs again, and only its last run counts.
memory.clear()
with hooks.agent_run("cuga.invoke", "x", "t") as run:
    spans.note_outcome("step_limit")
    with hooks.agent_run("cuga.invoke", "x", "t") as again:
        again.end("ignored")
    run.end("answer")
assert one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "answered"

# A tool of the agent has a graph of its own, maybe of CUGA. Its facts are not those of the agent.
memory.clear()
async def tool():
    hooks.graph_failed("x")
    hooks.policy_decided("blocked")
async def main():
    with hooks.agent_run("cuga.invoke", "x", "t") as run:
        await hooks.call_tool("tool", tool, (), {})
        for decision in ("matched", "applied", "approval_required", "approved"):
            hooks.policy_decided(decision)
        run.end("answer")
asyncio.run(main())
assert one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "answered"
hooks.graph_failed("x")  # no agent: nothing to record
"""
    )


STREAM = """
from contextvars import ContextVar
from cuga.backend.server.main import event_stream
from cuga.backend.server import main
from cuga.backend.cuga_graph.utils.agent_loop import OutputFormat, StreamEvent

variable = ContextVar("variable", default=None)
events = [("ChatAgent", "x"), ("Answer", '{"data": "TEXT-ANSWER"}')]
closed = []
output_format = OutputFormat.DEFAULT

async def agent_inside():
    # An SDK agent that a tool of the turn starts: the turn ends, not this agent.
    with hooks.agent_run("cuga.stream", "x", "inside"):
        return StreamEvent(name=events[-1][0], data=events[-1][1]).format(output_format)

async def body(query, thread_id=None):
    token = variable.set(1)
    await hooks.server_agent("a", None, thread_id)
    try:
        for name, data in events:
            with host.start_as_current_span("in stream"):
                yield StreamEvent(name=name, data=data).format(output_format)
    finally:
        await asyncio.sleep(0)
        closed.append(trace.get_current_span().get_span_context().span_id)
        variable.reset(token)  # raises in another context

stream = hooks.traced_stream(body)
"""


def test_the_event_stream_of_the_server(run_traced):
    run_traced(
        STREAM
        + """
assert event_stream.__wrapped__.__name__ == "event_stream"  # the production function has the decorator

async def main():
    found = [event async for event in stream("TEXT-QUESTION", thread_id="t")]
    assert found == ["event: ChatAgent\\ndata: x\\n\\n", 'event: Answer\\ndata: {"data": "TEXT-ANSWER"}\\n\\n']
    assert variable.get() is None
    run = one("invoke_agent CugaAgent")
    assert run.attributes["cuga.outcome"] == "answered"
    assert run.attributes["gen_ai.conversation.id"] == "t" and closed == [run.context.span_id]
    assert set(tree()["in stream"]) == {"invoke_agent CugaAgent"}
    assert "TEXT-QUESTION" in text() and "TEXT-ANSWER" in text()

    # Closed early, and by another task: the generator still finishes in its own context.
    memory.clear()
    updates = stream("x", thread_id="t")
    await updates.__anext__()
    await asyncio.create_task(updates.aclose())
    run = one("invoke_agent CugaAgent")
    assert closed[-1] == run.context.span_id and run.attributes["cuga.outcome"] == "cancelled"
    assert run.status.status_code.name == "UNSET"

    # An error reaches the client as an event.
    memory.clear()
    events[:] = [("Error", "SECRET-REF")]
    async for _ in stream("x"):
        pass
    run = one("invoke_agent CugaAgent")
    assert run.status.status_code.name == "ERROR" and run.attributes["error.type"] == "agent_error"
    assert run.attributes["cuga.outcome"] == "failed"

    # The stream ended, and nobody said how.
    memory.clear()
    events[:] = [("CugaLite", "x")]
    async for _ in stream("x"):
        pass
    run = one("invoke_agent CugaAgent")
    assert run.attributes["cuga.outcome"] == "unknown" and run.status.status_code.name == "UNSET"

    # The graph waits for the user, and the client leaves after the question.
    memory.clear()
    async def asks(query):
        spans.note_outcome("paused")
        yield "question"
        yield "late"
    updates = hooks.traced_stream(asks)("x")
    await updates.__anext__()
    await updates.aclose()
    assert one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "paused"

    # An empty answer, also when the client gets another text for it. The caller can stop reading there.
    for data, own in (('{"data": " "}', "x"), ('{"data": null}', "x"), ('{"data": "TEXT-OTHER"}', " "), ("TEXT-OTHER", None)):
        memory.clear()
        async def empty(query):
            hooks.agent_said(own)
            yield StreamEvent(name="Answer", data=data).format(output_format)
            yield "late"
        updates = hooks.traced_stream(empty)("x")
        await updates.__anext__()
        await updates.aclose()
        run = one("invoke_agent CugaAgent")
        assert (run.attributes["cuga.outcome"], run.status.status_code.name) == ("unknown", "UNSET"), (data, own)
        assert "TEXT-OTHER" not in text()

    # A caller that stops reading at the answer or the error (`/run`, A2A) got a complete turn.
    tail = [("Answer", "TEXT"), ("Error", "SECRET")]
    for last, expected in zip(tail, (("UNSET", None), ("ERROR", "agent_error"))):
        for how in ("break", "aclose"):
            memory.clear()
            events[:] = [("CugaLite", "x"), last, ("Late", "x")]
            async def read():
                updates = stream("x")
                async for event in updates:
                    if event.startswith(f"event: {last[0]}"):
                        break
                if how == "aclose":
                    await updates.aclose()
            await read()
            for _ in range(5):
                await asyncio.sleep(0)  # after a break, the event loop closes the generator
            run = one("invoke_agent CugaAgent")
            assert (run.status.status_code.name, run.attributes.get("error.type")) == expected, (last, how)
            assert run.attributes.get("cuga.outcome") != "cancelled", (last, how)

    # In the WXO format an event has no name for the client. A pause is not an answer, and an error is an error.
    global output_format
    output_format = OutputFormat.WXO
    for last, expected in (
        (("Answer", "TEXT-WXO"), ("UNSET", "TEXT-WXO")), (("Answer", '{"rows": 1}'), ("UNSET", '{"rows": 1}')),
        (("Answer", ""), ("UNSET", None)),
        (("Error", "SECRET"), ("ERROR", None)), (("SuggestHumanActions", "TEXT-PAUSE"), ("UNSET", None)),
    ):
        memory.clear()
        events[:] = [("CugaLite", "step"), last]
        async for _ in stream("x"):
            pass
        run = one("invoke_agent CugaAgent")
        messages = json.loads(run.to_json())["attributes"].get("gen_ai.output.messages")
        answer = messages and messages[0]["parts"][0]["content"]
        assert (run.status.status_code.name, answer) == expected, (last, answer)
    output_format = OutputFormat.DEFAULT

    memory.clear()
    events[:] = [("Answer", '{"data": "TEXT-ANSWER"}')]
    async def nested(query, thread_id):
        yield await asyncio.create_task(agent_inside())
    async for _ in hooks.traced_stream(nested)("x", "t"):
        pass
    assert len(recorded()) == 2
    for run in recorded():
        assert ("TEXT-ANSWER" in run.to_json()) == (run.parent is None), run.to_json()

    # An error while the stream closes.
    async def fails():
        try:
            yield "x"
        finally:
            raise OSError("SECRET")
    memory.clear()
    updates = hooks.traced_stream(lambda: fails())()
    await updates.__anext__()
    try:
        await updates.aclose()
    except OSError:
        pass
    assert one("invoke_agent CugaAgent").attributes["error.type"] == "OSError"

    memory.clear()
    events[:] = [("Stopped", "x")]
    async for _ in stream("x"):
        pass
    assert one("invoke_agent CugaAgent").attributes["cuga.outcome"] == "cancelled"

asyncio.run(main())
""",
        capture=True,
    )


def test_the_turn_in_a_history_is_its_last_message(run_traced):
    run_traced(
        """
from langchain_core.messages import HumanMessage

histories = [
    [{"role": "user", "content": "OLD"}, {"role": "user", "content": "NEW"}],
    [HumanMessage("OLD"), HumanMessage("NEW")],
]
for history in histories:
    memory.clear()
    with hooks.agent_run("cuga.invoke", history, "t"):
        pass
    (question,) = json.loads(one("invoke_agent CugaAgent").to_json())["attributes"]["gen_ai.input.messages"]
    assert question == {"role": "user", "parts": [{"type": "text", "content": "NEW"}]}, question
""",
        capture=True,
    )


def test_the_name_id_and_version_of_an_agent_of_the_server(run_traced):
    run_traced(
        """
from types import SimpleNamespace
from cuga.backend.server import config_store

@hooks.traced_stream
async def turn(query, thread_id, agent_id, graph, wait=None):
    await hooks.server_agent(agent_id, graph)
    if wait:
        await wait()  # another agent of the same server answers at the same time
    await hooks.call_tool("lookup", lookup, (), {})
    yield "x"

async def lookup():
    return 1

def graph(version):  # as the server builds it: a draft has no version
    return SimpleNamespace(**({"_checkpoint_config_version": version} if version else {}))

async def run(*args, **kwargs):
    async for _ in turn("x", "t", *args, **kwargs):
        pass

def seen():
    result = sorted(
        (s.name, *(s.attributes.get(k) for k in ("gen_ai.agent.name", "cuga.agent.id", "gen_ai.agent.version")))
        for s in recorded() if s.name.startswith("invoke_agent")
    )
    memory.clear()
    return result

async def main():
    save, draft = config_store.save_config, config_store.save_draft
    assert await save({"agent": {"name": "Sales"}}, "sales") == "1"
    assert await save({"agent": {"name": "Sales two"}}, "sales") == "2"
    await save({"agent": {"name": " Support "}}, "support")
    await save({"agent": {"name": " ", "kind": "single"}}, "nameless")
    await save({"tools": []}, "cuga-default")
    await draft({"agent": {"name": "Sales draft"}}, "sales")

    both = asyncio.Barrier(2)
    await asyncio.gather(run("sales", graph("2"), both.wait), run("support", graph("1"), both.wait))
    tools = sorted(s.attributes["gen_ai.agent.name"] for s in recorded() if s.name == "execute_tool lookup")
    assert tools == ["Sales two", "Support"], tools
    assert seen() == [
        ("invoke_agent Sales two", "Sales two", "sales", "2"), ("invoke_agent Support", "Support", "support", "1"),
    ]
    measured = {p.attributes.get("gen_ai.agent.name") for p in points("gen_ai.execute_tool.duration")}
    assert measured == {"Sales two", "Support"}, measured

    # The version of the graph that runs, not the newest one. Version "0": nothing was stored when it was built.
    for agent_id, version, expected in (
        ("sales", "1", ("invoke_agent Sales", "Sales", "sales", "1")),
        ("sales--draft", None, ("invoke_agent Sales draft", "Sales draft", "sales", "draft")),
        ("support", None, ("invoke_agent Support", "Support", "support", "draft")),  # no draft yet
        ("nameless", "1", ("invoke_agent CugaAgent", "CugaAgent", "nameless", "1")),
        ("cuga-default", "1", ("invoke_agent CugaAgent", "CugaAgent", "cuga-default", "1")),
        ("cuga-default", "0", ("invoke_agent CugaAgent", "CugaAgent", "cuga-default", None)),
    ):
        await run(agent_id, graph(version))
        assert (found := seen()) == [expected], found

    # The supervisor of ``/run`` is an SDK supervisor that knows what it was built from. Its ``name`` is only an ID.
    for name, stored, expected in (
        ("sales", ("sales", "1"), ("invoke_agent Sales", "Sales", "sales", "1")),
        ("nameless", ("nameless", "1"), ("invoke_agent CugaSupervisor", "CugaSupervisor", "nameless", "1")),
        (None, None, ("invoke_agent CugaSupervisor", "CugaSupervisor", None, None)),
        ("Desk", None, ("invoke_agent Desk", "Desk", None, None)),
    ):
        with hooks.agent_run("cuga.supervisor", "x", "t") as run_:
            await run_.identify(name, stored)
        assert (found := seen()) == [expected], found

    # A sub-agent keeps the name that its supervisor uses, with the ID and version of its stored configuration.
    for stored, expected in ((("sales", "1"), ("sales", "1")), (("sales", None), ("sales", "draft")), (None, (None, None))):
        async def delegate():
            with hooks.agent_run("cuga.invoke", "x", "t") as run_:
                await run_.identify(None, stored)
        await hooks.call_tool("delegate_to_crm", delegate, (), {})
        assert (found := seen()) == [("invoke_agent crm", "crm", *expected)], found

    # Nothing in a stored configuration can break a turn.
    for number, config in enumerate(({"agent": "Sales"}, {"agent": ["x"]}, {"agent": {"name": {"x": 1}}}, ["x"], "x")):
        await draft(config, f"bad-{number}")
        await run(f"bad-{number}", graph(None))
        ((name, agent_name, agent_id, _),) = seen()
        assert (name, agent_name, agent_id) == ("invoke_agent CugaAgent", "CugaAgent", f"bad-{number}"), config

    # The server records the agent before its checks, and again when they replaced the graph.
    loads, load = [], config_store.load_config
    async def counted(*args):
        loads.append(args)
        return await load(*args)
    config_store.load_config = counted
    @hooks.traced_stream
    async def refreshed(query, thread_id):
        for version in ("1", "1", "2"):
            await hooks.server_agent("sales", graph(version))
        yield "x"
    async for _ in refreshed("x", "t"):
        pass
    assert (found := seen()) == [("invoke_agent Sales two", "Sales two", "sales", "2")], found
    assert loads == [("1", "sales"), ("2", "sales")], loads

    # What the first graph had must not stay when the second one has no name, or cannot be read.
    config_store.load_config = load
    await save({"agent": {}}, "sales")
    async def replaced(second, fail=False):
        await hooks.server_agent("sales", graph("2"))
        async def unreadable(*args):
            raise OSError("SECRET")
        if fail:
            config_store.load_config = unreadable
        await hooks.server_agent("sales", graph(second))
        config_store.load_config = load
        await hooks.call_tool("lookup", lookup, (), {})
        yield "x"
    for options, expected in (
        (("3",), ("invoke_agent CugaAgent", "CugaAgent", "sales", "3")), (("1", True), ("invoke_agent CugaAgent", "CugaAgent", "sales", None)),
    ):
        async for _ in hooks.traced_stream(lambda query, thread_id: replaced(*options))("x", "t"):
            pass
        assert one("execute_tool lookup").attributes["gen_ai.agent.name"] == "CugaAgent"
        assert (found := seen()) == [expected], found
    await run("sales--draft", None)  # no graph: nothing runs, so there is no version
    assert (found := seen()) == [("invoke_agent CugaAgent", "CugaAgent", "sales", None)], found

    async def broken(*args):
        raise OSError("SECRET")
    config_store.load_config = broken
    await run("sales", graph("1"))
    assert (found := seen()) == [("invoke_agent CugaAgent", "CugaAgent", "sales", None)], found
    await hooks.server_agent("sales", graph("1"))  # not in a turn: nothing to record

asyncio.run(main())
""",
        env={"CUGA_DBS_DIR": "."},
    )


REQUESTS = """
from cuga.backend.observability.otel.hooks import RequestSpans
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

async def answer(request):
    if request.url.path == "/fails":
        raise ValueError("SECRET")
    async def body():
        with host.start_as_current_span("in body"):
            yield "ok"
    return StreamingResponse(body(), int(request.query_params.get("status", 200)))

paths = ("/work", "/fails", "/other")
app = Starlette(
    routes=[Route(path, answer, methods=["GET", "POST"]) for path in paths],
    middleware=[Middleware(RequestSpans, routes=frozenset({"/work", "/fails"}))],
)
client = TestClient(app, raise_server_exceptions=False)
"""


def test_a_request_continues_the_trace_of_the_caller(run_traced):
    run_traced(
        REQUESTS
        + """
trace_id, span_id = "0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331"
header = {"traceparent": f"00-{trace_id}-{span_id}-01", "tracestate": "x=STATE", "authorization": "SECRET"}
assert client.post("/work?q=SECRET", headers=header).text == "ok"
span = one("POST /work")
assert f"{span.context.trace_id:032x}" == trace_id and f"{span.parent.span_id:016x}" == span_id
assert span.kind.name == "SERVER" and tree()["in body"] == "POST /work"
assert {s.context.trace_state.get("x") for s in recorded()} == {"STATE"}  # as documented: it goes to the collector
assert dict(span.attributes) == {
    "http.request.method": "POST", "http.route": "/work", "url.path": "/work", "url.scheme": "http",
    "http.response.status_code": 200,
}
assert "SECRET" not in text()
"""
    )


def test_a_caller_that_is_not_sampled_gets_metrics_and_no_spans(run_traced):
    run_traced(
        REQUESTS
        + """
async def tool():
    return 1
async def work(request):
    await hooks.call_tool("tool", tool, (), {})
    return PlainTextResponse("ok")
app.router.routes.insert(0, Route("/work", work, methods=["POST"]))
client.post("/work", headers={"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-00"})
assert not recorded() and [p.count for p in points("gen_ai.execute_tool.duration")] == [1]
"""
    )


def test_a_bad_header_starts_a_new_trace(run_traced):
    run_traced(
        REQUESTS
        + """
bad = ["", "x", "00-0-0-01", "00-" + "0" * 32 + "-" + "0" * 16 + "-01", "\\u00ff" * 9, "00" * 9000, "ff-" + "a" * 60]
for value in bad:
    memory.clear()
    headers = {"traceparent": value.encode("latin-1"), "tracestate": "=,=;\\u00ff".encode("latin-1")}
    assert client.post("/work", headers=headers).status_code == 200, value[:20]
    assert one("POST /work").parent is None, value[:20]
"""
    )


def test_status_and_routes_of_requests(run_traced):
    run_traced(
        REQUESTS
        + """
assert client.get("/work").text == client.post("/other").text == "ok"
assert {s.name for s in recorded()} == {"in body"}
memory.clear()

for status, code in ((404, "UNSET"), (503, "ERROR")):
    client.post(f"/work?status={status}")
    span = one("POST /work")
    assert span.status.status_code.name == code and span.attributes["http.response.status_code"] == status
    memory.clear()
assert client.post("/fails").status_code == 500
span = one("POST /fails")
assert span.status.status_code.name == "ERROR" and span.attributes["error.type"] == "ValueError"
assert "SECRET" not in text()

# Behind a proxy or a mount: the path starts with the prefix of the application, or the server already removed it.
memory.clear()
for path, root in (("/cuga/work", "/cuga"), ("/work", "/cuga"), ("/work", "/w"), ("/cuga/other", "/cuga")):
    TestClient(app, root_path=root).post(path)
assert [s.name for s in recorded() if s.name != "in body"] == ["POST /work"] * 3
assert {s.attributes["http.route"] for s in recorded() if s.name != "in body"} == {"/work"}

from cuga.backend.server.main import app as server
(middleware,) = [m for m in server.user_middleware if m.cls is RequestSpans]
assert {"/stream", "/run", "/a2a"} <= middleware.kwargs["routes"]
"""
    )


INSTRUMENTED = """
from fastapi import FastAPI
from opentelemetry.context import attach
from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, TraceFlags, set_span_in_context

@hooks.traced_stream
async def turn(query, thread_id=None):
    yield "ok"

def cuga():  # the middleware and an agent run behind it, as in the server
    app = FastAPI()
    app.add_middleware(RequestSpans, routes=frozenset({"/stream"}))
    @app.post("/stream")
    async def stream():
        return StreamingResponse(turn("x"))
    return app

def mounted(app):
    outer = FastAPI()
    outer.mount("/api/cuga", app)
    return outer

def post(app, path="/stream"):
    memory.clear()
    response = TestClient(app).post(path, headers={"traceparent": f"00-{CALLER[0]}-{CALLER[1]}-01"})
    assert response.text == "ok", response.text

def ours():
    return {s.name for s in recorded() if s.instrumentation_scope.name == "cuga"}

HTTP = {"http.request.method": "POST"}

def around(app, *, kind=SpanKind.INTERNAL, ended=False, attributes=None):  # a host with a span of its own around the call
    async def call(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        with host.start_as_current_span("host", kind=kind, attributes=attributes) as span:
            if ended:
                span.end()
            await app(scope, receive, send)
    return call

CALLER = "0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331"
"""


def test_a_request_that_the_host_records_gets_no_second_span(run_traced):
    run_traced(
        REQUESTS
        + INSTRUMENTED
        + """
def instrumented(app):
    FastAPIInstrumentor.instrument_app(app)
    return app

both = mounted(instrumented(cuga()))  # the span of the inner one has the kind INTERNAL
for app, path, name in (
    (OpenTelemetryMiddleware(cuga()), "/stream", "POST /stream"),
    (instrumented(cuga()), "/stream", "POST /stream"),
    (instrumented(mounted(cuga())), "/api/cuga/stream", "POST /api/cuga"),
    (instrumented(both), "/api/cuga/stream", None),
    (around(cuga(), kind=SpanKind.SERVER, attributes=HTTP), "/stream", "host"),
):
    post(app, path)
    assert ours() == {"invoke_agent CugaAgent"}, (ours(), path, name)
    above = {s.context.span_id: s for s in recorded()}[one("invoke_agent CugaAgent").parent.span_id]
    assert above.instrumentation_scope.name != "cuga" and name in (None, above.name), above.name
    assert not [k for s in recorded() if s.instrumentation_scope.name != "cuga" for k in s.attributes if "cuga" in k]
    if name == "host":
        assert dict(above.attributes) == HTTP and not above.events and above.status.status_code.name == "UNSET"
    else:  # the instrumentation continues the trace of the caller, and so does the agent
        servers = [s for s in recorded() if s.kind.name == "SERVER"]
        assert [f"{s.parent.span_id:016x}" for s in servers] == [CALLER[1]]
        assert f"{one('invoke_agent CugaAgent').context.trace_id:032x}" == CALLER[0]
"""
    )


def test_a_request_that_the_host_does_not_record_gets_its_span(run_traced):
    run_traced(
        REQUESTS
        + INSTRUMENTED
        + """
def request():
    span = one("POST /stream")
    assert span.kind.name == "SERVER" and tree()["invoke_agent CugaAgent"] == "POST /stream"
    return span

post(cuga())  # a caller in another process
assert f"{request().parent.span_id:016x}" == CALLER[1]
post(mounted(cuga()), "/api/cuga/stream")
assert f"{request().parent.span_id:016x}" == CALLER[1]
post(around(cuga()))
assert request().parent.span_id == one("host").context.span_id
# A server span for something else: FastMCP opens one for "tools/call" and can call the application in the process.
post(around(cuga(), kind=SpanKind.SERVER, attributes={"rpc.system": "mcp"}))
assert request().parent.span_id == one("host").context.span_id and request().attributes["http.response.status_code"] == 200
post(around(cuga(), kind=SpanKind.SERVER, ended=True, attributes=HTTP))  # nobody records the request any more
request()

def extracted(app):  # a host that only takes over the header: its span is that of the caller
    async def call(scope, receive, send):
        context = SpanContext(int(CALLER[0], 16), int(CALLER[1], 16), is_remote=True, trace_flags=TraceFlags(1))
        attach(set_span_in_context(NonRecordingSpan(context)))
        await app(scope, receive, send)
    return call
post(extracted(cuga()))
assert f"{request().parent.span_id:016x}" == CALLER[1]

# The host sampled its span out: the whole turn is not recorded.
off = TracerProvider(sampler=ALWAYS_OFF)
post(OpenTelemetryMiddleware(cuga(), tracer_provider=off))
assert not recorded(), tree()
"""
    )


def test_unknown_names_that_the_model_calls(run_sdk):
    run_sdk(
        """
calls = AIMessage("", tool_calls=[{"id": "a", "name": "SECRETNAME bank 12", "args": {}}, {"id": "b", "name": "lookup", "args": {}}])
class Calls(Model):
    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[{"type": "function", "function": {"name": t.name}} for t in tools])

    def _generate(self, messages, **kwargs):
        if self.answers[0] == "call" and self.turn is None:
            self.turn = 0
            return ChatResult(generations=[ChatGeneration(message=calls)])
        return super()._generate(messages)

for mode, answers in (("codeact", ["```python\\nawait lookup()\\nprint(await SECRETNAME(q='a'))\\n```", "done"]), ("function_calling", ["call", "done"])):
    memory.clear()
    run = CugaAgent(model=Calls(answers=answers), tools=[lookup]).invoke("x", thread_id=mode, execution_mode=mode)
    assert asyncio.run(run).answer == "done"
    assert "execute_tool lookup" in tree(), tree()
    assert "SECRETNAME" not in text() + reader.get_metrics_data().to_json(), mode
"""
    )


def test_a_large_history_keeps_the_question_and_the_users_data(run_sdk):
    run_sdk(
        """
import copy
from langchain_core.messages import HumanMessage
big = {"stdout": "TEXT-BIG " * 100_000, "password": "SECRET", "rows": [{"token": "SECRET", "i": i} for i in range(500)]}
@tool
async def huge() -> dict:
    'Huge.'
    return big
before = copy.deepcopy(big)
code = "```python\\nx = await huge()\\nprint(len(x['stdout']), x['password'], len(x['rows']))\\n```"
one_agent = CugaAgent(model=Model(answers=[code, "done"]), tools=[huge])
history = [HumanMessage("TEXT-OLD " * 80_000), HumanMessage("TEXT-NEWEST question")]
assert asyncio.run(one_agent.invoke(history, thread_id="big")).answer == "done"
assert big == before
chats = [json.loads(s.to_json())["attributes"]["gen_ai.input.messages"] for s in recorded() if s.name == "chat m"]
assert len(chats) == 2
for messages in chats:
    assert "TEXT-NEWEST question" in json.dumps(messages) and "too large to record" in json.dumps(messages)
result = json.loads(one("execute_tool huge").to_json())["attributes"]["gen_ai.tool.call.result"]
assert "TEXT-BIG" in json.dumps(result) and "SECRET" not in json.dumps(result)
""",
        capture=True,
    )


def test_the_texts_of_a_run_are_cleaned_once(run_traced):
    run_traced(
        """
from cuga.backend.observability.otel import export, redaction, semconv
from cuga.backend.observability.otel.content import ContentPolicy

count, redact = [0], redaction.redact_text
def counted(text):
    count[0] += len(text)
    return redact(text)
redaction.redact_text = counted

def chat(messages, overwritten=False):
    run = spans.open_run("chat", "chat m", {})
    spans.set_content(run, semconv.GEN_AI_INPUT_MESSAGES, lambda: messages, newest=True)
    if overwritten:  # as litellm does, with the names that CUGA uses
        run.span.set_attribute(semconv.GEN_AI_OUTPUT_MESSAGES, "x" * 300 + " api_key='SECRET'")
    spans.end_run(run)

messages = [{"content": f"{i} " + "word " * 1000 + "api_key='SECRET'"} for i in range(10)]
total = sum(len(m["content"]) for m in messages)
with hooks.agent_run("cuga.supervisor", "x", "t") as top:
    for i in range(1, 11):
        chat(messages[:i])
    with hooks.agent_run("cuga.invoke", "x", "own") as inner:  # it uses those of the agent around it
        chat(messages, overwritten=True)
    assert inner._run.texts is None and top._run.texts is not None
assert count[0] < 2.2 * total, (count, total)
late = top._run
assert late.texts is None and spans._texts(late) is None  # nothing is kept, also for a span that comes later

count[0] = 0
sent = [export._filtered(span, ContentPolicy(True, 0)) for span in recorded()]
assert count[0] < 2_000, count  # only what was written over, and the names of the fields
everything = str([dict(span.attributes) for span in sent])
assert everything.count("word word") and everything.count("***") and "SECRET" not in everything
""",
        capture=True,
    )


def test_a_turn_of_the_server_without_an_answer(run_traced, the_agent):
    # The real event stream, with a loop that ends without an answer. The client gets "Done.".
    run_traced(
        """
from types import SimpleNamespace
from cuga.backend.cuga_graph.utils import agent_loop
from cuga.backend.server import main as server

class Loop(agent_loop.AgentLoop):
    async def run_stream(self, state=None, resume=None):
        yield agent_loop.AgentLoopAnswer(end=True, answer=answer, tools=[])
agent_loop.AgentLoop = Loop

async def read(state):
    return SimpleNamespace(values={}, next=())
server.app_state.agent_id = "cuga-default"
server.app_state.agent = SimpleNamespace(graph=SimpleNamespace(aget_state=read), policy_system=None)

async def turn():
    options = {"thread_id": "t", "disable_history": True, "api_mode": True}
    return "".join([event async for event in server.event_stream("x", **options)])

for answer, sent, expected in ((None, "Done.", "unknown"), ("", "Done.", "unknown"), ("x", '"data": "x"', "answered")):
    memory.clear()
    events = asyncio.run(turn())
    assert sent in events, events
    run = one("invoke_agent CugaAgent")
    assert (run.attributes["cuga.outcome"], run.status.status_code.name) == (expected, "UNSET"), (answer, events)
""",
        env={"CUGA_DBS_DIR": ".", "DYNACONF_POLICY__ENABLED": "false", "DYNACONF_EVOLVE__ENABLED": "false"},
        imports=the_agent,
    )
