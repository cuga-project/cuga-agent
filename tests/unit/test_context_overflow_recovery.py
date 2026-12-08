"""Unit tests for typed context-window overflow detection and single-pass recovery."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import openai
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
    EXECUTION_OUTPUT_PREFIX,
    CoreGraphAdapter,
)
from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import create_call_model_node
from cuga.backend.cuga_graph.utils.context_overflow_recovery import (
    CONTEXT_WINDOW_EXCEEDED_MESSAGE,
    ContextWindowOverflowError,
    ainvoke_with_overflow_recovery,
    compact_messages_for_overflow,
    invoke_with_overflow_recovery,
    is_context_window_exceeded_error,
)


def _litellm_overflow_error(message: str = "opaque provider error") -> litellm.ContextWindowExceededError:
    return litellm.ContextWindowExceededError(
        message=message,
        model="anthropic/claude-sonnet-4-5",
        llm_provider="anthropic",
    )


def _openai_bad_request(code: str, message: str = "bad request") -> openai.BadRequestError:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(400, request=request)
    return openai.BadRequestError(
        message=message,
        response=response,
        body={"error": {"code": code, "message": message}},
    )


@pytest.mark.unit
def test_detects_litellm_context_window_exceeded_error_without_text_matching():
    # Message text deliberately does not mention context window at all.
    err = _litellm_overflow_error("err_400")
    assert is_context_window_exceeded_error(err) is True


@pytest.mark.unit
def test_detects_chained_context_window_exceeded_error():
    inner = _litellm_overflow_error("err_400")
    outer = RuntimeError("wrapper")
    outer.__cause__ = inner
    assert is_context_window_exceeded_error(outer) is True


@pytest.mark.unit
def test_detects_openai_structured_context_length_exceeded_code():
    err = _openai_bad_request("context_length_exceeded", message="err")
    assert is_context_window_exceeded_error(err) is True


@pytest.mark.unit
def test_does_not_match_arbitrary_error_text():
    text_only_runtime = RuntimeError("maximum context length exceeded: 200000 > 128000")
    text_only_bad_request = _openai_bad_request(
        "invalid_request_error",
        message="This model's maximum context length is 128000 tokens",
    )
    assert is_context_window_exceeded_error(text_only_runtime) is False
    assert is_context_window_exceeded_error(text_only_bad_request) is False


@pytest.mark.unit
def test_compact_messages_preserves_system_first_user_and_tool_call_pairing():
    huge_tool_output = "A" * 20000
    messages = [
        SystemMessage(content="System rules"),
        HumanMessage(content="Original user task"),
        AIMessage(content="Turn 1"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}Turn 1 result"),
        AIMessage(content="Turn 2"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}Turn 2 result"),
        AIMessage(content="Turn 3"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}Turn 3 result"),
        AIMessage(
            content="",
            tool_calls=[{"id": "call_1", "name": "fetch_data", "args": {}}],
        ),
        ToolMessage(content=huge_tool_output, tool_call_id="call_1", name="fetch_data"),
    ]

    compacted = compact_messages_for_overflow(messages, max_tool_result_chars=1000, keep_recent_messages=2)

    assert compacted[0].content == "System rules"
    assert compacted[1].content == "Original user task"
    assert "compacted to recover from a context-window overflow" in compacted[2].content
    # ToolMessage must stay paired with its preceding AIMessage(tool_calls=...)
    assert isinstance(compacted[-2], AIMessage)
    assert compacted[-2].tool_calls[0]["id"] == "call_1"
    assert isinstance(compacted[-1], ToolMessage)
    assert len(compacted[-1].content) <= 1000
    assert "omitted" in compacted[-1].content
    # Original list was not mutated
    assert len(messages[-1].content) == 20000


@pytest.mark.unit
def test_compact_messages_shortens_codeact_execution_output_dicts():
    huge_output = f"{EXECUTION_OUTPUT_PREFIX}" + ("X" * 15000)
    messages = [
        {"role": "system", "content": "System"},
        {"role": "user", "content": "Task"},
        {"role": "assistant", "content": "```python\nprint(1)\n```"},
        {"role": "user", "content": f"{EXECUTION_OUTPUT_PREFIX}1"},
        {"role": "assistant", "content": "```python\nprint(2)\n```"},
        {"role": "user", "content": f"{EXECUTION_OUTPUT_PREFIX}2"},
        {"role": "assistant", "content": "```python\nprint(3)\n```"},
        {"role": "user", "content": huge_output},
    ]

    compacted = compact_messages_for_overflow(messages, max_tool_result_chars=1200, keep_recent_messages=2)

    assert compacted[0] == {"role": "system", "content": "System"}
    assert compacted[1] == {"role": "user", "content": "Task"}
    assert len(compacted[-1]["content"]) <= 1200
    assert len(compacted) < len(messages)


@pytest.mark.unit
def test_sync_invoke_recovers_once_and_retries():
    model = MagicMock()
    model.invoke.side_effect = [_litellm_overflow_error(), AIMessage(content="Recovered answer")]
    messages = [
        SystemMessage(content="System"),
        HumanMessage(content="Task"),
        AIMessage(content="Step 1"),
        HumanMessage(content="Output 1"),
        AIMessage(content="Step 2"),
        HumanMessage(content="Output 2"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "search", "args": {}}]),
        ToolMessage(content="Z" * 12000, tool_call_id="c1", name="search"),
    ]

    response, effective, recovered = invoke_with_overflow_recovery(
        model, messages, max_tool_result_chars=1000, keep_recent_messages=2
    )

    assert recovered is True
    assert response.content == "Recovered answer"
    assert model.invoke.call_count == 2
    retry_payload = model.invoke.call_args_list[1].args[0]
    assert retry_payload == effective
    assert len(retry_payload) < len(messages)
    assert len(retry_payload[-1].content) <= 1000


@pytest.mark.unit
def test_oversized_active_task_can_shrink_on_retry_and_is_preserved_in_history():
    task = "Opening instruction " + "A" * 5000 + " Closing instruction"
    messages = [HumanMessage(content=task)]
    invoke = MagicMock(side_effect=[_litellm_overflow_error(), AIMessage(content="Answer")])

    _, effective, recovered = invoke_with_overflow_recovery(None, messages, invoke_fn=invoke)

    assert recovered
    shortened_task = effective[0].content
    assert shortened_task.startswith("Opening instruction")
    assert shortened_task.endswith("Closing instruction")
    assert len(shortened_task) < len(task)
    assert compact_messages_for_overflow(messages)[0].content == task


@pytest.mark.unit
def test_sync_invoke_stops_with_clear_error_when_retry_also_overflows():
    model = MagicMock()
    model.invoke.side_effect = [_litellm_overflow_error(), _litellm_overflow_error()]
    messages = [SystemMessage(content="System"), HumanMessage(content="A" * 10000)]

    with pytest.raises(ContextWindowOverflowError) as exc_info:
        invoke_with_overflow_recovery(model, messages, max_tool_result_chars=1000)

    assert "context window was exceeded" in str(exc_info.value).lower()
    assert model.invoke.call_count == 2


@pytest.mark.unit
def test_sync_invoke_propagates_non_overflow_error_without_retry():
    model = MagicMock()
    model.invoke.side_effect = ValueError("unrelated error")

    with pytest.raises(ValueError, match="unrelated error"):
        invoke_with_overflow_recovery(model, [HumanMessage(content="hi")])

    assert model.invoke.call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_async_invoke_recovers_once_and_retries():
    model = MagicMock()
    model.ainvoke = AsyncMock(side_effect=[_litellm_overflow_error(), AIMessage(content="Async ok")])
    messages = [
        SystemMessage(content="System"),
        HumanMessage(content="Task"),
        AIMessage(content="Step 1"),
        HumanMessage(content="Output 1"),
        AIMessage(content="Step 2"),
        HumanMessage(content="Output 2"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "search", "args": {}}]),
        ToolMessage(content="Y" * 12000, tool_call_id="c1", name="search"),
    ]

    response, effective, recovered = await ainvoke_with_overflow_recovery(
        model, messages, max_tool_result_chars=1000, keep_recent_messages=2
    )

    assert recovered is True
    assert response.content == "Async ok"
    assert model.ainvoke.call_count == 2
    assert len(effective) < len(messages)
    assert len(effective[-1].content) <= 1000


@pytest.mark.unit
@pytest.mark.asyncio
async def test_async_invoke_stops_with_clear_error_when_retry_also_overflows():
    model = MagicMock()
    model.ainvoke = AsyncMock(side_effect=[_litellm_overflow_error(), _litellm_overflow_error()])
    messages = [SystemMessage(content="System"), HumanMessage(content="B" * 10000)]

    with pytest.raises(ContextWindowOverflowError) as exc_info:
        await ainvoke_with_overflow_recovery(model, messages, max_tool_result_chars=1000)

    assert "context window was exceeded" in str(exc_info.value).lower()
    assert model.ainvoke.call_count == 2


class _MinimalAdapter(CoreGraphAdapter):
    messages_key = "chat_messages"
    metadata_key = "metadata"
    execute_node_name = "execute"
    sender_name = "TestAgent"

    def get_messages(self, state):
        return state.chat_messages

    def get_metadata(self, state):
        return state.metadata

    def set_metadata(self, state, meta):
        state.metadata = meta

    def get_variable_manager(self, state):
        return None

    def resolve_max_steps(self, state, configurable_max_steps=None):
        return configurable_max_steps or 10


def _fake_settings():
    return SimpleNamespace(
        policy=SimpleNamespace(enabled=False),
        advanced_features=SimpleNamespace(
            variables_summary_max_length=12000,
            cuga_lite_max_steps=10,
            cuga_lite_nl_auto_continue=False,
        ),
    )


def _fake_state(messages):
    return SimpleNamespace(
        prepared_prompt="System prompt",
        chat_messages=messages,
        metadata={},
        step_count=1,
        tool_budget_exhausted=False,
        mcp_few_shot_messages=[],
        max_steps=10,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_call_model_node_recovers_once_from_context_overflow():
    adapter = _MinimalAdapter()
    bound = MagicMock()
    bound.ainvoke = AsyncMock(side_effect=[_litellm_overflow_error(), AIMessage(content="Final answer")])

    messages = [
        HumanMessage(content="Original goal"),
        AIMessage(content="Step 1"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}ok 1"),
        AIMessage(content="Step 2"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}ok 2"),
        AIMessage(content="Step 3"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}" + ("M" * 20000)),
    ]
    node = create_call_model_node(adapter, bound, _fake_settings())

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes.apply_context_summarization",
        new=AsyncMock(return_value=messages),
    ):
        cmd = await node(_fake_state(messages), config={})

    assert bound.ainvoke.call_count == 2
    assert cmd.goto == END
    assert cmd.update["final_answer"] == "Final answer"
    # Persisted history was compacted too
    assert len(cmd.update["chat_messages"]) < len(messages) + 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_call_model_node_stops_run_when_overflow_persists_after_retry():
    adapter = _MinimalAdapter()
    bound = MagicMock()
    bound.ainvoke = AsyncMock(side_effect=[_litellm_overflow_error(), _litellm_overflow_error()])

    messages = [
        HumanMessage(content="Original goal"),
        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}" + ("N" * 20000)),
    ]
    node = create_call_model_node(adapter, bound, _fake_settings())

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes.apply_context_summarization",
        new=AsyncMock(return_value=messages),
    ):
        cmd = await node(_fake_state(messages), config={})

    assert bound.ainvoke.call_count == 2
    assert cmd.goto == END
    assert cmd.update["error"] == CONTEXT_WINDOW_EXCEEDED_MESSAGE
    assert cmd.update["final_answer"] == CONTEXT_WINDOW_EXCEEDED_MESSAGE
    assert cmd.update["execution_complete"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fc_call_model_recovers_once_and_stops_on_second_overflow():
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter

    adapter = AgentGraphAdapter(
        model=MagicMock(),
        tracker=MagicMock(),
        base_callbacks=[],
        tools_context=[],
        tools_context_ref={},
        task_todos_ref={},
        base_tool_provider=MagicMock(),
    )

    class _FakeBoundModel:
        def __init__(self, side_effect):
            self.ainvoke = AsyncMock(side_effect=side_effect)

    active_model = object()
    bound = _FakeBoundModel([_litellm_overflow_error(), AIMessage(content="FC recovered")])

    history = [
        HumanMessage(content="Original FC task"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "t1", "args": {}}]),
        ToolMessage(content="small 1", tool_call_id="c1", name="t1"),
        AIMessage(content="", tool_calls=[{"id": "c2", "name": "t2", "args": {}}]),
        ToolMessage(content="small 2", tool_call_id="c2", name="t2"),
        AIMessage(content="", tool_calls=[{"id": "c3", "name": "t3", "args": {}}]),
        ToolMessage(content="W" * 20000, tool_call_id="c3", name="t3"),
    ]
    state = _fake_state(history)
    cfg = {"cuga_lite_execution_mode": "function_calling"}

    cmd = await adapter.execute_call_model_fc(
        state=state,
        config={},
        configurable=cfg,
        active_model=active_model,
        bound=bound,
        invoke_config={},
        system_content="FC system",
        modified_messages=history,
        budget_exhausted=False,
        playbook_fired=False,
    )
    assert cmd is not None
    assert bound.ainvoke.call_count == 2
    assert cmd.goto == END
    assert cmd.update["final_answer"] == "FC recovered"

    # Second call: overflow persists on retry -> stop with clear error
    bound_fail = _FakeBoundModel([_litellm_overflow_error(), _litellm_overflow_error()])
    cmd_fail = await adapter.execute_call_model_fc(
        state=state,
        config={},
        configurable=cfg,
        active_model=active_model,
        bound=bound_fail,
        invoke_config={},
        system_content="FC system",
        modified_messages=history,
        budget_exhausted=False,
        playbook_fired=False,
    )
    assert cmd_fail is not None
    assert bound_fail.ainvoke.call_count == 2
    assert cmd_fail.goto == END
    assert cmd_fail.update["error"] == CONTEXT_WINDOW_EXCEEDED_MESSAGE
    assert cmd_fail.update["execution_complete"] is True


@pytest.mark.unit
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.asyncio
async def test_unrelated_retry_error_propagates(use_async):
    error = _openai_bad_request("invalid_request_error")
    errors = [_litellm_overflow_error(), error]
    messages = [HumanMessage(content="Task")]
    with pytest.raises(openai.BadRequestError) as raised:
        if use_async:
            await ainvoke_with_overflow_recovery(None, messages, ainvoke_fn=AsyncMock(side_effect=errors))
        else:
            invoke_with_overflow_recovery(None, messages, invoke_fn=MagicMock(side_effect=errors))
    assert raised.value is error


@pytest.mark.unit
@pytest.mark.parametrize("native", [False, True], ids=["codeact", "function-calling"])
@pytest.mark.asyncio
async def test_overflow_preserves_active_task_across_repeated_compaction(native):
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter

    state = _fake_state([])
    state.mcp_few_shot_messages = [
        {"role": "user", "content": "Example user"},
        {"role": "assistant", "content": "Example assistant"},
    ]
    history = [
        HumanMessage(content="Previous task"),
        AIMessage(content="Previous answer"),
        HumanMessage(content="Active task"),
    ]
    adapter = AgentGraphAdapter(
        model=MagicMock(),
        tracker=MagicMock(),
        base_callbacks=[],
        tools_context=[],
        tools_context_ref={},
        task_todos_ref={},
        base_tool_provider=MagicMock(),
    )

    for attempt in range(2):
        for step in range(3):
            call_id = f"call_{attempt}_{step}"
            if native:
                history.extend(
                    [
                        AIMessage(content="", tool_calls=[{"id": call_id, "name": "search", "args": {}}]),
                        ToolMessage(content="X" * 9000, tool_call_id=call_id),
                    ]
                )
            else:
                history.extend(
                    [
                        AIMessage(content="Run tool"),
                        HumanMessage(content=f"{EXECUTION_OUTPUT_PREFIX}" + "X" * 9000),
                    ]
                )
        history.append(HumanMessage(content="Synthetic correction"))
        state.chat_messages = history
        bound = SimpleNamespace(
            ainvoke=AsyncMock(side_effect=[_litellm_overflow_error(), AIMessage(content="Answer")])
        )
        if native:
            command = await adapter.execute_call_model_fc(
                state=state,
                config={},
                configurable={"cuga_lite_execution_mode": "function_calling"},
                active_model=object(),
                bound=bound,
                invoke_config={},
                system_content="System",
                modified_messages=history,
                budget_exhausted=False,
                playbook_fired=False,
            )
            first_payload, retry = [call.args[0] for call in bound.ainvoke.call_args_list]
            first_contents = [message.content for message in first_payload]
            contents = [message.content for message in retry]
            for index, message in enumerate(retry):
                if isinstance(message, ToolMessage):
                    assert retry[index - 1].tool_calls[0]["id"] == message.tool_call_id
        else:
            adapter.resolve_bind_tools = AsyncMock(return_value=None)
            adapter.classify_auto_continue = AsyncMock(return_value=False)
            node = create_call_model_node(adapter, bound, _fake_settings())
            with patch(
                "cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes.apply_context_summarization",
                new=AsyncMock(return_value=history),
            ):
                command = await node(state, config={"configurable": {"cuga_lite_execution_mode": "codeact"}})
            first_payload, retry = [call.args[0] for call in bound.ainvoke.call_args_list]
            first_contents = [message["content"] for message in first_payload]
            contents = [message["content"] for message in retry]
        assert "Example user" in first_contents
        assert "Example user" not in contents
        assert contents.count("Active task") == 1
        assert command.goto == END
        history = command.update["chat_messages"]
        assert [message.content for message in history].count("Active task") == 1
