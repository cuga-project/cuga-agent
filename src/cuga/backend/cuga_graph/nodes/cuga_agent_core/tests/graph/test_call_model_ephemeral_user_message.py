"""Text that an adapter wants sent after the history: the second part of ``prepare_call_content``.

``call_model`` sends it as the last message of the call it was asked for, and never keeps it. An adapter
that only augments the system prompt, or that does not know the text in its function-calling seam, is
called as before.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.graph import END
from langgraph.types import Command

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import CoreGraphAdapter
from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import (
    TOOL_BUDGET_EXHAUSTED_INSTRUCTION,
    create_call_model_node,
)

pytestmark = pytest.mark.unit

_SUMMARIZE = "cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes.apply_context_summarization"
NOW = "The state now: three orders are open."


class _Plain(CoreGraphAdapter):
    """An adapter that knows nothing of text after the history."""

    messages_key = "chat_messages"
    execute_node_name = "sandbox"
    metadata_key = "cuga_lite_metadata"

    def get_messages(self, state: Any) -> List[BaseMessage]:
        return list(state.chat_messages or [])

    def resolve_max_steps(self, state: Any, override: Optional[int]) -> int:
        return override if override is not None else 50

    def prepare_system_content(self, state: Any, configurable: dict, base_prompt: str) -> str:
        return base_prompt + " Be brief."


class _SaysMore(_Plain):
    def prepare_call_content(self, state: Any, configurable: dict, base_prompt: str):
        return self.prepare_system_content(state, configurable, base_prompt), NOW


class _OldSeam(_Plain):
    """Its function-calling seam has the arguments it had before there was such text."""

    def __init__(self) -> None:
        self.seam_calls = 0

    async def execute_call_model_fc(
        self,
        *,
        state,
        config,
        configurable,
        active_model,
        bound,
        invoke_config,
        system_content,
        modified_messages,
        budget_exhausted,
        playbook_fired,
        variables_addendum="",
    ):
        self.seam_calls += 1
        return None


class _TakesOver(_SaysMore):
    """Its function-calling seam builds the messages of the call itself, as CugaLite's does."""

    def __init__(self) -> None:
        self.given: List[Optional[str]] = []

    async def execute_call_model_fc(self, *, ephemeral_user_message=None, **rest):
        self.given.append(ephemeral_user_message)
        return Command(goto=END, update={})


def _state(*, exhausted: bool = False):
    variables = MagicMock()
    variables.get_variable_names.return_value = []
    return SimpleNamespace(
        chat_messages=[HumanMessage(content="How many orders are open?")],
        step_count=0,
        prepared_prompt="You are a helpful agent.",
        cuga_lite_metadata={},
        variables_storage=None,
        variable_counter_state=None,
        variable_creation_order=None,
        variables_manager=variables,
        tool_budget_exhausted=exhausted,
    )


def _model():
    model = MagicMock()
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(content="Three.", additional_kwargs={}))
    return model


def _settings():
    return SimpleNamespace(
        advanced_features=SimpleNamespace(cuga_lite_max_steps=50), policy=SimpleNamespace(enabled=False)
    )


async def _ask(adapter: CoreGraphAdapter, mock_summarize: AsyncMock, **state: Any):
    mock_summarize.side_effect = lambda messages, *a, **kw: messages
    model = _model()
    result = await create_call_model_node(adapter, model, _settings())(_state(**state), config=None)
    return model.ainvoke.await_args[0][0], result, mock_summarize.await_args.kwargs["system_prompt"]


@pytest.mark.asyncio
@patch(_SUMMARIZE, new_callable=AsyncMock)
async def test_the_text_is_the_last_message_of_the_call_and_is_not_kept(mock_summarize):
    sent, result, counted = await _ask(_SaysMore(), mock_summarize)

    assert sent == [
        {"role": "system", "content": "You are a helpful agent. Be brief."},
        {"role": "user", "content": "How many orders are open?"},
        {"role": "user", "content": NOW},
    ]
    assert result.goto == END and result.update["final_answer"] == "Three."
    kept = [str(message.content) for message in result.update["chat_messages"]]
    assert kept == ["How many orders are open?", "Three."], (
        "what was sent after the history is not part of it"
    )
    assert NOW in counted, "it is sent with the call, so it counts toward the size of the call"


@pytest.mark.asyncio
@patch(_SUMMARIZE, new_callable=AsyncMock)
async def test_an_adapter_that_only_augments_the_system_prompt_sends_nothing_more(mock_summarize):
    sent, _, counted = await _ask(_Plain(), mock_summarize)

    assert sent == [
        {"role": "system", "content": "You are a helpful agent. Be brief."},
        {"role": "user", "content": "How many orders are open?"},
    ]
    assert counted == "You are a helpful agent. Be brief."


@pytest.mark.asyncio
@patch(_SUMMARIZE, new_callable=AsyncMock)
async def test_what_ends_a_spent_budget_still_comes_last(mock_summarize):
    sent, _, _ = await _ask(_SaysMore(), mock_summarize, exhausted=True)

    assert sent[-2:] == [
        {"role": "user", "content": NOW},
        {"role": "user", "content": TOOL_BUDGET_EXHAUSTED_INSTRUCTION},
    ]


@pytest.mark.asyncio
@patch(_SUMMARIZE, new_callable=AsyncMock)
async def test_a_function_calling_seam_that_does_not_know_the_text_is_called_as_before(mock_summarize):
    adapter = _OldSeam()

    sent, _, _ = await _ask(adapter, mock_summarize)

    assert adapter.seam_calls == 1 and len(sent) == 2


@pytest.mark.asyncio
@patch(_SUMMARIZE, new_callable=AsyncMock)
async def test_a_function_calling_seam_is_given_the_text_to_send_it_itself(mock_summarize):
    mock_summarize.side_effect = lambda messages, *a, **kw: messages
    adapter, model = _TakesOver(), _model()

    await create_call_model_node(adapter, model, _settings())(_state(), config=None)

    assert adapter.given == [NOW] and model.ainvoke.await_count == 0
