"""Answers to a question of a hook: once only, and in the words of a caller over A2A."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cuga.backend.cuga_graph.nodes.human_in_the_loop import hook_question
from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import interaction_action
from cuga.backend.hooks import AskUser
from cuga.backend.server.agent_protocol.simple_runner import SimpleAgentRunner
from cuga.backend.server.answer_once import answer_once

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("paused", [True, False])
async def test_an_answer_counts_once(paused):
    turns = []

    async def turn():
        turns.append(1)
        await asyncio.sleep(0.01)
        yield "went on"

    graph = SimpleNamespace(
        aget_state=AsyncMock(return_value=SimpleNamespace(next=("wait",) if paused else ()))
    )

    async def click():
        return [event async for event in answer_once(graph, "thread", "question", turn, "closed")]

    said = await asyncio.gather(click(), click())
    assert said == ([["went on"], ["closed"]] if paused else [["closed"], ["closed"]])
    assert len(turns) == int(paused)


@pytest.mark.parametrize(
    ("ask", "message", "answer"),
    [
        (AskUser("Which?", choices={"a": "Softly", "b": "Hard"}), "hard", "b"),
        (AskUser("Which?", choices={"a": "Softly", "b": "Hard"}), "deny", False),
        (AskUser("Pay?"), "approve", True),
        (AskUser("Pay?"), "deny", False),
    ],
)
def test_an_answer_over_a2a(ask, message, answer):
    pending, card = _question(ask)
    runner = SimpleAgentRunner(None, None)
    decision = runner._decide(card, message, None)
    response = runner._build_response(card, decision, message)
    response.submitted_additional_data = response.additional_data
    assert hook_question._answer(response, pending) == answer


def test_an_unclear_choice_over_a2a_is_asked_again():
    _, card = _question(AskUser("Which?", choices={"a": "Softly", "b": "Hard"}))
    runner = SimpleAgentRunner(None, None)
    assert runner._decide(card, "approve", None) is None
    assert "- Softly\n- Hard" in runner._input_required_event(card).data["text"]


def _question(ask):
    request = hook_question.pause_for(ask, "pay", {"amount": 5}).request
    action, pending = interaction_action(request, tool_name="pay", arguments={"amount": 5})
    return pending, hook_question.as_card(action, pending).model_dump()
