"""Unit tests for Issue #1225: cut-off model replies and deep tool-call nesting in FC mode."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_openai.chat_models.base import _construct_responses_api_input, _convert_message_to_dict
from langgraph.graph import END

from cuga.backend.agent_spawn.runtime import _spawn_depth
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import (
    FC_SUBAGENT_TRUNCATED_MARKER,
    FC_TRUNCATED_TEXT_ERROR,
    FC_TRUNCATED_TOOL_CALL_REPLY,
    AgentGraphAdapter,
    _normalize_history_for_replay,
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
_RESPONSES_CUTOFF = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}


class _SequenceModel:
    """Fake bound model returning a sequence of responses in order."""

    def __init__(self, responses: List[Any]):
        self._responses = list(responses)
        self.calls: List[list] = []

    async def ainvoke(self, messages, config=None, **kwargs):
        self.calls.append(list(messages))
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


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


async def _turn(
    adapter: AgentGraphAdapter, model: _SequenceModel, state: Any, *, active_model: Any = _UNBOUND
):
    return await adapter.execute_call_model_fc(
        state=state,
        config=None,
        configurable=_FC,
        active_model=active_model,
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
        (_RESPONSES_CUTOFF, "max_output_tokens", True),
        (
            {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
            "content_filter",
            False,
        ),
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
    model = _SequenceModel([AIMessage(content="Part 1. ", response_metadata={"finish_reason": "length"})])
    unbound = _SequenceModel(
        [
            AIMessage(content="Part 2. ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="Part 3.", response_metadata={"finish_reason": "stop"}),
        ]
    )
    cmd = await _turn(_adapter(), model, _state(), active_model=unbound)

    assert cmd.goto == END
    assert cmd.update["final_answer"] == "Part 1. Part 2. Part 3."
    assert "error" not in cmd.update
    assert len(model.calls) == 1
    assert len(unbound.calls) == 2


@pytest.mark.unit
@pytest.mark.parametrize(
    ("initial", "continuation", "expected"),
    [
        ("Hello", [{"type": "text", "text": " world"}], "Hello world"),
        ([{"type": "text", "text": "Hello "}], "world", "Hello world"),
        ("Hello", [{"type": "text", "text": " "}, {"type": "text", "text": "world"}], "Hello world"),
        (
            [{"type": "text", "text": "First paragraph"}],
            [{"type": "text", "text": "\n\nSecond paragraph"}],
            "First paragraph\n\nSecond paragraph",
        ),
    ],
)
async def test_structured_text_continuation_preserves_chunk_boundaries(initial, continuation, expected):
    model = _SequenceModel([AIMessage(content=initial, response_metadata={"finish_reason": "length"})])
    unbound = _SequenceModel([AIMessage(content=continuation, response_metadata={"finish_reason": "stop"})])

    cmd = await _turn(_adapter(), model, _state(), active_model=unbound)

    assert cmd.goto == END
    assert cmd.update["final_answer"] == expected


@pytest.mark.unit
@pytest.mark.parametrize("space_chunk", [" ", [{"type": "text", "text": " "}]])
async def test_whitespace_only_cutoff_chunk_is_kept_until_text_continues(space_chunk):
    initial = AIMessage(content="Hello", response_metadata=_RESPONSES_CUTOFF)
    recovery = _SequenceModel(
        [
            AIMessage(content=space_chunk, response_metadata=_RESPONSES_CUTOFF),
            AIMessage(content="world", response_metadata={"status": "completed"}),
        ]
    )
    cmd = await _turn(_adapter(), _SequenceModel([initial]), _state(), active_model=recovery)

    assert cmd.update["final_answer"] == "Hello world"


@pytest.mark.unit
async def test_cutoff_text_reply_fails_lead_agent_after_3_continuations():
    """If a lead agent's reply is still cut off after 3 continuations, fail the turn with a clear error."""
    model = _SequenceModel([AIMessage(content="chunk 0 ", response_metadata={"finish_reason": "length"})])
    unbound = _SequenceModel(
        [AIMessage(content=f"chunk {i} ", response_metadata={"finish_reason": "length"}) for i in range(1, 4)]
    )
    cmd = await _turn(_adapter(), model, _state(), active_model=unbound)

    assert cmd.goto == END
    assert cmd.update["error"] == FC_TRUNCATED_TEXT_ERROR
    assert cmd.update["final_answer"] == FC_TRUNCATED_TEXT_ERROR
    assert len(model.calls) == 1
    assert len(unbound.calls) == 3


@pytest.mark.unit
async def test_cutoff_text_reply_marks_subagent_instead_of_failing():
    """Inside a sub-agent, a still-cut-off reply is marked and returned instead of failing."""
    model = _SequenceModel([AIMessage(content="Part A ", response_metadata={"stop_reason": "max_tokens"})])
    unbound = _SequenceModel(
        [
            AIMessage(content="Part B ", response_metadata={"stop_reason": "max_tokens"}),
            AIMessage(content="Part C ", response_metadata={"stop_reason": "max_tokens"}),
            AIMessage(content="Part D", response_metadata={"stop_reason": "max_tokens"}),
        ]
    )
    token = _spawn_depth.set(1)
    try:
        cmd = await _turn(_adapter(), model, _state(), active_model=unbound)
    finally:
        _spawn_depth.reset(token)

    assert cmd.goto == END
    assert "error" not in cmd.update
    assert cmd.update["final_answer"].startswith("Part A Part B Part C Part D")
    assert cmd.update["final_answer"].endswith(FC_SUBAGENT_TRUNCATED_MARKER)
    assert len(model.calls) == 1
    assert len(unbound.calls) == 3


@pytest.mark.unit
async def test_text_continuation_preserves_bound_provider_transcript_with_tool_history():
    history = [
        HumanMessage(content="Read the result"),
        AIMessage(content="", tool_calls=[{"id": "done", "name": "write_doc", "args": {}}]),
        ToolMessage(content="tool evidence", tool_call_id="done", name="write_doc"),
    ]
    bound = _SequenceModel(
        [
            AIMessage(content="First part. ", response_metadata={"finish_reason": "length"}),
            AIMessage(content="Second part.", response_metadata={"finish_reason": "stop"}),
        ]
    )
    cmd = await _turn(_adapter(), bound, _state(history))

    assert cmd.update["final_answer"] == "First part. Second part."
    assert any(isinstance(msg, ToolMessage) for msg in bound.calls[1])


@pytest.mark.unit
async def test_text_continuation_requires_text_without_tool_calls():
    initial = AIMessage(content="First part.", response_metadata={"finish_reason": "length"})
    tool_only = AIMessage(
        content="",
        tool_calls=[{"name": "write_doc", "args": {"content": "remaining"}, "id": "tool_1"}],
        response_metadata={"finish_reason": "tool_calls"},
    )
    blank = AIMessage(content="  ", response_metadata={"finish_reason": "stop"})
    unbound = _SequenceModel([tool_only, blank, blank])
    cmd = await _turn(_adapter(), _SequenceModel([initial]), _state(), active_model=unbound)

    assert cmd.goto == END
    assert cmd.update["error"] == FC_TRUNCATED_TEXT_ERROR
    assert len(unbound.calls) == 3
    assert all(not msg.tool_calls for msgs in unbound.calls for msg in msgs if isinstance(msg, AIMessage))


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

    replay = [_convert_message_to_dict(msg) for msg in _normalize_history_for_replay(msgs)]
    assistant = next(msg for msg in replay if msg["role"] == "assistant")
    assert [call["id"] for call in assistant["tool_calls"]] == ["call_1", "call_2"]
    assert assistant["tool_calls"][1]["function"]["arguments"] == "{}"
    assert [msg["tool_call_id"] for msg in replay if msg["role"] == "tool"] == ["call_1", "call_2"]
    assert resp.invalid_tool_calls[0]["args"] == '{"content": "unterminated'


@pytest.mark.unit
@pytest.mark.parametrize("malformed", [False, True])
async def test_responses_cutoff_refuses_calls_and_rebuilds_only_sanitized_native_blocks(malformed):
    args = '{"content":' if malformed else '{"content":"part"}'
    call = {"name": "write_doc", "args": args if malformed else {"content": "part"}, "id": "call_doc"}
    raw = {
        "type": "function_call",
        "id": "fc_original",
        "call_id": "call_doc",
        "name": "write_doc",
        "arguments": args,
        "status": "incomplete",
    }
    response = AIMessage(
        content=[raw],
        tool_calls=[] if malformed else [call],
        invalid_tool_calls=[call] if malformed else [],
        response_metadata=_RESPONSES_CUTOFF,
    )
    cmd = await _turn(_adapter(), _SequenceModel([response]), _state())
    assert cmd.goto == "call_model"
    assert cmd.update["script"] is None
    assert cmd.update["chat_messages"][-1].content == FC_TRUNCATED_TOOL_CALL_REPLY

    wire = _construct_responses_api_input(_normalize_history_for_replay(cmd.update["chat_messages"]))
    calls = [item for item in wire if item["type"] == "function_call"]
    assert len(calls) == 1
    assert calls[0]["arguments"] == ("{}" if malformed else '{"content": "part"}')
    assert "status" not in calls[0]
    assert [item["call_id"] for item in wire if item["type"] == "function_call_output"] == ["call_doc"]


@pytest.mark.unit
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("malformed_id", [None, "invalid_0"])
async def test_cutoff_replay_pairs_colliding_and_missing_ids(legacy, malformed_id):
    message = AIMessage(
        content="",
        tool_calls=[{"name": "write_doc", "args": {}, "id": "invalid_0"}],
        invalid_tool_calls=[{"name": "other_tool", "args": '{"bad":', "id": malformed_id}],
        response_metadata={"finish_reason": "length"},
    )
    if legacy:
        history = [
            _state().chat_messages[0],
            message,
            ToolMessage(content="first error", tool_call_id="invalid_0", name="write_doc"),
            ToolMessage(content="second error", tool_call_id="invalid_0", name="other_tool"),
        ]
    else:
        cmd = await _turn(_adapter(), _SequenceModel([message]), _state())
        history = cmd.update["chat_messages"]
        assert len({msg.tool_call_id for msg in history if isinstance(msg, ToolMessage)}) == 2

    replay = _normalize_history_for_replay(history)
    assistant = next(msg for msg in replay if isinstance(msg, AIMessage))
    replies = [msg for msg in replay if isinstance(msg, ToolMessage)]
    assert [(call["id"], call["name"]) for call in assistant.tool_calls] == [
        ("invalid_0", "write_doc"),
        ("invalid_0_1", "other_tool"),
    ]
    assert [(msg.tool_call_id, msg.name) for msg in replies] == [
        ("invalid_0", "write_doc"),
        ("invalid_0_1", "other_tool"),
    ]
    if legacy:
        assert [msg.content for msg in replies] == ["first error", "second error"]


@pytest.mark.unit
@pytest.mark.parametrize("has_invalid_arguments", [False, True])
async def test_cutoff_tool_call_replay_sanitizes_names_and_retains_ids(has_invalid_arguments):
    bad_calls = (
        [
            {"name": "invalid name", "args": '{"incomplete":', "id": "invalid_args"},
        ]
        if has_invalid_arguments
        else []
    )
    message = AIMessage(
        content="",
        tool_calls=[
            {"name": "", "args": {}, "id": "empty_name"},
            {"name": "invalid name", "args": {}, "id": "malformed_name"},
            {"name": "write_doc", "args": {}, "id": "valid_name"},
        ],
        invalid_tool_calls=bad_calls,
        response_metadata={"finish_reason": "length"},
    )
    cmd = await _turn(_adapter(), _SequenceModel([message]), _state())
    assert cmd.goto == "call_model"
    assert cmd.update["script"] is None

    messages = _normalize_history_for_replay(cmd.update["chat_messages"])
    replay = [_convert_message_to_dict(msg) for msg in messages]
    assistant = next(msg for msg in replay if msg["role"] == "assistant")
    outgoing = [(call["id"], call["function"]["name"]) for call in assistant["tool_calls"]]
    expected = [("empty_name", "unknown"), ("malformed_name", "unknown"), ("valid_name", "write_doc")]
    if has_invalid_arguments:
        expected.append(("invalid_args", "unknown"))
    assert outgoing == expected
    assert [(msg.tool_call_id, msg.name) for msg in messages if isinstance(msg, ToolMessage)] == expected
    assert [msg["tool_call_id"] for msg in replay if msg["role"] == "tool"] == [
        call_id for call_id, _ in expected
    ]
    assert [call["name"] for call in message.tool_calls] == ["", "invalid name", "write_doc"]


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
    shallow, shallow_indexes = cap_tool_call_nesting(shallow_msg)
    assert shallow is shallow_msg
    assert not shallow_indexes

    # 2000 levels exceeds Python's default recursion limit (1000)
    deep_msg = AIMessage(
        content="caf\ud800",
        tool_calls=[{"name": "write_doc", "args": _make_nested_dict(2000), "id": "c_deep"}],
    )
    capped, capped_indexes = cap_tool_call_nesting(deep_msg)
    assert capped is not deep_msg
    assert capped_indexes == {0}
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
async def test_fc_turn_rejects_deeply_nested_tool_call_without_recursion_error():
    """A capped call receives a ToolMessage and never produces an executable script."""
    resp = AIMessage(
        content="",
        tool_calls=[{"name": "write_doc", "args": {"content": _make_nested_dict(1500)}, "id": "c_nest"}],
        response_metadata={"finish_reason": "stop"},
    )
    model = _SequenceModel([resp])
    cmd = await _turn(_adapter(), model, _state())

    assert cmd.goto == "call_model"
    assert cmd.update["script"] is None
    persisted_ai, reply = cmd.update["chat_messages"][-2:]
    assert isinstance(persisted_ai, AIMessage)
    assert _measure_depth(persisted_ai.tool_calls[0]["args"]["content"]) <= MAX_TOOL_ARG_DEPTH
    assert reply.tool_call_id == "c_nest"
    assert reply.status == "error"
    assert "shallower arguments" in reply.content


@pytest.mark.unit
async def test_capped_call_cannot_enter_script_alongside_valid_call():
    resp = AIMessage(
        content="",
        tool_calls=[
            {"name": "write_doc", "args": {"content": _make_nested_dict(100)}, "id": "capped"},
            {"name": "write_doc", "args": {"content": "safe argument"}, "id": "safe"},
        ],
    )
    cmd = await _turn(_adapter(), _SequenceModel([resp]), _state())
    assert cmd.goto == "sandbox"
    assert "safe argument" in cmd.update["script"]
    assert DEEP_NESTING_PLACEHOLDER not in cmd.update["script"]
    capped, valid = cmd.update["cuga_lite_metadata"]["fc_pending"]
    assert capped["id"] == "capped" and capped["reply"]["status"] == "error"
    assert valid["id"] == "safe" and valid["var"]


class ContextWindowExceededError(Exception):
    """Named like the provider error that overflow recovery recognizes by type."""


@pytest.mark.unit
async def test_text_continuation_uses_context_overflow_recovery():
    """A continuation that overflows the context window is compacted and retried once."""
    initial = AIMessage(content="First part ", response_metadata={"finish_reason": "length"})
    rest = AIMessage(content="and the rest.", response_metadata={"finish_reason": "stop"})
    unbound = _SequenceModel([ContextWindowExceededError("too long"), rest])
    cmd = await _turn(_adapter(), _SequenceModel([initial]), _state(), active_model=unbound)

    assert cmd.goto == END
    assert cmd.update["final_answer"] == "First part and the rest."
    assert len(unbound.calls) == 2


@pytest.mark.unit
async def test_text_continuation_that_still_overflows_ends_as_cut_off():
    """When the recovery retry also overflows, the reply is handled as still cut off."""
    initial = AIMessage(content="First part.", response_metadata={"finish_reason": "length"})
    unbound = _SequenceModel([ContextWindowExceededError("too long"), ContextWindowExceededError("still")])
    cmd = await _turn(_adapter(), _SequenceModel([initial]), _state(), active_model=unbound)

    assert cmd.goto == END
    assert cmd.update["error"] == FC_TRUNCATED_TEXT_ERROR


@pytest.mark.unit
def test_structured_text_blocks_stay_separated_when_outer_whitespace_is_kept():
    from cuga.backend.cuga_graph.nodes.cuga_lite.nl_auto_continue_classifier import normalize_assistant_text

    blocks = [{"type": "text", "text": "Para 1."}, {"type": "text", "text": "Para 2. "}]
    assert normalize_assistant_text(blocks, strip_outer=False) == "Para 1.\nPara 2. "
