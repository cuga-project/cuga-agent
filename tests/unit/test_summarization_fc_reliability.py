"""Unit tests for Issue #1216: context summarization reliability in FC runs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import create_call_model_node
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.response_utils import reflection_current_task
from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_node import CugaLiteNode
from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.verify_result import VERIFY_BLOCKED_PREFIX
from cuga.backend.cuga_graph.state.agent_state import AgentState
from cuga.backend.cuga_graph.utils.message_utils import (
    FC_MODE_VIOLATION_CORRECTION,
    active_user_task_marker,
    mark_user_task,
)
from cuga.backend.cuga_graph.utils.context_summarizer import (
    SUMMARY_REFERENCE_HEADER,
    ContextSummarizer,
    _resolve_trim_tokens,
)
from cuga.backend.cuga_graph.utils.token_counter import TokenCounter, extract_bound_tools
from cuga.config import settings

pytestmark = pytest.mark.unit


class _MetadataChatModel(FakeListChatModel):
    """FakeChatModel that attaches configurable response_metadata to each reply."""

    finish_reason: str = "stop"
    reply_text: str = "Condensed summary of earlier tool calls."

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        msg = AIMessage(
            content=self.reply_text,
            response_metadata={"finish_reason": self.finish_reason},
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _build_fc_history(num_tool_turns: int = 12) -> list:
    """Build a function-calling history with a single user task and many tool turns."""
    msgs: list = [HumanMessage(content="Original user task: reconcile Q3 invoices.")]
    for i in range(num_tool_turns):
        call_id = f"call_{i}"
        msgs.append(
            AIMessage(
                content="",
                tool_calls=[{"name": "fetch_invoice", "args": {"id": i}, "id": call_id}],
            )
        )
        msgs.append(
            ToolMessage(
                content=f"Invoice {i} data: " + ("x" * 200), tool_call_id=call_id, name="fetch_invoice"
            )
        )
    return msgs


def _make_config(**overrides) -> SimpleNamespace:
    base = {
        "enabled": True,
        "keep_last_n_messages": 6,
        "trim_tokens_to_summarize": None,
        "trigger_fraction": 0.70,
        "trigger_tokens": None,
        "trigger_messages": None,
        "custom_summary_prompt": None,
        "preserved_results_max_chars": 24000,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.unit
def test_default_trim_tokens_to_summarize_is_none():
    """Default settings.toml must leave trim_tokens_to_summarize unset (None)."""
    assert _resolve_trim_tokens(settings.context_summarization) is None


@pytest.mark.unit
async def test_fc_history_summarizes_without_placeholder_and_keeps_task():
    """FC history with one user message keeps the original task and reframes the summary."""
    model = _MetadataChatModel(responses=["unused"], reply_text="Checked invoices 0 through 8.")
    cfg = _make_config(keep_last_n_messages=4)
    mock_settings = SimpleNamespace(context_summarization=cfg)

    with patch("cuga.backend.cuga_graph.utils.context_summarizer.settings", mock_settings):
        summarizer = ContextSummarizer(model, "gpt-4o")
        assert summarizer.middleware is not None
        assert summarizer.middleware.trim_tokens_to_summarize is None

        history = _build_fc_history(num_tool_turns=10)
        result, metrics = await summarizer.summarize_messages(history)

    assert not metrics.get("summary_discarded")
    assert isinstance(result[0], HumanMessage)
    assert result[0].content == "Original user task: reconcile Q3 invoices."
    assert isinstance(result[1], HumanMessage)
    assert SUMMARY_REFERENCE_HEADER in result[1].content
    assert "Checked invoices 0 through 8." in result[1].content
    assert "Previous conversation was too long to summarize." not in result[1].content
    assert result[1].additional_kwargs.get("lc_source") == "summarization"


@pytest.mark.unit
async def test_load_skill_and_get_agent_result_preserved_verbatim():
    """load_skill and get_agent_result calls+results survive summarization verbatim; mixed calls filter cleanly."""
    model = _MetadataChatModel(responses=["unused"], reply_text="Summary of other work.")
    cfg = _make_config(keep_last_n_messages=4)
    mock_settings = SimpleNamespace(context_summarization=cfg)

    history = [
        HumanMessage(content="Solve the compliance audit."),
        # Mixed turn: load_skill + unrelated tool
        AIMessage(
            content="",
            tool_calls=[
                {"name": "load_skill", "args": {"skill_name": "audit_rules"}, "id": "call_skill"},
                {"name": "list_files", "args": {"path": "."}, "id": "call_other"},
            ],
        ),
        ToolMessage(content="SKILL BODY: verify signatures", tool_call_id="call_skill", name="load_skill"),
        ToolMessage(content="a.txt b.txt", tool_call_id="call_other", name="list_files"),
        # Sub-agent result turn
        AIMessage(
            content="",
            tool_calls=[{"name": "get_agent_result", "args": {"future_id": "future_42"}, "id": "call_sub"}],
        ),
        ToolMessage(content="Sub-agent found 3 anomalies", tool_call_id="call_sub", name="get_agent_result"),
    ]
    # Add enough trailing turns so the above fall into the summarized prefix
    for i in range(6):
        cid = f"call_tail_{i}"
        history.append(AIMessage(content="", tool_calls=[{"name": "noop", "args": {}, "id": cid}]))
        history.append(ToolMessage(content=f"ok {i}", tool_call_id=cid, name="noop"))

    with patch("cuga.backend.cuga_graph.utils.context_summarizer.settings", mock_settings):
        summarizer = ContextSummarizer(model, "gpt-4o")
        result, _ = await summarizer.summarize_messages(history)

    # First message is the original task
    assert result[0].content == "Solve the compliance audit."
    # Next is the reference summary
    assert SUMMARY_REFERENCE_HEADER in result[1].content

    # Both preserved tool pairs appear verbatim, and the mixed AI message only keeps load_skill
    tool_msgs = [m for m in result if isinstance(m, ToolMessage)]
    skill_msg = next((m for m in tool_msgs if m.tool_call_id == "call_skill"), None)
    sub_msg = next((m for m in tool_msgs if m.tool_call_id == "call_sub"), None)
    other_msg = next((m for m in tool_msgs if m.tool_call_id == "call_other"), None)
    assert skill_msg is not None and skill_msg.content == "SKILL BODY: verify signatures"
    assert sub_msg is not None and sub_msg.content == "Sub-agent found 3 anomalies"
    assert other_msg is None

    # Every AIMessage tool_call_id in the preserved section has a matching ToolMessage
    preserved_ai = [
        m for m in result if isinstance(m, AIMessage) and any(c["id"] == "call_skill" for c in m.tool_calls)
    ]
    assert len(preserved_ai) == 1
    assert [c["id"] for c in preserved_ai[0].tool_calls] == ["call_skill"]


@pytest.mark.unit
async def test_preserved_results_size_cap_evicts_oldest_with_refetch_note():
    """When kept results exceed the cap, oldest are replaced with a short re-fetch note."""
    model = _MetadataChatModel(responses=["unused"], reply_text="Earlier summary.")
    cfg = _make_config(keep_last_n_messages=2, preserved_results_max_chars=50)
    mock_settings = SimpleNamespace(context_summarization=cfg)

    history = [
        HumanMessage(content="Task root."),
        AIMessage(
            content="",
            tool_calls=[{"name": "load_skill", "args": {"skill_name": "old_skill"}, "id": "call_old"}],
        ),
        ToolMessage(content="A" * 40, tool_call_id="call_old", name="load_skill"),
        AIMessage(
            content="",
            tool_calls=[{"name": "get_agent_result", "args": {"future_id": "future_new"}, "id": "call_new"}],
        ),
        ToolMessage(content="B" * 40, tool_call_id="call_new", name="get_agent_result"),
        AIMessage(content="", tool_calls=[{"name": "noop", "args": {}, "id": "call_tail"}]),
        ToolMessage(content="tail", tool_call_id="call_tail", name="noop"),
    ]

    with patch("cuga.backend.cuga_graph.utils.context_summarizer.settings", mock_settings):
        summarizer = ContextSummarizer(model, "gpt-4o")
        result, _ = await summarizer.summarize_messages(history)

    by_id = {m.tool_call_id: m for m in result if isinstance(m, ToolMessage)}
    # Newest kept result fits within 50 chars -> kept verbatim
    assert by_id["call_new"].content == "B" * 40
    # Oldest kept result overflows 50 chars -> replaced with re-fetch note referencing skill name
    assert "old_skill" in by_id["call_old"].content
    assert "load_skill" in by_id["call_old"].content
    assert "A" * 40 not in by_id["call_old"].content


@pytest.mark.unit
@pytest.mark.parametrize(
    "reply_text,finish_reason",
    [
        ("", "stop"),
        ("   \n  ", "stop"),
        ("Partial summary that got cut", "length"),
        ("Partial summary on Anthropic", "max_tokens"),
    ],
)
async def test_empty_or_cutoff_summary_is_discarded(reply_text, finish_reason):
    """Empty or cut-off summaries are discarded while task and recent messages are preserved."""
    model = _MetadataChatModel(responses=["unused"], reply_text=reply_text, finish_reason=finish_reason)
    cfg = _make_config(keep_last_n_messages=4)
    mock_settings = SimpleNamespace(context_summarization=cfg)

    with patch("cuga.backend.cuga_graph.utils.context_summarizer.settings", mock_settings):
        summarizer = ContextSummarizer(model, "gpt-4o")
        history = _build_fc_history(num_tool_turns=8)
        result, metrics = await summarizer.summarize_messages(history)

    assert metrics.get("summary_discarded") is True
    assert result[0].content == "Original user task: reconcile Q3 invoices."
    assert not any(SUMMARY_REFERENCE_HEADER in str(m.content) for m in result)
    assert not any(m.additional_kwargs.get("lc_source") == "summarization" for m in result)


@pytest.mark.unit
@pytest.mark.parametrize("marker", ["unmarked", "legacy", "canonical"])
async def test_reused_thread_uses_one_request_for_summarization_binding_and_reflection(marker):
    cfg = _make_config(keep_last_n_messages=2)
    old_request, *turns = _build_fc_history(num_tool_turns=6)
    current_request = HumanMessage(
        content="  Analyze Q2 from May 7 through June 8.  ",
        additional_kwargs={"cuga_active_user_request": True} if marker == "legacy" else {},
    )
    if marker == "canonical":
        old_request = mark_user_task(old_request)
        current_request = mark_user_task(current_request)
    history = [old_request, AIMessage(content="Previous turn done."), current_request, *turns]
    if marker != "unmarked":
        history.insert(-2, HumanMessage(content="Correction generated by the graph."))
    else:
        history[-2:-2] = [
            HumanMessage(content=FC_MODE_VIOLATION_CORRECTION),
            HumanMessage(content=f"{VERIFY_BLOCKED_PREFIX}\nMissing approval."),
        ]
    model = _MetadataChatModel(responses=["unused"], reply_text="Condensed Q2 context.")
    with patch(
        "cuga.backend.cuga_graph.utils.context_summarizer.settings",
        SimpleNamespace(context_summarization=cfg),
    ):
        summarizer = ContextSummarizer(model, "gpt-4o")
        result, _ = await summarizer.summarize_messages(history)
        with patch.object(summarizer, "_invoke_middleware", side_effect=RuntimeError("unavailable")):
            fallback, _ = await summarizer.summarize_messages(history)

    assert result[0] == current_request
    assert old_request not in result
    assert SUMMARY_REFERENCE_HEADER in result[1].content
    assert fallback[0] == current_request
    assert reflection_current_task(SimpleNamespace(chat_messages=history, sub_task=None)) == (
        current_request.content.strip()
    )

    adapter = AgentGraphAdapter(
        tracker=Mock(), base_callbacks=[], task_todos_ref=[], tools_context_ref={}, base_tool_provider=None
    )
    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.resolve_model_with_bind_tools",
        new_callable=AsyncMock,
    ) as bind:
        await adapter.resolve_bind_tools(
            SimpleNamespace(chat_messages=history),
            model,
            {"cuga_lite_execution_mode": "function_calling", "cuga_lite_bind_tools_mode": "tools"},
        )
    assert bind.await_args.kwargs["query"] == current_request.content.strip()


@pytest.mark.unit
async def test_request_ingress_assigns_a_distinct_marker_that_survives_state_serialization():
    previous = mark_user_task(HumanMessage(content="Review last month's invoices."))
    state = AgentState(input="Summarize this month's tickets.", url="", chat_messages=[previous])
    command = await CugaLiteNode().node(state)
    restored = AgentState.model_validate(AgentState(**(state.model_dump() | command.update)).model_dump())
    prior, current = restored.chat_messages

    assert active_user_task_marker(prior) == active_user_task_marker(previous)
    marker = active_user_task_marker(current)
    assert marker and UUID(marker).version == 4
    assert marker != active_user_task_marker(prior)
    assert mark_user_task(current) is current
    assert current.content == "Summarize this month's tickets."


@pytest.mark.unit
def test_preserved_results_pair_within_their_assistant_batch():
    call_id = "call_recovered_1"

    def recovered_call(future_id):
        calls = [{"id": call_id, "name": "get_agent_result", "args": {"future_id": future_id}}]
        return AIMessage(content="", tool_calls=calls).model_copy(
            update={"additional_kwargs": {"tool_calls": [{"id": call_id}, {"id": "mixed_batch_other_id"}]}}
        )

    first = ToolMessage(content="older result", tool_call_id=call_id, name="get_agent_result")
    second = ToolMessage(content="newer result", tool_call_id=call_id, name="get_agent_result")
    history = [recovered_call("first"), first, recovered_call("missing"), recovered_call("second"), second]

    messages = ContextSummarizer._extract_preserved_tool_messages(history, max_chars=len(second.content))

    assert len(messages) == 4
    assert messages[0].tool_calls[0]["args"] == {"future_id": "first"}
    assert messages[1].content.endswith("\nolder result")
    assert messages[2].tool_calls[0]["args"] == {"future_id": "second"}
    assert messages[3] == second
    for request, reply in zip(messages[::2], messages[1::2], strict=True):
        assert request.tool_calls[0]["id"] == reply.tool_call_id
        assert "tool_calls" not in request.additional_kwargs


@pytest.mark.unit
@pytest.mark.parametrize(
    ("tool_name", "args"),
    [("get_agent_result", {"future_id": "future_1"}), ("spawn_agent", {"task": "find anomalies"})],
)
async def test_evicted_agent_result_excerpt_survives_repeated_summarization(tool_name, args):
    cfg = _make_config(keep_last_n_messages=2, preserved_results_max_chars=0)
    model = _MetadataChatModel(responses=["unused"], reply_text="Earlier result summarized.")
    task, *turns = _build_fc_history(num_tool_turns=4)
    history = [
        task,
        AIMessage(
            content="",
            tool_calls=[{"name": tool_name, "args": args, "id": "agent"}],
        ),
        ToolMessage(
            content="Sub-agent found 3 anomalies. " + "x" * 1000,
            tool_call_id="agent",
            name=tool_name,
        ),
        *turns,
    ]
    with patch(
        "cuga.backend.cuga_graph.utils.context_summarizer.settings",
        SimpleNamespace(context_summarization=cfg),
    ):
        summarizer = ContextSummarizer(model, "gpt-4o")
        first, _ = await summarizer.summarize_messages(history)
        second, _ = await summarizer.summarize_messages(first)

    excerpts = [
        next(msg.content for msg in result if isinstance(msg, ToolMessage) and msg.tool_call_id == "agent")
        for result in (first, second)
    ]
    assert excerpts[0] == excerpts[1]
    assert excerpts[0].startswith(f"[Earlier {tool_name} output was shortened")
    assert "already collected" in excerpts[0]
    assert "Sub-agent found 3 anomalies." in excerpts[0]
    assert len(excerpts[0].split("\n", 1)[1]) <= 256


@pytest.mark.unit
def test_evicted_get_agent_result_error_does_not_claim_the_result_was_collected():
    call = AIMessage(
        content="",
        tool_calls=[{"name": "get_agent_result", "args": {"future_id": "future_1"}, "id": "agent"}],
    )
    error = ToolMessage(
        content="Deferred: re-issue this call in your next turn.",
        tool_call_id="agent",
        name="get_agent_result",
        status="error",
    )
    messages = ContextSummarizer._extract_preserved_tool_messages([call, error], max_chars=0)

    assert messages[-1].status == "error"
    assert "this call did not collect a result" in messages[-1].content
    assert error.content in messages[-1].content


@pytest.mark.unit
def test_token_counter_counts_bound_dict_tool_schemas():
    """TokenCounter.count_tool_tokens counts OpenAI/Anthropic dict schemas from bind_tools."""
    tool_schemas = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{i}",
                "description": "Perform a complex enterprise operation with many parameters. " * 10,
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["query"],
                },
            },
        }
        for i in range(10)
    ]

    fake_bound = SimpleNamespace(bound=SimpleNamespace(model_name="gpt-4o"), kwargs={"tools": tool_schemas})
    extracted = extract_bound_tools(fake_bound)
    assert extracted is not None and len(extracted) == 10

    counter = TokenCounter(model=None, model_name="gpt-4o")
    tool_tokens = counter.count_tool_tokens(extracted)
    assert tool_tokens > 1000

    msgs = [HumanMessage(content="hi")]
    without_tools = counter.count_total_context_tokens(msgs, tools=None)
    with_tools = counter.count_total_context_tokens(msgs, tools=extracted)
    assert with_tools - without_tools == tool_tokens


@pytest.mark.unit
async def test_call_model_passes_bound_tools_to_summarization():
    """shared_nodes.call_model extracts bound tool schemas and passes them to apply_context_summarization."""
    tool_schemas = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
    bound_model = SimpleNamespace(kwargs={"tools": tool_schemas}, bound=Mock())

    adapter = Mock()
    adapter.messages_key = "chat_messages"
    adapter.sender_name = "TestAgent"
    adapter.prepare_system_content.return_value = "system"
    adapter.get_variable_manager.return_value = None
    adapter.get_metadata.return_value = {}
    adapter.get_messages.return_value = [HumanMessage(content="hello")]
    adapter.get_tracker.return_value = None
    adapter.get_variables_storage.return_value = None
    adapter.get_few_shot_messages.return_value = []
    adapter.get_pi.return_value = None
    adapter.resolve_bind_tools = AsyncMock(return_value=bound_model)
    adapter.execute_call_model_fc = AsyncMock(return_value="FC_SENTINEL_CMD")

    fake_settings = SimpleNamespace(
        policy=SimpleNamespace(enabled=False),
        advanced_features=SimpleNamespace(variables_summary_max_length=4000),
    )
    state = SimpleNamespace(prepared_prompt="sys", tool_budget_exhausted=False)

    captured_tools = {}

    async def fake_apply_summarization(messages, model, **kwargs):
        captured_tools["tools"] = kwargs.get("tools")
        captured_tools["model"] = model
        return messages

    base_model = Mock()
    call_model = create_call_model_node(adapter, base_model, fake_settings)

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes.apply_context_summarization",
        side_effect=fake_apply_summarization,
    ):
        result = await call_model(state, config={})

    assert result == "FC_SENTINEL_CMD"
    assert captured_tools["tools"] == tool_schemas
    assert captured_tools["model"] is base_model


@pytest.mark.unit
async def test_sync_spawn_agent_result_is_kept_verbatim_within_the_cap():
    cfg = _make_config(keep_last_n_messages=2, preserved_results_max_chars=24000)
    model = _MetadataChatModel(responses=["unused"], reply_text="Earlier work summarized.")
    task, *turns = _build_fc_history(num_tool_turns=4)
    answer = "Sub-agent report: 3 overdue invoices, total 4,210 USD."
    history = [
        task,
        AIMessage(content="", tool_calls=[{"name": "spawn_agent", "args": {"task": "check"}, "id": "spawn"}]),
        ToolMessage(content=answer, tool_call_id="spawn", name="spawn_agent"),
        *turns,
    ]
    with patch(
        "cuga.backend.cuga_graph.utils.context_summarizer.settings",
        SimpleNamespace(context_summarization=cfg),
    ):
        result, _ = await ContextSummarizer(model, "gpt-4o").summarize_messages(history)

    kept = [msg for msg in result if isinstance(msg, ToolMessage) and msg.tool_call_id == "spawn"]
    assert [msg.content for msg in kept] == [answer]
