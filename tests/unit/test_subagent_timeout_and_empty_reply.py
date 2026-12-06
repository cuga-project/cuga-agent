"""Unit tests for Issue #1218: empty sub-agent replies and collect_block_timeout."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from cuga.backend.agent_spawn.runtime import SPAWN_EMPTY_REPLY, SpawnAgentRuntime
from cuga.backend.agent_spawn.tools import SpawnAgentInput, create_spawn_tools
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.sandbox_node import (
    is_subagent_only_block,
    resolve_sandbox_block_timeout,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import CugaLiteState
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.code_executor import CodeExecutor
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import ExecdExecutor, tool_callback
from cuga.config import settings

pytestmark = pytest.mark.unit


@pytest.mark.unit
async def test_spawn_runtime_returns_spawn_empty_on_blank_answer(monkeypatch):
    """SpawnAgentRuntime.execute reports [SpawnEmpty] when the sub-agent returns no answer."""
    rt = SpawnAgentRuntime([])
    monkeypatch.setattr(rt, "_build_agent", lambda tools: object())
    monkeypatch.setattr(rt, "_run_stream", AsyncMock(return_value="   "))

    result = await rt.execute("find the report")
    assert result == SPAWN_EMPTY_REPLY
    assert result == "[SpawnEmpty] the sub-agent finished without an answer"


@pytest.mark.unit
async def test_spawn_runtime_async_stores_spawn_empty_on_blank_answer(monkeypatch):
    """Async sub-agent also stores [SpawnEmpty] when the sub-agent finishes without an answer."""
    futures: dict = {}
    rt = SpawnAgentRuntime([], spawn_futures_ref=futures)
    monkeypatch.setattr(rt, "_build_agent", lambda tools: object())
    monkeypatch.setattr(rt, "_run_stream", AsyncMock(return_value=""))

    fid = await rt.execute_async("background task")
    await asyncio.sleep(0.05)

    assert futures[fid]["status"] == "done"
    assert futures[fid]["result"] == SPAWN_EMPTY_REPLY


@pytest.mark.unit
def test_spawn_agent_timeout_default_matches_collect_block_timeout(monkeypatch):
    """spawn_agent args_schema default and description reflect agent_spawn.collect_block_timeout."""
    assert SpawnAgentInput.model_fields["timeout"].default == 120.0
    assert "120s" in (SpawnAgentInput.model_fields["timeout"].description or "")
    assert "300" not in (SpawnAgentInput.model_fields["timeout"].description or "")

    monkeypatch.setattr(settings.agent_spawn, "collect_block_timeout", 90, raising=False)
    tools = create_spawn_tools({})
    spawn_tool = next(t for t in tools if t.name == "spawn_agent")
    timeout_field = spawn_tool.args_schema.model_fields["timeout"]
    assert timeout_field.default == 90.0
    assert "90s" in (timeout_field.description or "")


@pytest.mark.unit
@pytest.mark.parametrize(
    "fc_plan,code,expected",
    [
        # FC blocks
        ([{"target": "spawn_agent", "var": "tool_result_1"}], None, True),
        (
            [
                {"target": "get_agent_result", "var": "tool_result_1"},
                {"target": "get_agent_result", "var": "tool_result_2"},
            ],
            None,
            True,
        ),
        (
            [
                {"target": "spawn_agent", "var": "tool_result_1"},
                {"target": "search_docs", "var": "tool_result_2"},
            ],
            None,
            False,
        ),
        ([{"target": "search_docs", "var": "tool_result_1"}], None, False),
        ([{"target": "spawn_agent", "var": None}], None, False),
        # CodeAct blocks
        (None, 'res = await spawn_agent(task="summarize")\nprint(res)', True),
        (
            None,
            'r1, r2 = await asyncio.gather(get_agent_result(f1), get_agent_result(f2))\nprint(json.dumps([r1, r2]))',
            True,
        ),
        (None, 'x = await fetch_data()\nres = await spawn_agent(task=str(x))', False),
        (None, 'await asyncio.sleep(5)\nres = await spawn_agent(task="x")', False),
        (None, 'x = await fetch_data()\nprint(x)', False),
        (None, "def broken(:", False),
        (None, "", False),
    ],
)
def test_is_subagent_only_block(fc_plan, code, expected):
    """Sub-agent-only detection covers FC, CodeAct, and mixed blocks."""
    assert is_subagent_only_block(fc_plan, code) is expected


@pytest.mark.unit
def test_resolve_sandbox_block_timeout_uses_collect_timeout_only_for_subagent_blocks(monkeypatch):
    """Sub-agent-only blocks use agent_spawn.collect_block_timeout; mixed/other blocks use sandbox_execution_timeout."""
    monkeypatch.setattr(settings.agent_spawn, "collect_block_timeout", 120, raising=False)
    monkeypatch.setattr(settings.advanced_features, "sandbox_execution_timeout", 30, raising=False)

    timeout, is_sub = resolve_sandbox_block_timeout([{"target": "spawn_agent", "var": "tool_result_1"}], None)
    assert is_sub is True
    assert timeout == 121.0

    timeout_codeact, is_sub_codeact = resolve_sandbox_block_timeout(
        None, 'res = await spawn_agent(task="hello")\nprint(res)'
    )
    assert is_sub_codeact is True
    assert timeout_codeact == 121.0

    timeout_mixed, is_sub_mixed = resolve_sandbox_block_timeout(
        None, 'a = await other_tool()\nb = await spawn_agent(task=a)'
    )
    assert is_sub_mixed is False
    assert timeout_mixed == 30.0


@pytest.mark.unit
async def test_spawn_timeout_reaches_the_block_before_outer_deadline(monkeypatch):
    monkeypatch.setattr(settings.agent_spawn, "collect_block_timeout", 0.01)

    async def slow_child(self, task, *, share_workspace=False):
        await asyncio.sleep(2)

    monkeypatch.setattr(SpawnAgentRuntime, "execute", slow_child)
    spawn, _ = create_spawn_tools({})
    script = 'result = await spawn_agent(task="wait")'
    timeout, is_subagent_block = resolve_sandbox_block_timeout(None, script)
    assert is_subagent_block
    output, variables = await CodeExecutor.eval_with_tools_async(
        code=script,
        _locals={"spawn_agent": spawn.coroutine},
        state=CugaLiteState(),
        mode="local",
        execution_timeout=timeout,
        raise_on_timeout=False,
    )

    assert "Execution timed out" not in output
    assert variables["result"] == "[SpawnTimeout] sync spawn_agent did not complete within 0.01s"


@pytest.mark.unit
async def test_execd_uses_subagent_deadline_for_runner_and_transport(monkeypatch):
    monkeypatch.setattr(settings.agent_spawn, "collect_block_timeout", 120.5)
    monkeypatch.setattr(settings.advanced_features, "execd_execution_timeout", 30)
    monkeypatch.setattr(tool_callback, "callback_url", lambda: "http://cuga.test")
    received = {}

    async def fake_execute(context_id, code, *, block_timeout=None):
        received.update(code=code, timeout=block_timeout)
        return ""

    monkeypatch.setattr(ExecdExecutor, "_context_for_thread", AsyncMock(return_value="context"))
    monkeypatch.setattr(ExecdExecutor, "_execute", staticmethod(fake_execute))
    spawn, _ = create_spawn_tools({})
    script = 'result = await spawn_agent(task="wait")'
    timeout, is_subagent_block = resolve_sandbox_block_timeout(None, script)
    assert is_subagent_block
    await CodeExecutor.eval_with_tools_async(
        code=script,
        _locals={"spawn_agent": spawn.coroutine},
        state=CugaLiteState(),
        mode="execd",
        execution_timeout=timeout,
        raise_on_timeout=False,
    )

    assert received["timeout"] == 122
    assert "timeout=122" in received["code"]
