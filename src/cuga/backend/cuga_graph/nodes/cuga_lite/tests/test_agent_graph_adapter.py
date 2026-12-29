"""Phase 4 — AgentGraphAdapter hook correctness tests.

Pins the hook overrides that AgentGraphAdapter contributes to the shared
call_model node:

1. Class-level attributes (messages_key, execute_node_name, etc.)
2. State-reading hooks: get_messages, get_few_shot_messages, get_pi,
   get_variables_storage, get_variable_manager
3. Lifecycle hooks: get_tracker, get_invoke_config, normalize_response,
   on_response_processed, build_metadata_update, classify_auto_continue
4. System content augmentation: prepare_system_content with/without todos

These tests do NOT test the full prepare_tools_and_apps / sandbox logic —
those are covered by the existing Lite integration tests.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import HumanMessage


def _get_adapter_class():
    from cuga.backend.cuga_graph.nodes.cuga_lite.agent_graph_adapter import AgentGraphAdapter

    return AgentGraphAdapter


def _make_tracker():
    tracker = MagicMock()
    tracker.collect_step = MagicMock()
    return tracker


def _make_adapter(*, task_todos_ref=None, tools_context_ref=None, base_tool_provider=None):
    AgentGraphAdapter = _get_adapter_class()
    return AgentGraphAdapter(
        tracker=_make_tracker(),
        base_callbacks=[],
        task_todos_ref=task_todos_ref or [],
        tools_context_ref=tools_context_ref or {},
        base_tool_provider=base_tool_provider,
    )


# ── 1. Class-level attributes ──────────────────────────────────────────────


def test_messages_key_is_chat_messages():
    AgentGraphAdapter = _get_adapter_class()
    assert AgentGraphAdapter.messages_key == "chat_messages"


def test_execute_node_name_is_sandbox():
    AgentGraphAdapter = _get_adapter_class()
    assert AgentGraphAdapter.execute_node_name == "sandbox"


def test_metadata_key_is_cuga_lite_metadata():
    AgentGraphAdapter = _get_adapter_class()
    assert AgentGraphAdapter.metadata_key == "cuga_lite_metadata"


def test_sender_name_is_cuga_lite():
    AgentGraphAdapter = _get_adapter_class()
    assert AgentGraphAdapter.sender_name == "CugaLite"


# ── 2. State-reading hooks ─────────────────────────────────────────────────


def test_get_messages_returns_chat_messages():
    adapter = _make_adapter()
    msg = HumanMessage(content="hi")
    state = SimpleNamespace(chat_messages=[msg])
    assert adapter.get_messages(state) == [msg]


def test_get_messages_returns_empty_list_when_none():
    adapter = _make_adapter()
    state = SimpleNamespace(chat_messages=None)
    assert adapter.get_messages(state) == []


def test_get_few_shot_messages_returns_mcp_few_shot():
    adapter = _make_adapter()
    examples = [{"role": "user", "content": "example"}]
    state = SimpleNamespace(mcp_few_shot_messages=examples)
    assert adapter.get_few_shot_messages(state) == examples


def test_get_few_shot_messages_returns_empty_when_none():
    adapter = _make_adapter()
    state = SimpleNamespace(mcp_few_shot_messages=None)
    assert adapter.get_few_shot_messages(state) == []


def test_get_pi_returns_state_pi():
    adapter = _make_adapter()
    state = SimpleNamespace(pi="You are helpful.")
    assert adapter.get_pi(state) == "You are helpful."


def test_get_pi_returns_none_when_missing():
    adapter = _make_adapter()
    state = SimpleNamespace(pi=None)
    assert adapter.get_pi(state) is None


def test_get_variables_storage_returns_state_variables_storage():
    adapter = _make_adapter()
    storage = {"x": {"value": 42}}
    state = SimpleNamespace(variables_storage=storage)
    assert adapter.get_variables_storage(state) is storage


# ── 3. Tracker hook ───────────────────────────────────────────────────────


def test_get_tracker_returns_injected_tracker():
    AgentGraphAdapter = _get_adapter_class()
    tracker = _make_tracker()
    adapter = AgentGraphAdapter(
        tracker=tracker,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=None,
    )
    assert adapter.get_tracker() is tracker


# ── 4. invoke_config hook ─────────────────────────────────────────────────


def test_get_invoke_config_returns_callbacks_from_configurable():
    adapter = _make_adapter()
    cb = object()
    config = {"callbacks": [cb]}
    result = adapter.get_invoke_config(config)
    assert result == {"callbacks": [cb]}


def test_get_invoke_config_falls_back_to_base_callbacks():
    AgentGraphAdapter = _get_adapter_class()
    base_cb = object()
    adapter = AgentGraphAdapter(
        tracker=_make_tracker(),
        base_callbacks=[base_cb],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=None,
    )
    result = adapter.get_invoke_config({})
    assert result == {"callbacks": [base_cb]}


# ── 5. normalize_response hook ────────────────────────────────────────────


def test_normalize_response_strips_empty_content():
    adapter = _make_adapter()
    response = SimpleNamespace(content="  hello  ", additional_kwargs={})
    content, reasoning = adapter.normalize_response(response)
    # normalize_assistant_text strips whitespace
    assert content.strip() == "hello"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("additional_kwargs", "expected"),
    [
        ({"reasoning_content": "legacy reasoning"}, "legacy reasoning"),
        ({"reasoning": "WatsonX reasoning"}, "WatsonX reasoning"),
        ({"reasoning_content": "legacy reasoning", "reasoning": "other reasoning"}, "legacy reasoning"),
        ({"reasoning_content": "", "reasoning": "WatsonX reasoning"}, "WatsonX reasoning"),
        ({"reasoning_content": None, "reasoning": "WatsonX reasoning"}, "WatsonX reasoning"),
    ],
)
def test_normalize_response_extracts_reasoning(additional_kwargs, expected):
    adapter = _make_adapter()
    response = SimpleNamespace(content="hi", additional_kwargs=additional_kwargs)
    content, reasoning = adapter.normalize_response(response)
    assert content == "hi"
    assert reasoning == expected


@pytest.mark.unit
@pytest.mark.parametrize("reasoning_key", ["reasoning_content", "reasoning"])
def test_watsonx_response_reasoning_reaches_tracker(reasoning_key):
    from langchain_ibm import ChatWatsonx

    # Exercise the installed provider's response conversion without credentials or HTTP.
    model = ChatWatsonx.model_construct(model_id="openai/gpt-oss-120b")
    result = model._create_chat_result(
        {
            "id": "watsonx-reasoning-regression",
            "choices": [
                {
                    "message": {"role": "assistant", "content": "391", reasoning_key: "17 times 23 is 391."},
                    "finish_reason": "stop",
                }
            ],
        }
    )
    adapter = _make_adapter()
    content, reasoning = adapter.normalize_response(result.generations[0].message)
    assert content == "391"
    assert reasoning == "17 times 23 is 391."

    adapter.on_response_processed(SimpleNamespace(), code=None, content=content, reasoning=reasoning)
    steps = [call.kwargs["step"] for call in adapter.get_tracker().collect_step.call_args_list]
    assert [step.name for step in steps] == ["Raw_Assistant_Response", "Assistant_reasoning", "Assistant_nl"]
    assert steps[1].data == "17 times 23 is 391."


# ── 6. on_response_processed hook ────────────────────────────────────────


@pytest.mark.unit
def test_on_response_processed_code_branch_records_fenced_code_not_content():
    AgentGraphAdapter = _get_adapter_class()
    tracker = _make_tracker()
    adapter = AgentGraphAdapter(
        tracker=tracker,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=None,
    )
    state = SimpleNamespace()
    content = "Here is the solution:\n```python\nprint(1)\n```"
    code = "print(1)"
    adapter.on_response_processed(state, code=code, content=content, reasoning=None)

    calls = tracker.collect_step.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["step"].name == "Raw_Assistant_Response"
    assert calls[0].kwargs["step"].data == content
    assert calls[1].kwargs["step"].name == "Assistant_code"
    assert calls[1].kwargs["step"].data == "```python\nprint(1)\n```"


@pytest.mark.unit
def test_on_response_processed_records_reasoning_before_assistant_step():
    AgentGraphAdapter = _get_adapter_class()
    tracker = _make_tracker()
    adapter = AgentGraphAdapter(
        tracker=tracker,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=None,
    )
    state = SimpleNamespace()
    content = "The answer is 42."
    reasoning = "I computed six times seven."

    adapter.on_response_processed(
        state,
        code=None,
        content=content,
        reasoning=reasoning,
    )

    calls = tracker.collect_step.call_args_list
    assert [call.kwargs["step"].name for call in calls] == [
        "Raw_Assistant_Response",
        "Assistant_reasoning",
        "Assistant_nl",
    ]
    assert calls[1].kwargs["step"].data == reasoning


@pytest.mark.unit
def test_on_response_processed_nl_branch_records_content():
    AgentGraphAdapter = _get_adapter_class()
    tracker = _make_tracker()
    adapter = AgentGraphAdapter(
        tracker=tracker,
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=None,
    )
    state = SimpleNamespace()
    content = "The answer is 42."
    adapter.on_response_processed(state, code=None, content=content, reasoning="")

    calls = tracker.collect_step.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["step"].name == "Raw_Assistant_Response"
    assert calls[0].kwargs["step"].data == content
    assert calls[1].kwargs["step"].name == "Assistant_nl"
    assert calls[1].kwargs["step"].data == content


# ── 7. build_metadata_update hook ────────────────────────────────────────


@pytest.mark.unit
def test_build_metadata_update_cleans_empty_response_meta():
    adapter = _make_adapter()
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import (
        EMPTY_RESPONSE_CORRECTION_KEY,
    )

    state = SimpleNamespace(cuga_lite_metadata={EMPTY_RESPONSE_CORRECTION_KEY: True, "other_key": 1})
    result = adapter.build_metadata_update(state, playbook_fired=False)
    assert EMPTY_RESPONSE_CORRECTION_KEY not in result
    assert result["other_key"] == 1


def test_build_metadata_update_adds_playbook_flag_when_fired():
    adapter = _make_adapter()
    state = SimpleNamespace(cuga_lite_metadata={"some_key": True})
    result = adapter.build_metadata_update(state, playbook_fired=True)
    assert result["playbook_guidance_added"] is True


# ── 8. classify_auto_continue hook ───────────────────────────────────────


def _decision(auto_continue: bool, blocked_override: bool = False):
    from cuga.backend.cuga_graph.nodes.cuga_lite.nl_auto_continue_classifier import (
        AutoContinueDecision,
    )

    return AutoContinueDecision(auto_continue=auto_continue, blocked_override=blocked_override)


@pytest.mark.asyncio
async def test_classify_auto_continue_delegates_to_nl_classifier():
    adapter = _make_adapter()
    state = SimpleNamespace(chat_messages=[], cuga_lite_metadata={})
    mock_model = MagicMock()

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.classify_nl_auto_continue_decision",
        new_callable=AsyncMock,
        return_value=_decision(True),
    ) as mock_classify:
        result = await adapter.classify_auto_continue(state, mock_model, "Let me continue.", "thought")
        assert mock_classify.call_count == 1
        args, kwargs = mock_classify.call_args
        assert args == (mock_model, "Let me continue.", "thought")
        assert "evidence" in kwargs
        assert result is True


@pytest.mark.asyncio
async def test_classify_auto_continue_blocked_override_returns_correction_and_marks_retry():
    """The unverified-blocker retry (issue #610): a blocked_override decision
    yields the corrective directive string and spends the one-shot marker."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.nl_auto_continue_classifier import (
        BLOCKED_CLAIM_CORRECTION,
    )

    adapter = _make_adapter()
    adapter._tools_context = {"find_tools": object()}
    state = SimpleNamespace(chat_messages=[], cuga_lite_metadata={})

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.classify_nl_auto_continue_decision",
        new_callable=AsyncMock,
        return_value=_decision(True, blocked_override=True),
    ):
        result = await adapter.classify_auto_continue(
            state, None, "I'm unable to access the Amazon tools in this session.", None
        )
    assert result == BLOCKED_CLAIM_CORRECTION
    assert state.cuga_lite_metadata["_blocked_claim_retry"] is True


@pytest.mark.asyncio
async def test_classify_auto_continue_evidence_reflects_state():
    """Evidence must report executed code (Execution output: message) and a
    spent retry marker so the classifier can refuse a second override."""
    adapter = _make_adapter()
    adapter._tools_context = {"find_tools": object()}
    state = SimpleNamespace(
        chat_messages=[HumanMessage(content="Execution output:\nsome result")],
        cuga_lite_metadata={"_blocked_claim_retry": True},
    )

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.classify_nl_auto_continue_decision",
        new_callable=AsyncMock,
        return_value=_decision(False),
    ) as mock_classify:
        result = await adapter.classify_auto_continue(state, None, "text", None)
    assert result is False
    evidence = mock_classify.call_args.kwargs["evidence"]
    assert evidence.tools_available is True
    assert evidence.code_executed is True
    assert evidence.retry_used is True


@pytest.mark.asyncio
async def test_classify_auto_continue_returns_false_when_not_continuing():
    adapter = _make_adapter()
    state = SimpleNamespace(chat_messages=[], cuga_lite_metadata={})

    with patch(
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.classify_nl_auto_continue_decision",
        new_callable=AsyncMock,
        return_value=_decision(False),
    ):
        result = await adapter.classify_auto_continue(state, None, "All done.", None)
        assert result is False


# ── 9. prepare_system_content hook ───────────────────────────────────────


def test_prepare_system_content_no_todos_returns_base_prompt():
    adapter = _make_adapter(task_todos_ref=[])
    state = SimpleNamespace(task_todos=None)
    result = adapter.prepare_system_content(state, {}, "You are an agent.")
    assert result == "You are an agent."


def test_prepare_system_content_appends_todos_ref_when_present():
    todos = [{"title": "Step 1", "status": "pending"}]
    adapter = _make_adapter(task_todos_ref=todos)
    state = SimpleNamespace(task_todos=None)
    result = adapter.prepare_system_content(state, {}, "You are an agent.")
    assert result != "You are an agent."
    assert len(result) > len("You are an agent.")


def test_prepare_system_content_appends_observed_tool_shapes_when_present():
    adapter = _make_adapter(task_todos_ref=[])
    adapter._observed_tool_shapes = {"file_readfile": "list of 3 items"}
    state = SimpleNamespace(task_todos=None)
    result = adapter.prepare_system_content(state, {}, "You are an agent.")
    assert result.startswith("You are an agent.")
    assert "file_readfile" in result
    assert "list of 3 items" in result


def test_prepare_system_content_omits_observed_shapes_block_when_empty():
    adapter = _make_adapter(task_todos_ref=[])
    state = SimpleNamespace(task_todos=None)
    result = adapter.prepare_system_content(state, {}, "You are an agent.")
    assert result == "You are an agent."


def test_prepare_system_content_combines_todos_and_observed_shapes():
    todos = [{"title": "Step 1", "status": "pending"}]
    adapter = _make_adapter(task_todos_ref=todos)
    adapter._observed_tool_shapes = {"file_readfile": "list of 3 items"}
    state = SimpleNamespace(task_todos=None)
    result = adapter.prepare_system_content(state, {}, "You are an agent.")
    assert "file_readfile" in result
    assert "list of 3 items" in result
    assert result.startswith("You are an agent.")


def _hooked(*said):
    """A run's configuration with hooks that say these things before every model call."""
    from cuga.backend.hooks import AgentHooks, HookRegistry

    class _Says(AgentHooks):
        def __init__(self, text):
            self._text = text

        def before_llm_call(self, thread_id):
            return self._text

    return {"cuga_hooks": HookRegistry([_Says(text) for text in said]), "thread_id": "t1"}


@pytest.mark.unit
def test_prepare_call_content_keeps_what_a_hook_wants_after_the_history_apart():
    from cuga.backend.hooks import HookResult

    adapter = _make_adapter(task_todos_ref=[])
    state = SimpleNamespace(task_todos=None)
    configurable = _hooked("A reminder.", HookResult(ephemeral_user_message="The state now."))

    assert adapter.prepare_call_content(state, configurable, "You are an agent.") == (
        "You are an agent.\n\nA reminder.",
        "The state now.",
    )
    assert adapter.prepare_call_content(state, {}, "You are an agent.") == ("You are an agent.", None)
    assert adapter.prepare_call_content(state, _hooked("A reminder."), "You are an agent.") == (
        "You are an agent.\n\nA reminder.",
        None,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_aprepare_call_content_waits_for_the_hooks():
    from cuga.backend.hooks import AgentHooks, HookRegistry, HookResult

    class _SaysLater(AgentHooks):
        def __init__(self, text):
            self._text = text

        async def before_llm_call(self, thread_id):
            await asyncio.sleep(0)
            return self._text

    async def content(*said):
        configurable = {"cuga_hooks": HookRegistry([_SaysLater(text) for text in said]), "thread_id": "t1"}
        state = SimpleNamespace(task_todos=None)
        return await adapter.aprepare_call_content(state, configurable if said else {}, "You are an agent.")

    adapter = _make_adapter(task_todos_ref=[])
    after_the_history = HookResult(ephemeral_user_message="The state now.")

    assert await content() == ("You are an agent.", None)
    assert await content("A reminder.") == ("You are an agent.\n\nA reminder.", None)
    assert await content(after_the_history) == ("You are an agent.", "The state now.")
    assert await content("A reminder.", after_the_history) == (
        "You are an agent.\n\nA reminder.",
        "The state now.",
    )


@pytest.mark.unit
def test_prepare_system_content_puts_it_last_for_a_caller_with_no_place_after_the_history():
    from cuga.backend.hooks import HookResult

    adapter = _make_adapter(task_todos_ref=[])
    state = SimpleNamespace(task_todos=None)
    configurable = _hooked(HookResult(ephemeral_user_message="The state now."), "A reminder.")

    result = adapter.prepare_system_content(state, configurable, "You are an agent.")

    assert result == "You are an agent.\n\nA reminder.\n\nThe state now."


def test_new_adapter_has_empty_weak_schema_state_by_default():
    adapter = _make_adapter()
    assert adapter._weak_schema_tool_names == frozenset()
    assert adapter._observed_tool_shapes == {}


def test_resolve_max_steps_uses_override_when_given():
    adapter = _make_adapter()
    state = SimpleNamespace(cuga_lite_max_steps=None)
    assert adapter.resolve_max_steps(state, 10) == 10


def test_resolve_max_steps_uses_state_when_set():
    adapter = _make_adapter()
    state = SimpleNamespace(cuga_lite_max_steps=25)
    assert adapter.resolve_max_steps(state, None) == 25


# ── 10. get_tools_needing_probing hook ──────────────────────────────────────


def test_get_tools_needing_probing_returns_unobserved_weak_schema_tools():
    adapter = _make_adapter()
    adapter._weak_schema_tool_names = frozenset({"file_readfile", "get_browser_state"})
    adapter._observed_tool_shapes = {"file_readfile": "list of 3 items"}
    assert adapter.get_tools_needing_probing() == frozenset({"get_browser_state"})


def test_get_tools_needing_probing_empty_when_all_observed():
    adapter = _make_adapter()
    adapter._weak_schema_tool_names = frozenset({"file_readfile"})
    adapter._observed_tool_shapes = {"file_readfile": "list of 3 items"}
    assert adapter.get_tools_needing_probing() == frozenset()


def test_get_tools_needing_probing_empty_by_default():
    adapter = _make_adapter()
    assert adapter.get_tools_needing_probing() == frozenset()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_classify_auto_continue_sends_an_unsearched_citing_answer_back_to_search():
    """#1124: an answer citing [sN] with no knowledge search this turn would lose every citation."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import SEARCH_BEFORE_CITING_CORRECTION
    from cuga.backend.knowledge import sources

    sources._reset_all_ledgers_for_tests()
    adapter = _make_adapter()
    state = SimpleNamespace(chat_messages=[], cuga_lite_metadata={}, thread_id="t-1124")
    answer = "Unused leave can be carried over, up to five days [s1]."
    no_continue = patch(
        "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.classify_nl_auto_continue_decision",
        new_callable=AsyncMock,
        return_value=_decision(False),
    )

    adapter._tools_context = {"find_tools": object()}
    with no_continue:
        assert await adapter.classify_auto_continue(state, None, answer, None) is False, "no knowledge tool"

    adapter._tools_context = {"knowledge_search_knowledge": object()}
    with no_continue:
        assert (
            await adapter.classify_auto_continue(state, None, answer, None) == SEARCH_BEFORE_CITING_CORRECTION
        )
        assert await adapter.classify_auto_continue(state, None, answer, None) is False, "once per turn"
    sources._reset_all_ledgers_for_tests()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, retried",
    [("knowledge_search_knowledge", True), ("crm_knowledge_search_tickets", False)],
)
async def test_the_search_before_citing_retry_needs_the_knowledge_search_tool(tool_name, retried):
    """Matched by the tool's exact name: a user tool whose name contains "knowledge_search" is
    not the knowledge search tool."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import SEARCH_BEFORE_CITING_CORRECTION
    from cuga.backend.knowledge import sources

    sources._reset_all_ledgers_for_tests()
    adapter = _make_adapter()
    adapter._tools_context = {tool_name: object()}
    state = SimpleNamespace(chat_messages=[], cuga_lite_metadata={}, thread_id=f"t-{tool_name}")
    try:
        with patch(
            "cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter.classify_nl_auto_continue_decision",
            new_callable=AsyncMock,
            return_value=_decision(False),
        ):
            result = await adapter.classify_auto_continue(state, None, "Five days [s1].", None)
    finally:
        sources._reset_all_ledgers_for_tests()
    assert (result == SEARCH_BEFORE_CITING_CORRECTION) is retried
