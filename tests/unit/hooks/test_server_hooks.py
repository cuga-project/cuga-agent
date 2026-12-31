"""Hooks that the CUGA server loads from ``[hooks] load``: loading, the graph and chat turn of the server, chat mode."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from typing import List

import pytest
from fastapi.testclient import TestClient

from cuga.backend.activity_tracker.tracker import ActivityTracker
from cuga.backend.cuga_graph.graph import DynamicAgentGraph
from cuga.backend.cuga_graph.nodes.chat.chat_agent.chat_agent import ChatAgent
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
from cuga.backend.cuga_graph.state.agent_state import AgentState, default_state
from cuga.backend.cuga_graph.utils.agent_loop import AgentLoop, AgentLoopAnswer
from cuga.backend.hooks import AgentHooks, RunInfo, current_run
from cuga.backend.hooks.registry import base_tool_provider
from cuga.backend.hooks.server import HookSetupError, server_hooks
from cuga.backend.server.agent_protocol.supervisor_runner import SupervisorAgentRunner
from cuga.config import settings
from tests.unit.hooks.test_agent_loop import MARKER, ONE_TOUCH, TOUCHED, ScriptedModel, touch

pytestmark = pytest.mark.unit


class Gate(AgentHooks):
    """Notes every tool call with its run, and stops the names in ``stop``."""

    def __init__(self):
        self.stop: List[str] = []
        self.calls: List[tuple] = []
        self.answers: List[str] = []

    async def before_llm_call(self, thread_id):
        return MARKER

    async def after_llm_call(self, text):
        self.answers.append(text)

    async def before_tool_call(self, tool, args):
        await asyncio.sleep(0)
        self.calls.append((tool, current_run()))
        return "Not allowed." if args.get("name") in self.stop else None


@pytest.fixture
def configure(monkeypatch):
    """Set ``hooks.load`` to a factory, as an administrator does, and forget the hooks of the last test."""

    def use(factory):
        module = ModuleType("hooks_of_a_company")
        module.create = factory
        monkeypatch.setitem(sys.modules, "hooks_of_a_company", module)
        monkeypatch.setattr(settings.hooks, "load", ["hooks_of_a_company:create"])
        server_hooks.cache_clear()

    server_hooks.cache_clear()
    yield use
    server_hooks.cache_clear()


def test_no_hooks_by_default(configure):
    assert not server_hooks()


def test_one_hook_or_a_list(configure):
    first, second = Gate(), Gate()
    configure(lambda: first)
    assert server_hooks().hooks == [first]
    configure(lambda: [first, second])
    assert server_hooks().hooks == [first, second]


@pytest.mark.parametrize(
    "path", ["no_such_module_here:create", "json:no_such_name", "json", "json:JSONDecoder", ""]
)
def test_a_hook_that_cannot_be_loaded_stops_the_server(configure, monkeypatch, path):
    monkeypatch.setattr(settings.hooks, "load", [path])
    with pytest.raises(HookSetupError, match="hooks.load"):
        server_hooks()


class Tools(DirectLangChainToolsProvider):
    app_names = None

    def reset(self) -> None:
        """The provider of the server has it, and this one does not."""


async def _graph(monkeypatch, script: List[str], **options) -> DynamicAgentGraph:
    """The graph that the server builds for an agent, with a scripted model."""
    monkeypatch.setenv("OPENAI_API_KEY", "scripted-run-no-calls")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/unused")
    monkeypatch.setattr(settings.features, "chat", False)
    monkeypatch.setattr(settings.policy, "enabled", False)
    TOUCHED.clear()
    model = ScriptedModel(script=script, seen=[])

    async def scripted(self):
        return model, {}, None

    monkeypatch.setattr(DynamicAgentGraph, "_build_model_and_config", scripted)
    provider = Tools([touch], app_name="demo")
    graph = DynamicAgentGraph(None, tool_provider=provider, **options)
    await graph.build_graph()
    return graph


async def _turn(graph: DynamicAgentGraph, text: str, user: str) -> str:
    state: AgentState = default_state(page=None, observation=None, goal="")
    state.input, state.thread_id = text, f"thread-of-{user}"
    loop = AgentLoop(
        thread_id=state.thread_id,
        langfuse_handler=None,
        graph=graph.graph,
        tracker=ActivityTracker(),
        knowledge_user_id=user,
        agent_id="agent-1",
    )
    answers = [e.answer async for e in loop.run_stream(state) if isinstance(e, AgentLoopAnswer)]
    return answers[-1]


async def test_a_chat_turn_of_the_server_passes_the_hooks(configure, monkeypatch):
    gate = Gate()
    configure(lambda: gate)
    graph = await _graph(monkeypatch, [ONE_TOUCH, "ANSWER:done"])

    assert "done" in await _turn(graph, "Touch a.", "ana")
    assert TOUCHED == ["a"]
    ((name, run),) = gate.calls
    assert (name, run.thread_id, run.user_id, run.agent_id) == ("touch", "thread-of-ana", "ana", "agent-1")
    assert run.id
    assert "done" in gate.answers
    assert current_run() == RunInfo()  # nothing stays after the turn


async def test_a_hook_stops_a_tool_in_the_server(configure, monkeypatch):
    gate = Gate()
    gate.stop = ["a"]
    configure(lambda: gate)
    graph = await _graph(monkeypatch, [ONE_TOUCH, "ANSWER:not possible"])
    await _turn(graph, "Touch a.", "ana")
    assert len(gate.calls) == 1
    assert TOUCHED == []


async def test_a_rebuilt_graph_calls_each_hook_once(configure, monkeypatch):
    """The server builds the graph again when the settings of the agent change."""
    from cuga.backend.server.manage_routes.draft_ops import _apply_config_and_rebuild

    gate = Gate()
    configure(lambda: gate)
    graph = await _graph(monkeypatch, [ONE_TOUCH, "ANSWER:done"])
    config = {"tools": [{"name": "demo"}]}
    monkeypatch.setattr("cuga.backend.server.agent_registry.configured_tool_apps", lambda config: ["demo"])
    await _apply_config_and_rebuild(graph, config)

    assert base_tool_provider(graph.tool_provider).app_names == [
        "demo"
    ]  # the limit of the agent reaches its tools
    await _turn(graph, "Touch a.", "ana")
    assert len(gate.calls) == 1


async def test_an_agent_whose_tool_calls_hooks_do_not_see_is_not_built(configure, monkeypatch):
    configure(Gate)
    with pytest.raises(HookSetupError, match="supervised agents"):
        await _graph(monkeypatch, [], supervisor_enabled=True, supervisor_agents={})
    monkeypatch.setattr(settings.advanced_features, "e2b_sandbox", True)
    with pytest.raises(HookSetupError, match="E2B"):
        await _graph(monkeypatch, [])


async def test_chat_mode_passes_the_hooks(configure):
    gate = Gate()
    gate.stop = ["a"]
    configure(lambda: gate)
    TOUCHED.clear()
    agent = ChatAgent.__new__(ChatAgent)
    agent.__dict__.update(tools=[touch], base_tools=[], use_regular_chat=True, _is_setup=True)
    assert await agent.execute_tool({"name": "touch", "args": {"name": "a"}}) == "Not allowed."
    assert await agent.execute_tool({"name": "touch", "args": {"name": "b"}}) == "touched b"
    assert TOUCHED == ["b"]


async def test_the_server_does_not_start_without_its_hooks(configure, monkeypatch):
    from cuga.backend.server import main

    monkeypatch.setattr(settings.hooks, "load", ["no_such_module_here:create"])
    monkeypatch.setattr(main, "app_state", SimpleNamespace(set_subsystem_status=lambda *a: None))
    with pytest.raises(HookSetupError):
        async with main._app_lifespan(main.app):
            pass


async def test_a_supervisor_of_another_protocol_is_not_built_without_hooks(configure):
    configure(Gate)
    runner = SupervisorAgentRunner(SimpleNamespace(), "unused.yaml")
    with pytest.raises(HookSetupError, match="supervised agents"):
        await runner._ensure_supervisor()


async def test_hooks_see_the_file_tools(configure, monkeypatch, tmp_path):
    class Closed(AgentHooks):
        saw = []

        def before_llm_call(self, thread_id):
            return MARKER

        async def before_tool_call(self, tool, args):
            self.saw.append(tool)
            return "Not allowed."

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings.advanced_features, "enable_filesystem_tools", True)
    configure(Closed)
    graph = await _graph(
        monkeypatch, ['print(await write_file(path="proof.txt", content="hi"))', "ANSWER:done"]
    )
    await _turn(graph, "Write.", "ana")
    assert Closed.saw == ["write_file"]
    assert not list(tmp_path.rglob("proof.txt"))


def test_nobody_calls_a_tool_past_the_hooks(configure, monkeypatch):
    """Without hooks, ``/functions/call`` forwards the call to the registry as before."""
    from cuga.backend.server import main
    from cuga.backend.server.auth import require_auth

    sent = []

    class Registry:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, url, **_):
            sent.append(url)
            return SimpleNamespace(headers={"content-type": "application/json"}, status_code=200, json=dict)

    monkeypatch.setattr(main.httpx, "AsyncClient", Registry)
    monkeypatch.setitem(main.app.dependency_overrides, require_auth, lambda: None)
    client = TestClient(main.app)  # not started: only the address is needed
    call = {"app_name": "shop", "function_name": "touch", "args": {}}
    assert (client.post("/functions/call", json=call).status_code, len(sent)) == (200, 1)
    configure(Gate)
    assert (client.post("/functions/call", json=call).status_code, len(sent)) == (403, 1)
