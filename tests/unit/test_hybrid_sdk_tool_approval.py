"""Hybrid tool approval through the real SDK path.

``execute_python`` code is spliced into the same sandbox block a native call
becomes, so the approval check that scans that block sees a gated tool called
from code: the run pauses before the code runs, an approval runs it and answers
the call id with what the code printed, and a denial runs nothing.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool

from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType

pytestmark = pytest.mark.unit


class _Bound:
    def __init__(self, model):
        self._model = model

    async def ainvoke(self, messages, config=None, **kwargs):
        return await self._model.ainvoke(messages, config=config, **kwargs)


class _ScriptedModel:
    def __init__(self, responses):
        self._responses = list(responses)
        self.invocations = 0
        self.seen: list = []

    def bind_tools(self, tools, **kwargs):
        return _Bound(self)

    async def ainvoke(self, messages, config=None, **kwargs):
        self.invocations += 1
        self.seen.append(list(messages))
        if not self._responses:
            raise AssertionError("model asked for more responses than scripted")
        return self._responses.pop(0)


RAN: list = []
_CODE_CALL = {
    "name": "execute_python",
    "args": {"code": "for rid in [1, 2]:\n    print(await delete_record(record_id=rid))\n"},
    "id": "py1",
    "type": "tool_call",
}


def _delete_record():
    async def delete_record(record_id: int) -> str:
        """Delete a record."""
        RAN.append(record_id)
        return f"deleted {record_id}"

    return StructuredTool.from_function(
        coroutine=delete_record, name="delete_record", description="Delete a record."
    )


def _response(confirmed: bool) -> ActionResponse:
    return ActionResponse(
        action_id="tool_approval",
        response_type=ActionType.CONFIRMATION,
        confirmed=confirmed,
        timestamp=datetime.now().isoformat(),
    )


async def _guarded_hybrid_agent(model):
    from cuga.sdk import CugaAgent

    agent = CugaAgent(
        tools=[_delete_record()], model=model, execution_mode="hybrid", reset_policy_storage=True
    )
    await agent.policies.add_tool_approval(
        name="Approve deletions",
        required_tools=["delete_record"],
        approval_message="Deleting needs approval.",
    )
    return agent


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from cuga.config import settings

    monkeypatch.setattr(settings.policy, "enabled", True, raising=False)
    monkeypatch.setattr(settings.evolve, "enabled", False, raising=False)
    RAN.clear()
    yield
    RAN.clear()


@pytest.mark.asyncio
async def test_a_gated_tool_called_from_code_pauses_then_the_approved_code_runs():
    model = _ScriptedModel(
        [AIMessage(content="", tool_calls=[_CODE_CALL]), AIMessage(content="Deleted 1 and 2.")]
    )
    agent = await _guarded_hybrid_agent(model)

    paused = await agent.invoke("delete records 1 and 2", thread_id="hy-approval")

    assert model.invocations == 1 and RAN == [], "paused before the code ran"
    assert "Deleting needs approval." in paused.answer, paused.answer

    resumed = await agent.invoke(None, thread_id="hy-approval", action_response=_response(True))

    assert RAN == [1, 2] and resumed.answer == "Deleted 1 and 2."
    tool = [m for m in model.seen[1] if isinstance(m, ToolMessage)]
    assert tool and tool[0].tool_call_id == "py1"
    assert "deleted 1" in tool[0].content and "deleted 2" in tool[0].content


@pytest.mark.asyncio
async def test_a_denied_code_call_runs_nothing():
    model = _ScriptedModel([AIMessage(content="", tool_calls=[_CODE_CALL])])
    agent = await _guarded_hybrid_agent(model)

    await agent.invoke("delete records 1 and 2", thread_id="hy-denied")
    denied = await agent.invoke(None, thread_id="hy-denied", action_response=_response(False))

    assert RAN == [] and model.invocations == 1
    assert "cancelled" in denied.answer.lower(), denied.answer
