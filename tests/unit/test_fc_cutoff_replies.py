"""Unit tests for Issue #1225: cut-off model replies and deep tool-call nesting in FC mode."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END

from cuga.backend.agent_spawn.runtime import _spawn_depth
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import (
    FC_SUBAGENT_TRUNCATED_MARKER,
    FC_TRUNCATED_TEXT_ERROR,
    FC_TRUNCATED_TOOL_CALL_REPLY,
    AgentGraphAdapter,
)
from cuga.backend.cuga_graph.utils.surrogates import (
    DEEP_NESTING_PLACEHOLDER,
    MAX_TOOL_ARG_DEPTH,
    cap_tool_call_nesting,
    repair_message,
)
from cuga.backend.llm.finish_reason import (
    extract_finish_reason,
    is_length_finish_reason,
    is_response_truncated,
)

pytestmark = pytest.mark.unit

_UNBOUND = object()
_FC = {"cuga_lite_execution_mode": "function_calling"}


class _SequenceModel:
    """Fake bound model returning a sequence of responses in order."""

    def __init__(self, responses: List[Any]):
        self._responses = list(responses)
        self.calls: List[list] = []

    async def ainvoke(self, messages, config=None, **kwargs):
        self.calls.append(list(messages))
        return self._responses.pop(0)


async def _write_doc(content: str = "") -> str:
    return f"wrote {len(content)}"


def _adapter() -> AgentGraphAdapter:
    adapter = AgentGraphAdapter(
        tracker=MagicMock(),
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=None,
    )
    adapter._tools_context.update({"write_doc": _write_doc})
    return adapter


def _state(messages=None, step_count: int = 0):
    return SimpleNamespace(
        chat_messages=messages or [HumanMessage(content="Write a detailed report.")],
        step_count=step_count,
        cuga_lite_metadata={},
        cuga_lite_max_steps=10,
        mcp_few_shot_messages=[],
    )


async def _turn(adapter: AgentGraphAdapter, model: _SequenceModel, state: Any):
    return await adapter.execute_call_model_fc(
        state=state,
        config=None,
        configurable=_FC,
        active_model=_UNBOUND,
        bound=model,
        invoke_config={},
        system_content="SYS",
        modified_messages=list(state.chat_messages),
        budget_exhausted=False,
        playbook_fired=False,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "metadata,expected_reason,expected_truncated",
    [
        ({"finish_reason": "length"}, "length", True),
        ({"stop_reason": "max_tokens"}, "max_tokens", True),
        ({"finish_reason": "MAX_TOKENS"}, "MAX_TOKENS", True),
        ({"stopReason": "max_tokens"}, "max_tokens", True),
        ({"finish_reason": "stop"}, "stop", False),
        ({"stop_reason": "end_turn"}, "end_turn", False),
        ({}, None, False),
    ],
)
def test_finish_reason_extraction_across_providers(metadata, expected_reason, expected_truncated):
    msg = AIMessage(content="hello", response_metadata=metadata)
    assert extract_finish_reason(msg) == expected_reason
    assert is_length_finish_reason(expected_reason) is expected_truncated
    assert is_response_truncated(msg) is expected_truncated


@pytest.mark.unit
async def test_cutoff_text_reply_continues_and_joins_parts():
    """A cut-off text reply is continued up to 3 times and joined cleanly when it finishes."""
    model = _SequenceModel(
        [
            AIMessage(content="Part 1. ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="Part 2. ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="Part 3.", response_metadata={"finish_reason": "stop"}),
        ]
    )
    cmd = await _turn(_adapter(), model, _state())

    assert cmd.goto == END
    assert cmd.update["final_answer"] == "Part 1. Part 2. Part 3."
    assert "error" not in cmd.update
    assert len(model.calls) == 3


@pytest.mark.unit
async def test_cutoff_text_reply_fails_lead_agent_after_3_continuations():
    """If a lead agent's reply is still cut off after 3 continuations, fail the turn with a clear error."""
    model = _SequenceModel(
        [
            AIMessage(content="chunk 0 ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="chunk 1 ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="chunk 2 ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="chunk 3 ", response_metadata={"finish_reason": "length"}),
        ]
    )
    cmd = await _turn(_adapter(), model, _state())

    assert cmd.goto == END
    assert cmd.update["error"] == FC_TRUNCATED_TEXT_ERROR
    assert cmd.update["final_answer"] == FC_TRUNCATED_TEXT_ERROR
    assert len(model.calls) == 4  # initial + 3 continuations


@pytest.mark.unit
async def test_cutoff_text_reply_marks_subagent_instead_of_failing():
    """Inside a sub-agent, a still-cut-off reply is marked and returned instead of failing."""
    model = _SequenceModel(
        [
            AIMessage(content="Part A ", response_metadata={"stop_reason": "max_tokens"}),
            AIMessage(content="Part B ", response_metadata={"stop_reason": "max_tokens"}),
            AIMessage(content="Part C ", response_metadata={"stop_reason": "max_tokens"}),
            AIMessage(content="Part D", response_metadata={"stop_reason": "max_tokens"}),
        ]
    )
    token = _spawn_depth.set(1)
    try:
        cmd = await _turn(_adapter(), model, _state())
    finally:
        _spawn_depth.reset(token)

    assert cmd.goto == END
    assert "error" not in cmd.update
    assert cmd.update["final_answer"].startswith("Part A Part B Part C Part D")
    assert cmd.update["final_answer"].endswith(FC_SUBAGENT_TRUNCATED_MARKER)
    assert len(model.calls) == 4


@pytest.mark.unit
async def test_cutoff_tool_call_is_refused_without_execution():
    """A cut-off tool call (valid or invalid) is never executed and tells the model to split work."""
    resp = AIMessage(
        content="",
        tool_calls=[{"name": "write_doc", "args": {"content": "partial..."}, "id": "call_1"}],
        invalid_tool_calls=[
            {
                "name": "write_doc",
                "args": '{"content": "unterminated',
                "id": "call_2",
                "error": "JSONDecodeError",
                "type": "invalid_tool_call",
            }
        ],
        response_metadata={"finish_reason": "length"},
    )
    model = _SequenceModel([resp])
    cmd = await _turn(_adapter(), model, _state())

    assert cmd.goto == "call_model"
    assert cmd.update["script"] is None
    msgs = cmd.update["chat_messages"]
    tool_replies = [m for m in msgs if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tool_replies] == ["call_1", "call_2"]
    for reply in tool_replies:
        assert reply.status == "error"
        assert reply.content == FC_TRUNCATED_TOOL_CALL_REPLY
        assert "split" in reply.content.lower()
        assert "output token limit" in reply.content.lower()


def _make_nested_dict(depth: int, leaf: Any = "ok") -> dict:
    """Build a dict nested *depth* levels deep iteratively (no recursion)."""
    cur: Any = leaf
    for _ in range(depth):
        cur = {"x": cur}
    return cur


def _measure_depth(obj: Any) -> int:
    depth = 0
    cur = obj
    while isinstance(cur, dict) and "x" in cur:
        depth += 1
        cur = cur["x"]
    return depth


@pytest.mark.unit
def test_cap_tool_call_nesting_preserves_shallow_and_truncates_deep_without_recursion():
    """Arguments at <= 64 levels are unchanged; 2000-level nesting is capped at 64 without RecursionError."""
    shallow_msg = AIMessage(
        content="",
        tool_calls=[{"name": "write_doc", "args": _make_nested_dict(10), "id": "c_shallow"}],
    )
    assert cap_tool_call_nesting(shallow_msg) is shallow_msg

    # 2000 levels exceeds Python's default recursion limit (1000)
    deep_msg = AIMessage(
        content="caf\ud800",
        tool_calls=[{"name": "write_doc", "args": _make_nested_dict(2000), "id": "c_deep"}],
    )
    capped = cap_tool_call_nesting(deep_msg)
    assert capped is not deep_msg
    capped_args = capped.tool_calls[0]["args"]
    assert _measure_depth(capped_args) == MAX_TOOL_ARG_DEPTH

    # Walk to leaf and verify placeholder
    cur = capped_args
    for _ in range(MAX_TOOL_ARG_DEPTH):
        cur = cur["x"]
    assert cur == DEEP_NESTING_PLACEHOLDER

    # Reply repair runs cleanly on the capped message without RecursionError
    repaired = repair_message(capped)
    assert repaired.content == "caf\ufffd"


@pytest.mark.unit
async def test_fc_turn_handles_deeply_nested_tool_call_without_recursion_error():
    """An FC turn with 1500-level nested tool-call arguments does not crash reply repair."""
    resp = AIMessage(
        content="",
        tool_calls=[{"name": "write_doc", "args": {"content": _make_nested_dict(1500)}, "id": "c_nest"}],
        response_metadata={"finish_reason": "stop"},
    )
    model = _SequenceModel([resp])
    cmd = await _turn(_adapter(), model, _state())

    assert cmd.goto == "sandbox"
    persisted_ai = cmd.update["chat_messages"][-1]
    assert isinstance(persisted_ai, AIMessage)
    assert _measure_depth(persisted_ai.tool_calls[0]["args"]["content"]) <= MAX_TOOL_ARG_DEPTH
