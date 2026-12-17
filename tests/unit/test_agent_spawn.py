"""Unit tests for the agent_spawn package."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _make_adapter(spawn_futures=None):
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter

    return AgentGraphAdapter(
        tracker=None,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref=None,
        base_tool_provider=None,
        spawn_futures_ref=spawn_futures if spawn_futures is not None else {},
    )


def _get_prompt_template():
    from cuga.backend.llm.utils.helpers import load_one_prompt

    prompts_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "cuga"
        / "backend"
        / "cuga_graph"
        / "nodes"
        / "cuga_lite"
        / "prompts"
    )
    return load_one_prompt(str(prompts_dir / "mcp_prompt.jinja2"), relative_to_caller=False)


# ── Phase 1: Configuration ─────────────────────────────────────────────────


@pytest.mark.unit
def test_agent_spawn_defaults():
    from cuga.config import settings

    assert settings.agent_spawn.enabled is False
    assert settings.agent_spawn.max_spawn_depth == 2
    assert settings.agent_spawn.forward_sync_subagent_events is True
    assert settings.agent_spawn.collect_block_timeout == 120
    assert settings.agent_spawn.max_task_chars == 0
    assert settings.agent_spawn.default_mode == "sync"
    assert settings.agent_spawn.default_share_workspace is False


def test_agent_spawn_package_importable():
    import importlib

    mod = importlib.import_module("cuga.backend.agent_spawn")
    assert mod is not None


# ── Phase 4: SpawnAgentRuntime ─────────────────────────────────────────────


def test_make_thread_id_format():
    import re

    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([])
    tid = rt._make_thread_id()
    assert re.match(r"^sub_cuga_[0-9a-f]{8}$", tid), f"Unexpected thread_id: {tid}"


@pytest.mark.asyncio
async def test_execute_respects_max_spawn_depth():
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime, _spawn_depth

    token = _spawn_depth.set(99)
    try:
        rt = SpawnAgentRuntime([])
        result = await rt.execute("some task")
        assert result.startswith("[SpawnError]")
    finally:
        _spawn_depth.reset(token)


@pytest.mark.asyncio
async def test_execute_async_returns_future_id(monkeypatch):
    import re

    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([])

    async def _fake_execute(task: str) -> str:
        return "result"

    monkeypatch.setattr(rt, "execute", _fake_execute)

    future_id = await rt.execute_async("do something")
    assert future_id.startswith("future_")
    assert re.match(r"^future_[0-9a-f]{8}$", future_id)


# ── Phase 5: spawn_agent / get_agent_result tools + prompt_utils ───────────


def test_create_spawn_tools_returns_two_tools():
    from cuga.backend.agent_spawn.tools import create_spawn_tools

    tools = create_spawn_tools({})
    assert len(tools) == 2
    names = {t.name for t in tools}
    assert "spawn_agent" in names and "get_agent_result" in names


@pytest.mark.asyncio
async def test_get_agent_result_unknown_future_id():
    from cuga.backend.agent_spawn.tools import create_spawn_tools

    futures: dict = {}
    tools = create_spawn_tools(futures)
    get_result = next(t for t in tools if t.name == "get_agent_result")
    result = await get_result.coroutine(future_id="nonexistent")
    assert "Unknown future_id" in result


@pytest.mark.asyncio
async def test_get_agent_result_done_returns_immediately():
    from cuga.backend.agent_spawn.tools import create_spawn_tools

    futures = {"fid_done": {"status": "done", "result": "hello"}}
    tools = create_spawn_tools(futures)
    get_result = next(t for t in tools if t.name == "get_agent_result")
    result = await get_result.coroutine(future_id="fid_done", timeout=5.0)
    assert result == "hello"


@pytest.mark.asyncio
async def test_get_agent_result_timeout():
    from cuga.backend.agent_spawn.tools import create_spawn_tools

    futures = {"fid_run": {"status": "running", "result": None}}
    tools = create_spawn_tools(futures)
    get_result = next(t for t in tools if t.name == "get_agent_result")
    result = await get_result.coroutine(future_id="fid_run", timeout=0.1)
    assert "[SpawnTimeout]" in result
    assert "fid_run" not in futures


@pytest.mark.asyncio
async def test_get_agent_result_timeout_cancels_task(monkeypatch):
    import asyncio

    from cuga.backend.agent_spawn import runtime as rt
    from cuga.backend.agent_spawn.tools import create_spawn_tools

    rt.clear_runtime_caches()
    try:
        parent_cfg = {"configurable": {"thread_id": "thr-timeout"}}
        futures = rt.thread_spawn_futures("thr-timeout")

        async def _fake_execute(self, task, spawn_id="", share_workspace=False):
            await asyncio.sleep(60)
            return "never"

        monkeypatch.setattr(rt.SpawnAgentRuntime, "execute", _fake_execute)
        tools = create_spawn_tools(futures, parent_config=parent_cfg)
        spawn = next(t for t in tools if t.name == "spawn_agent")
        get_result = next(t for t in tools if t.name == "get_agent_result")

        future_id = await spawn.coroutine(task="slow", mode="async")
        result = await get_result.coroutine(future_id=future_id, timeout=0.1)
        assert "[SpawnTimeout]" in result
        assert future_id not in futures
        # Let CancelledError propagate and done-callback clear the bucket.
        for _ in range(20):
            if not rt.pending_spawn_tasks("thr-timeout"):
                break
            await asyncio.sleep(0.01)
        assert rt.pending_spawn_tasks("thr-timeout") == []
    finally:
        rt.clear_runtime_caches()


@pytest.mark.asyncio
async def test_execute_and_store_records_cancelled(monkeypatch):
    import asyncio

    from cuga.backend.agent_spawn import runtime as rt

    rt.clear_runtime_caches()
    try:
        runtime = rt.SpawnAgentRuntime.from_parent(
            parent_config={"configurable": {"thread_id": "thr-c"}},
            spawn_futures_ref={},
        )

        async def _boom(*_a, **_k):
            raise asyncio.CancelledError()

        monkeypatch.setattr(runtime, "execute", _boom)
        with pytest.raises(asyncio.CancelledError):
            await runtime._execute_and_store("future_cancel1", "t")
        assert runtime._spawn_futures["future_cancel1"]["status"] == "cancelled"
    finally:
        rt.clear_runtime_caches()


@pytest.mark.asyncio
async def test_cancel_spawn_future_cancels_running_task():
    import asyncio

    from cuga.backend.agent_spawn import runtime as rt

    rt.clear_runtime_caches()
    try:
        parent = "thr-cancel"
        future_id = "future_deadbeef"

        async def _hang():
            await asyncio.sleep(60)

        task = asyncio.create_task(_hang())
        rt.thread_spawn_futures(parent)[future_id] = {
            "status": "running",
            "result": None,
            "error": None,
        }
        rt._track_task(parent, future_id, task)

        assert rt.cancel_spawn_future(parent, future_id) is True
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()
        entry = rt.thread_spawn_futures(parent)[future_id]
        assert entry["status"] == "timeout"
    finally:
        rt.clear_runtime_caches()


@pytest.mark.asyncio
async def test_wait_pending_spawns_cancels_on_timeout():
    import asyncio

    from cuga.backend.agent_spawn import runtime as rt

    rt.clear_runtime_caches()
    try:
        parent = "thr-wait"

        async def _hang():
            await asyncio.sleep(60)

        task = asyncio.create_task(_hang())
        rt._track_task(parent, "future_wait01", task)
        await rt.wait_pending_spawns(parent, timeout=0.05, cancel_on_timeout=True)
        assert task.cancelled() or task.done()
        assert rt.pending_spawn_tasks(parent) == []
    finally:
        rt.clear_runtime_caches()


def test_wait_pending_spawns_default_timeout_is_five_seconds():
    import inspect

    from cuga.backend.agent_spawn.runtime import wait_pending_spawns

    params = inspect.signature(wait_pending_spawns).parameters
    assert params["timeout"].default == 5.0
    assert params["cancel_on_timeout"].default is True


def test_agent_loop_waits_pending_spawns_with_short_timeout():
    src = Path("src/cuga/backend/cuga_graph/utils/agent_loop.py").read_text(encoding="utf-8")
    assert "wait_pending_spawns(self.thread_id, timeout=5.0)" in src


def test_stop_and_reset_clear_spawn_caches():
    src = Path("src/cuga/backend/server/main.py").read_text(encoding="utf-8")
    assert "clear_runtime_caches(thread_id)" in src
    assert "Failed to clear spawn caches on stop" in src
    assert "Failed to clear spawn caches on reset" in src


def test_format_available_agents_block_adhoc_description():
    from cuga.backend.agent_spawn.prompt_utils import format_available_agents_block

    block = format_available_agents_block()
    assert "spawn_agent" in block
    assert "Ad-hoc" in block
    assert "json.dumps" in block
    assert "print" in block
    assert "opaque" in block
    assert "share_workspace" in block
    assert "both ways" in block


def test_resolve_thread_ids_isolated_by_default():
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([], parent_config={"configurable": {"thread_id": "parent-1"}})
    conversation_id, workspace_id = rt._resolve_thread_ids(share_workspace=False)
    assert conversation_id.startswith("sub_cuga_")
    assert workspace_id == conversation_id


def test_resolve_thread_ids_share_workspace_reuses_parent():
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([], parent_config={"configurable": {"thread_id": "parent-1"}})
    conversation_id, workspace_id = rt._resolve_thread_ids(share_workspace=True)
    assert conversation_id.startswith("sub_cuga_")
    assert workspace_id == "parent-1"
    assert conversation_id != workspace_id


@pytest.mark.unit
@pytest.mark.parametrize("parent_shared", [True, False])
def test_nested_spawn_shares_immediate_parents_workspace(parent_shared):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    root = SpawnAgentRuntime([], parent_config={"configurable": {"thread_id": "root"}})
    parent_id, parent_workspace = root._resolve_thread_ids(share_workspace=parent_shared)
    parent = SpawnAgentRuntime(
        [],
        parent_config={
            "configurable": {
                "thread_id": "checkpoint-thread",
                "logical_thread_id": parent_id,
                "workspace_thread_id": parent_workspace,
            }
        },
    )

    child_id, child_workspace = parent._resolve_thread_ids(share_workspace=True)
    isolated_id, isolated_workspace = parent._resolve_thread_ids(share_workspace=False)

    assert child_workspace == parent_workspace
    assert child_id.startswith("sub_cuga_")
    assert child_id not in {parent_id, child_workspace}
    assert isolated_id == isolated_workspace
    assert isolated_workspace != parent_workspace
    assert parent._parent_thread_id() == parent_id


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("middle_shares_root", [False, True])
@pytest.mark.parametrize(
    ("execution_mode_override", "expected_execution_mode"),
    [(None, "function_calling"), ("codeact", "codeact")],
)
async def test_nested_spawn_inherits_execution_mode_and_rebinds_filesystem(
    monkeypatch, middle_shares_root, execution_mode_override, expected_execution_mode
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from langchain_core.messages import HumanMessage

    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime
    from cuga.backend.cuga_graph.nodes.cuga_lite import model_runtime_profile
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter
    from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import CugaLiteState
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import HostWorkspaceBackend
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
    from cuga.config import settings

    monkeypatch.setattr(settings.agent_spawn, "enabled", True)
    monkeypatch.setattr(settings.agent_spawn, "max_spawn_depth", 2)
    monkeypatch.setattr(settings.policy, "enabled", False)
    monkeypatch.setattr(settings.advanced_features, "enable_filesystem_tools", False)
    monkeypatch.setattr(settings.advanced_features, "enable_shell_tool", False)
    monkeypatch.setattr(settings.advanced_features, "sandbox_mode", "local")
    monkeypatch.setattr(settings.advanced_features, "cuga_lite_execution_mode", "codeact")
    monkeypatch.setattr("cuga.backend.evolve.memory.memory_enabled", AsyncMock(return_value=False))

    def runtime_defaults_for_model(name):
        if name == "profiled-lead":
            return {"cuga_lite_execution_mode": "function_calling"}
        return {}

    monkeypatch.setattr(model_runtime_profile, "runtime_defaults_for_model", runtime_defaults_for_model)

    async def read_workspace(backend, path, *, operation):
        return backend.thread_id

    async def prepare(tools, task, thread_id, config, model_name):
        adapter = AgentGraphAdapter(
            tracker=None,
            base_callbacks=[],
            task_todos_ref=[],
            tools_context_ref=None,
            base_tool_provider=DirectLangChainToolsProvider(tools=tools),
            model=SimpleNamespace(model_name=model_name),
            static_prompt="Test workspace binding.",
        )
        await adapter.build_prepare_node({})(
            CugaLiteState(thread_id=thread_id, chat_messages=[HumanMessage(content=task)]),
            config={"configurable": {**config["configurable"], "thread_id": thread_id}},
        )
        return adapter._tools_context

    observed = {}

    async def run_child(runtime, tools, task, thread_id, config, spawn_id=""):
        child_tools = await prepare(tools, task, thread_id, config, model_name="child-model")
        workspace = await child_tools["read_file"](path="probe.txt")
        observed[task] = (thread_id, workspace, config["configurable"].get("cuga_lite_execution_mode"))
        if task == "middle":
            return await child_tools["spawn_agent"](task="grandchild", mode="sync", share_workspace=True)
        return workspace

    monkeypatch.setattr(HostWorkspaceBackend, "read_text", read_workspace)
    monkeypatch.setattr(SpawnAgentRuntime, "_build_agent", lambda runtime, tools: tools)
    monkeypatch.setattr(SpawnAgentRuntime, "_run_stream", run_child)
    root_tools = await prepare(
        [],
        "root",
        "root-conversation",
        {
            "configurable": {
                "workspace_thread_id": "root-workspace",
                "enable_filesystem_tools": True,
                "cuga_lite_execution_mode": execution_mode_override,
            }
        },
        model_name="profiled-lead",
    )

    assert await root_tools["read_file"](path="probe.txt") == "root-workspace"
    result = await root_tools["spawn_agent"](task="middle", mode="sync", share_workspace=middle_shares_root)

    middle_id, middle_workspace, middle_execution_mode = observed["middle"]
    grandchild_id, grandchild_workspace, grandchild_execution_mode = observed["grandchild"]
    assert middle_id.startswith("sub_cuga_")
    assert grandchild_id.startswith("sub_cuga_")
    assert middle_id != grandchild_id
    expected_workspace = "root-workspace" if middle_shares_root else middle_id
    assert middle_workspace == grandchild_workspace == result == expected_workspace
    assert middle_execution_mode == grandchild_execution_mode == expected_execution_mode


@pytest.mark.asyncio
async def test_execute_share_workspace_sets_workspace_thread_id_in_config(monkeypatch):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    parent_cfg = {"configurable": {"thread_id": "parent-ws"}}
    rt = SpawnAgentRuntime([], parent_config=parent_cfg)
    captured = {}

    monkeypatch.setattr(rt, "_build_agent", lambda tools: object())

    async def _fake_run_stream(agent, task, thread_id, cfg, spawn_id=""):
        captured["thread_id"] = thread_id
        captured["cfg"] = cfg
        return "ok"

    monkeypatch.setattr(rt, "_run_stream", _fake_run_stream)
    monkeypatch.setattr("cuga.backend.agent_spawn.runtime.set_session_attribute", lambda sid: None)
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.sync_langfuse_callbacks_from_config",
        lambda cfg: None,
    )
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.get_langfuse_invoke_config",
        lambda: {"configurable": {}},
    )

    await rt.execute("task", share_workspace=True)
    assert captured["thread_id"].startswith("sub_cuga_")
    assert captured["cfg"]["configurable"]["workspace_thread_id"] == "parent-ws"


def test_agents_prompt_warns_against_nested_fstrings_for_spawn_task():
    from cuga.backend.agent_spawn.prompt_utils import format_available_agents_block
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt

    prompt = create_mcp_prompt(
        [],
        agents_enabled=True,
        agents_prompt_section=format_available_agents_block(),
        prompt_template=_get_prompt_template(),
    )
    assert "json.dumps" in prompt
    assert "triple quotes" in prompt
    assert "Inspect results before follow-up" in prompt
    assert "share_workspace" in prompt
    assert "Named agent" not in prompt
    assert 'name="<agent_name>"' not in prompt


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("execution_mode", ["codeact", "function_calling"])
@pytest.mark.parametrize("spawn_mode, share_workspace", [("sync", False), ("async", True)])
async def test_prepared_prompt_reflects_spawn_tool_defaults(
    monkeypatch, execution_mode, spawn_mode, share_workspace
):
    from unittest.mock import AsyncMock, MagicMock

    from langchain_core.messages import HumanMessage

    from cuga.backend import agent_spawn
    from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import CugaLiteState, create_cuga_lite_graph
    from cuga.config import settings

    monkeypatch.setattr(settings.agent_spawn, "enabled", True)
    monkeypatch.setattr(settings.agent_spawn, "default_mode", spawn_mode)
    monkeypatch.setattr(settings.agent_spawn, "default_share_workspace", share_workspace)
    monkeypatch.setattr(settings.agent_spawn, "max_task_chars", 20)
    monkeypatch.setattr(settings.policy, "enabled", False)
    monkeypatch.setattr("cuga.backend.evolve.memory.memory_enabled", AsyncMock(return_value=False))

    create_spawn_tools = agent_spawn.create_spawn_tools
    created_tools = []

    def create_tools_and_update_settings(spawn_futures, parent_config, parent_structured_tools, *, options):
        created_tools.extend(
            create_spawn_tools(spawn_futures, parent_config, parent_structured_tools, options=options)
        )
        # Settings reload after tools are built must not alter their prepared prompt.
        settings.agent_spawn.default_mode = "async" if spawn_mode == "sync" else "sync"
        settings.agent_spawn.default_share_workspace = not share_workspace
        settings.agent_spawn.max_task_chars = 1
        return created_tools

    monkeypatch.setattr(agent_spawn, "create_spawn_tools", create_tools_and_update_settings)
    provider = MagicMock()
    provider.get_all_tools = AsyncMock(return_value=[])
    provider.get_apps = AsyncMock(return_value=[])
    graph = create_cuga_lite_graph(model=MagicMock(), tool_provider=provider, apps_list=[]).compile(
        interrupt_after=["prepare"]
    )

    result = await graph.ainvoke(
        CugaLiteState(chat_messages=[HumanMessage(content="Delegate this task")]),
        config={"configurable": {"thread_id": "spawn-prompt", "cuga_lite_execution_mode": execution_mode}},
    )

    prompt = result["prepared_prompt"]
    spawn_tool = next(tool for tool in created_tools if tool.name == "spawn_agent")
    properties = spawn_tool.args_schema.model_json_schema()["properties"]
    assert properties["mode"]["default"] == spawn_mode
    assert properties["share_workspace"]["default"] is share_workspace
    assert properties["task"]["maxLength"] == 20
    assert "agent_spawn.max_task_chars (20)" in await spawn_tool.coroutine(task="x" * 21)
    assert f"The default is `mode='{spawn_mode}'`." in prompt
    assert f"The default is `share_workspace={share_workspace}`." in prompt
    assert "It waits and returns the subagent's result." in prompt
    assert "It returns a `future_id` immediately." in prompt
    assert "Use `share_workspace=False` for an isolated empty workspace" in prompt
    assert "Use `share_workspace=True` to share the workspace both ways" in prompt
    assert "Default spawn uses an isolated empty workspace" not in prompt
    if execution_mode == "function_calling":
        assert "await spawn_agent" not in prompt
        assert "code block" not in prompt
    else:
        assert 'mode="sync"' in prompt
        assert 'mode="async"' in prompt


# ── Phase 6: Graph Closure (spawn_futures ref) ─────────────────────────────


def test_create_cuga_lite_graph_no_regression():
    from unittest.mock import MagicMock

    from langchain_core.language_models import BaseChatModel

    from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import create_cuga_lite_graph

    model = MagicMock(spec=BaseChatModel)
    graph = create_cuga_lite_graph(model=model)
    assert graph is not None


def test_spawn_futures_closure_is_shared():
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter

    spawn_futures: dict = {}
    adapter = AgentGraphAdapter(
        tracker=None,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref=None,
        base_tool_provider=None,
        spawn_futures_ref=spawn_futures,
    )
    assert adapter._spawn_futures is spawn_futures
    spawn_futures["key"] = "value"
    assert adapter._spawn_futures["key"] == "value"


def test_agent_graph_adapter_spawn_futures_default_is_empty_dict():
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter

    adapter = AgentGraphAdapter(
        tracker=None,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref=None,
        base_tool_provider=None,
    )
    assert isinstance(adapter._spawn_futures, dict)
    assert len(adapter._spawn_futures) == 0


# ── Phase 8: MCP Prompt Template ──────────────────────────────────────────


def test_agents_block_absent_when_disabled():
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt

    prompt = create_mcp_prompt([], agents_enabled=False, prompt_template=_get_prompt_template())
    assert "available_agents" not in prompt
    assert "spawn_agent" not in prompt


def test_agents_block_present_when_enabled():
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt

    prompt = create_mcp_prompt(
        [],
        agents_enabled=True,
        agents_prompt_section="<available_agents>\n- **a**: desc\n</available_agents>",
        prompt_template=_get_prompt_template(),
    )
    assert "<available_agents>" in prompt
    assert "spawn_agent" in prompt


def test_prompt_renders_without_jinja_errors_disabled():
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt

    create_mcp_prompt([], agents_enabled=False, prompt_template=_get_prompt_template())


def test_prompt_renders_without_jinja_errors_enabled():
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt

    create_mcp_prompt(
        [],
        agents_enabled=True,
        agents_prompt_section="x",
        prompt_template=_get_prompt_template(),
    )


# ── Phase 9: Stream Events ─────────────────────────────────────────────────


def test_emit_noop_without_callback():
    from cuga.backend.agent_spawn.runtime import _emit

    _emit("SpawnAgent", {})  # must not raise


def test_set_event_callback_and_emit():
    from cuga.backend.agent_spawn import runtime

    events: list = []
    token = runtime.set_event_callback(lambda name, data: events.append((name, data)))
    try:
        runtime._emit("SpawnAgent", {"agent_name": "x"})
        assert len(events) == 1
        assert events[0][0] == "SpawnAgent"
        assert events[0][1]["agent_name"] == "x"
    finally:
        runtime.reset_event_callback(token)


@pytest.mark.asyncio
async def test_event_callbacks_are_isolated_across_concurrent_contexts():
    """Regression: concurrent sessions must not share one process-global callback."""
    import asyncio

    from cuga.backend.agent_spawn import runtime

    q_a: asyncio.Queue = asyncio.Queue()
    q_b: asyncio.Queue = asyncio.Queue()

    async def session(label: str, queue: asyncio.Queue):
        token = runtime.set_event_callback(lambda name, data: queue.put_nowait((label, name, data)))
        try:
            await asyncio.sleep(0.01)  # overlap with the other session
            runtime._emit("SpawnAgent", {"agent_name": label})
            await asyncio.sleep(0.01)
        finally:
            runtime.reset_event_callback(token)

    await asyncio.gather(session("A", q_a), session("B", q_b))

    assert q_a.qsize() == 1
    assert q_b.qsize() == 1
    assert q_a.get_nowait()[0] == "A"
    assert q_b.get_nowait()[0] == "B"


@pytest.mark.asyncio
async def test_execute_emits_spawn_agent_and_result_events(monkeypatch):
    from cuga.backend.agent_spawn import runtime
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([])

    events: list = []
    token = runtime.set_event_callback(lambda name, data: events.append((name, data)))

    async def _fake_run_stream(agent, task, thread_id, cfg, spawn_id=""):
        return "mocked-answer"

    monkeypatch.setattr(rt, "_build_agent", lambda tools: object())
    monkeypatch.setattr(rt, "_build_invoke_config", lambda workspace_thread_id="": {})
    monkeypatch.setattr(rt, "_run_stream", _fake_run_stream)

    try:
        result = await rt.execute("do something")
        assert result == "mocked-answer"
        names = [e[0] for e in events]
        assert "SpawnAgent" in names
        assert "SpawnAgentResult" in names
        spawn = next(e for e in events if e[0] == "SpawnAgent")
        assert spawn[1]["spawn_id"]
    finally:
        runtime.reset_event_callback(token)


def test_build_agent_returns_fresh_instance_each_call(monkeypatch):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime, _SUBAGENT_SPECIAL_INSTRUCTIONS

    created = []

    class FakeAgent:
        def __init__(self, tools=None, special_instructions=None):
            created.append(self)
            self.tools = tools
            self.special_instructions = special_instructions

    monkeypatch.setattr("cuga.sdk.CugaAgent", FakeAgent)

    rt = SpawnAgentRuntime([])
    a1 = rt._build_agent([])
    a2 = rt._build_agent([])
    assert a1 is not a2
    assert len(created) == 2
    assert a1.special_instructions == _SUBAGENT_SPECIAL_INSTRUCTIONS


@pytest.mark.asyncio
async def test_forward_sync_subagent_events_includes_subagent_key(monkeypatch):
    from cuga.backend.agent_spawn import runtime
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([])

    events: list = []
    token = runtime.set_event_callback(lambda name, data: events.append((name, data)))

    class FakeAgent:
        async def stream(self, task, thread_id, config):
            yield ((), {"FinalAnswerAgent": {"script": "print('hi')", "final_answer": "done"}})

    try:
        result = await rt._run_stream(FakeAgent(), "task", "t_id", {})
        assert result == "done"
        code_agent_events = [e for e in events if e[0] == "CodeAgent"]
        assert len(code_agent_events) == 1
        assert code_agent_events[0][1]["subagent"] == "SubCuga"
    finally:
        runtime.reset_event_callback(token)


def test_thread_spawn_futures_are_isolated_per_thread():
    from cuga.backend.agent_spawn.runtime import clear_runtime_caches, thread_spawn_futures

    clear_runtime_caches()
    try:
        a = thread_spawn_futures("thread-a")
        b = thread_spawn_futures("thread-b")
        a["f1"] = {"status": "running"}
        assert "f1" not in b
        assert thread_spawn_futures("thread-a") is a
    finally:
        clear_runtime_caches()


@pytest.mark.asyncio
async def test_execute_emits_error_event_on_failure(monkeypatch):
    from cuga.backend.agent_spawn import runtime
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    rt = SpawnAgentRuntime([])
    events: list = []
    token = runtime.set_event_callback(lambda name, data: events.append((name, data)))

    monkeypatch.setattr(rt, "_build_agent", lambda tools: object())
    monkeypatch.setattr(rt, "_build_invoke_config", lambda workspace_thread_id="": {})

    async def _boom(*_a, **_k):
        raise RuntimeError("subagent crashed")

    monkeypatch.setattr(rt, "_run_stream", _boom)
    monkeypatch.setattr("cuga.backend.agent_spawn.runtime.set_session_attribute", lambda sid: None)

    try:
        result = await rt.execute("task")
        assert "[SpawnError]" in result
        results = [e for e in events if e[0] == "SpawnAgentResult"]
        assert len(results) == 1
        assert results[0][1]["status"] == "error"
    finally:
        runtime.reset_event_callback(token)


# ── Phase 10: Observability (Langfuse + OTEL) ──────────────────────────────


def test_build_invoke_config_syncs_langfuse_callbacks(monkeypatch):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    sync_calls = []
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.sync_langfuse_callbacks_from_config",
        lambda cfg: sync_calls.append(cfg),
    )
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.get_langfuse_invoke_config",
        lambda: {"callbacks": []},
    )

    parent_cfg = {"configurable": {"thread_id": "parent-thread"}}
    rt = SpawnAgentRuntime([], parent_config=parent_cfg)
    rt._build_invoke_config()

    assert len(sync_calls) == 1
    assert sync_calls[0] is parent_cfg


def test_build_invoke_config_preserves_parent_skills(monkeypatch):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.sync_langfuse_callbacks_from_config",
        lambda cfg: None,
    )
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.get_langfuse_invoke_config",
        lambda: {"configurable": {"thread_id": "child-fresh"}},
    )

    parent_cfg = {
        "configurable": {
            "thread_id": "parent-thread",
            "skills_enabled": True,
            "skills_folder": "/tmp/skills-root",
        }
    }
    rt = SpawnAgentRuntime([], parent_config=parent_cfg)
    cfg = rt._build_invoke_config(workspace_thread_id="ws-1")

    assert cfg["configurable"]["skills_enabled"] is True
    assert cfg["configurable"]["skills_folder"] == "/tmp/skills-root"
    assert cfg["configurable"]["workspace_thread_id"] == "ws-1"


@pytest.mark.asyncio
async def test_sync_spawn_agent_timeout(monkeypatch):
    import asyncio

    from cuga.backend.agent_spawn.tools import create_spawn_tools

    async def _hang(self, task, spawn_id="", share_workspace=False):
        await asyncio.sleep(60)
        return "never"

    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.SpawnAgentRuntime.execute",
        _hang,
    )

    tools = create_spawn_tools({})
    spawn = next(t for t in tools if t.name == "spawn_agent")
    result = await spawn.coroutine(task="slow", mode="sync", timeout=0.05)
    assert result.startswith("[SpawnTimeout]")


@pytest.mark.asyncio
async def test_track_task_done_does_not_evict_fresh_bucket():
    import asyncio

    from cuga.backend.agent_spawn import runtime as rt

    rt.clear_runtime_caches()
    try:
        parent = "thr-reuse"

        async def _hang():
            await asyncio.sleep(60)

        old_task = asyncio.create_task(_hang())
        rt._track_task(parent, "future_old", old_task)

        # Cancel/pop the old bucket, then track a fresh task under the same key
        # before the old task's done callback runs.
        rt.clear_runtime_caches(parent)
        new_task = asyncio.create_task(_hang())
        rt._track_task(parent, "future_new", new_task)

        with pytest.raises(asyncio.CancelledError):
            await old_task
        await asyncio.sleep(0)

        assert parent in rt._tasks_by_thread
        assert new_task in rt._tasks_by_thread[parent]
        new_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await new_task
    finally:
        rt.clear_runtime_caches()


@pytest.mark.asyncio
async def test_execute_calls_set_session_attribute(monkeypatch):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    session_calls = []
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.set_session_attribute",
        lambda sid: session_calls.append(sid),
    )

    parent_cfg = {"configurable": {"thread_id": "parent-thread"}}
    rt = SpawnAgentRuntime([], parent_config=parent_cfg)

    rt._build_invoke_config = lambda workspace_thread_id="": {}
    rt._build_agent = lambda tools: object()

    async def _fake_run_stream(agent, task, thread_id, cfg, spawn_id=""):
        return "done"

    monkeypatch.setattr(rt, "_run_stream", _fake_run_stream)

    await rt.execute("task")
    assert "parent-thread" in session_calls


@pytest.mark.asyncio
async def test_execute_async_calls_set_session_before_create_task(monkeypatch):
    import asyncio

    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    call_order: list[str] = []

    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.set_session_attribute",
        lambda sid: call_order.append(f"set_session:{sid}"),
    )

    original_create_task = asyncio.create_task

    def _tracked_create_task(coro, **kw):
        call_order.append("create_task")
        return original_create_task(coro, **kw)

    monkeypatch.setattr(asyncio, "create_task", _tracked_create_task)

    parent_cfg = {"configurable": {"thread_id": "async-thread"}}
    rt = SpawnAgentRuntime([], parent_config=parent_cfg)

    async def _fake_execute(task, spawn_id="", share_workspace=False):
        return "done"

    monkeypatch.setattr(rt, "execute", _fake_execute)

    await rt.execute_async("async task")

    set_idx = next(i for i, s in enumerate(call_order) if s.startswith("set_session"))
    task_idx = call_order.index("create_task")
    assert set_idx < task_idx, f"set_session_attribute not before create_task: {call_order}"


# ── Issue #1224: Execution mode forwarding, max_task_chars, configurable defaults ──


@pytest.mark.unit
def test_build_invoke_config_forwards_execution_mode(monkeypatch):
    from cuga.backend.agent_spawn.runtime import SpawnAgentRuntime

    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.sync_langfuse_callbacks_from_config",
        lambda cfg: None,
    )
    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.get_langfuse_invoke_config",
        lambda: {"configurable": {}},
    )

    parent_cfg = {
        "configurable": {
            "thread_id": "parent-fc",
            "cuga_lite_execution_mode": "function_calling",
        }
    }
    rt = SpawnAgentRuntime([], parent_config=parent_cfg)
    cfg = rt._build_invoke_config()
    assert cfg["configurable"]["cuga_lite_execution_mode"] == "function_calling"

    # Absent or None on parent should not inject a None override into child config.
    rt_none = SpawnAgentRuntime(
        [], parent_config={"configurable": {"thread_id": "parent-none", "cuga_lite_execution_mode": None}}
    )
    cfg_none = rt_none._build_invoke_config()
    assert "cuga_lite_execution_mode" not in cfg_none.get("configurable", {})


@pytest.mark.unit
@pytest.mark.asyncio
async def test_spawn_agent_schema_omits_max_length_when_zero(monkeypatch):
    from cuga.backend.agent_spawn.tools import create_spawn_tools
    from cuga.config import settings

    monkeypatch.setattr(settings.agent_spawn, "max_task_chars", 0, raising=False)

    received: list[str] = []

    async def _fake_execute(self, task, spawn_id="", share_workspace=False):
        received.append(task)
        return "ok"

    monkeypatch.setattr("cuga.backend.agent_spawn.runtime.SpawnAgentRuntime.execute", _fake_execute)

    tools = create_spawn_tools({})
    spawn = next(t for t in tools if t.name == "spawn_agent")
    task_schema = spawn.args_schema.model_json_schema()["properties"]["task"]
    assert "maxLength" not in task_schema

    long_task = "a" * 5000
    result = await spawn.coroutine(task=long_task)
    assert result == "ok"
    assert received == [long_task]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_spawn_agent_max_task_chars_advertised_and_enforced(monkeypatch):
    from cuga.backend.agent_spawn.tools import create_spawn_tools
    from cuga.config import settings

    monkeypatch.setattr(settings.agent_spawn, "max_task_chars", 50, raising=False)

    called = False

    async def _fake_execute(self, task, spawn_id="", share_workspace=False):
        nonlocal called
        called = True
        return "ok"

    monkeypatch.setattr("cuga.backend.agent_spawn.runtime.SpawnAgentRuntime.execute", _fake_execute)

    tools = create_spawn_tools({})
    spawn = next(t for t in tools if t.name == "spawn_agent")
    task_schema = spawn.args_schema.model_json_schema()["properties"]["task"]
    assert task_schema["maxLength"] == 50

    over = await spawn.coroutine(task="x" * 51)
    assert over.startswith("[SpawnError]")
    assert "50" in over
    assert called is False

    within = await spawn.coroutine(task="x" * 50)
    assert within == "ok"
    assert called is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_spawn_agent_uses_configured_default_mode_and_share_workspace(monkeypatch):
    from cuga.backend.agent_spawn.tools import create_spawn_tools
    from cuga.config import settings

    monkeypatch.setattr(settings.agent_spawn, "default_mode", "async", raising=False)
    monkeypatch.setattr(settings.agent_spawn, "default_share_workspace", True, raising=False)

    async_calls: list[tuple[str, bool]] = []
    sync_calls: list[tuple[str, bool]] = []

    async def _fake_execute_async(self, task, share_workspace=False):
        async_calls.append((task, share_workspace))
        return "future_12345678"

    async def _fake_execute(self, task, spawn_id="", share_workspace=False):
        sync_calls.append((task, share_workspace))
        return "sync_ok"

    monkeypatch.setattr(
        "cuga.backend.agent_spawn.runtime.SpawnAgentRuntime.execute_async",
        _fake_execute_async,
    )
    monkeypatch.setattr("cuga.backend.agent_spawn.runtime.SpawnAgentRuntime.execute", _fake_execute)

    tools = create_spawn_tools({})
    spawn = next(t for t in tools if t.name == "spawn_agent")

    props = spawn.args_schema.model_json_schema()["properties"]
    assert props["mode"]["default"] == "async"
    assert props["share_workspace"]["default"] is True
    assert "mode='async' (default)" in spawn.description
    assert "share_workspace=True (default)" in spawn.description

    # Omitting mode and share_workspace uses configured defaults.
    res_default = await spawn.coroutine(task="bg task")
    assert res_default == "future_12345678"
    assert async_calls == [("bg task", True)]

    # Explicit arguments still override the configured defaults.
    res_override = await spawn.coroutine(task="fg task", mode="sync", share_workspace=False)
    assert res_override == "sync_ok"
    assert sync_calls == [("fg task", False)]
