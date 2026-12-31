"""A process that stops and starts again.

What is in memory goes with the process: the session, the screen that was filled in, the action that
was kept aside for an approval. What stays is what was written down: CUGA's checkpoint of the
conversation, when the deployment keeps it on disk, and the journal, when it is kept in files.

These tests end one agent without closing anything, as a crash does, and start another on the same
files. A real ``CugaAgent`` runs each of them, with a scripted model. The application is another system:
it lives on, and it has ended the session that the dead process held.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import ToolMessage

from cuga.backend.computer_use import Action
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.journal import FileJournal
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen
from tests.unit.computer_use.test_agent_end_to_end import (
    CANCEL_BY_PROCEDURE,
    TASK,
    ScriptedModel,
    Step,
    approval,
    cancelling,
    confirming,
    no_sleep,
    reporting_values,
    settings_for_an_agent,
)

pytestmark = pytest.mark.unit

SIGN_ON = {"user": "clerk", "password": "open-sesame"}  # pragma: allowlist secret
THREAD = "conversation-1"


class ProcessDied(BaseException):
    """The process stops here. Nothing below it gets to write anything down."""


class DiesAfterSending(InMemoryTextScreen):
    """A session whose process dies right after an action reached the application."""

    dies_on: Optional[str] = None

    async def act(self, action: Action, *, expected_version: int) -> Any:
        after = await super().act(action, expected_version=expected_version)
        if self.dies_on == action.name and action.args.get("key") == "enter" and self._app.cancellations:
            raise ProcessDied()
        return after


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)


class Deployment:
    """One application, and the two things a deployment keeps on disk. ``start`` is a new process."""

    def __init__(
        self, folder: Path, scripts: Dict[str, List[Step]], *, dies_on: Optional[str] = None
    ) -> None:
        self.app = OrderDesk()
        self._folder, self._scripts, self._dies_on = folder, scripts, dies_on
        self._handles: List[Any] = []
        self.uses: List[ComputerUse] = []
        self.agent: Any = None
        self.use: Optional[ComputerUse] = None
        self.model: Optional[ScriptedModel] = None

    def _session(self) -> InMemoryTextScreen:
        made = DiesAfterSending(self.app, credentials=SIGN_ON.__getitem__, settle_timeout=0.2, sleep=no_sleep)
        made.dies_on = self._dies_on
        return made

    async def start(self, *, first: bool = False) -> "Deployment":
        from cuga.backend.storage.checkpoint.factory import create_checkpointer

        kept = SimpleNamespace(
            checkpointer="durable", mode="local", checkpoint_db_path=str(self._folder / "checkpoints.db")
        )
        handle = await create_checkpointer(kept)
        self._handles.append(handle)
        procedures = [desk_data.procedure(one) for one in (desk_data.CANCEL_ORDER, desk_data.ORDER_STATUS)]
        self.use = ComputerUse(
            environment=self._session,
            profile=desk_data.profile(),
            procedures=procedures,
            journal=FileJournal(self._folder / "journal"),
            settle_timeout=0.1,
        )
        self.uses.append(self.use)
        self.model = ScriptedModel(self._scripts)
        self.agent = await self.use.create_agent(
            model=self.model, checkpointer=handle.saver, reset_policy_storage=first, filesystem_sync=False
        )
        return self

    async def restart(self, *, dies_on: Optional[str] = None) -> "Deployment":
        """The process is gone: nothing of it is closed. The application ends the session it held."""
        self.app.sign_off()
        self._dies_on = dies_on
        return await self.start()

    async def paused(self) -> bool:
        state = await self.agent.graph.aget_state({"configurable": {"thread_id": THREAD}})
        return state.next == ("WaitForResponse",)

    async def close(self) -> None:
        for use in self.uses:
            await use.aclose()
        for handle in self._handles:
            await handle.aclose()


@pytest.fixture
async def deployment(tmp_path, request):
    scripts, options = request.param if isinstance(request.param, tuple) else (request.param, {})
    made = Deployment(tmp_path, scripts, **options)
    yield made
    await made.close()


# What the model does: it starts the procedure and confirms. After the restart it is told that the session was
# lost, starts the procedure again, and confirms again.
BY_PROCEDURE = {
    "Cancel": [CANCEL_BY_PROCEDURE, confirming, CANCEL_BY_PROCEDURE, confirming, reporting_values]
}
LOST = (
    "Stopped at step confirm of cancel-order, after 8 actions by code: the session with the application was "
    "lost, and step confirm cannot be taken up in a new session. The run was ended. Nothing was sent twice. "
    "Look at the application to see what was done before you start anything again."
)


def replies(deployment) -> List[str]:
    return [m.content for m in deployment.model.seen[-1] if isinstance(m, ToolMessage)]


@pytest.mark.parametrize("deployment", [BY_PROCEDURE], indirect=True)
async def test_a_procedure_that_waited_for_approval_when_the_process_stopped_changes_nothing_twice(
    deployment,
):
    """The form that code had filled in is gone with the session, and the step that waited cannot be taken
    up in a new one. The run ends and says so. Started again, the procedure asks again and is done once."""
    await deployment.start(first=True)
    await deployment.agent.invoke(TASK, thread_id=THREAD)
    assert await deployment.paused() and deployment.app.cancellations == []
    request = deployment.use.pending(THREAD).id

    await deployment.restart()

    assert await deployment.paused(), "CUGA kept the conversation where it stood"
    assert deployment.use.pending(THREAD).id == request, "and the journal kept what it waits for"
    await deployment.agent.invoke(None, thread_id=THREAD, action_response=approval(True))
    assert replies(deployment)[1] == LOST and deployment.app.cancellations == []
    assert await deployment.paused(), "the model started the procedure again, and the user is asked again"
    assert deployment.use.pending(THREAD).id != request

    result = await deployment.agent.invoke(None, thread_id=THREAD, action_response=approval(True))

    assert deployment.app.cancellations == [("1182", "the customer asked")], "once, and not twice"
    assert result.error is None and "refund=147.00" in result.answer


@pytest.mark.parametrize("deployment", [BY_PROCEDURE], indirect=True)
async def test_a_request_that_was_refused_cannot_be_approved_after_a_restart(deployment):
    await deployment.start(first=True)
    await deployment.agent.invoke(TASK, thread_id=THREAD)
    request = deployment.use.pending(THREAD)
    await deployment.agent.invoke(None, thread_id=THREAD, action_response=approval(False))
    assert await deployment.use.deny(THREAD, by="dana") is True, "the host passes the refusal on"

    await deployment.restart()

    assert deployment.use.pending(THREAD) is None
    confirm = {tool.name: tool for tool in deployment.use.tools()}["screen_confirm"]
    deployment.agent.hooks.set_thread(THREAD)
    refused = await confirm.coroutine(request=request.id, summary=request.summary)
    assert refused == f"Not done: no request {request.id} is waiting for approval."
    assert deployment.app.cancellations == []
    assert [e["by"] for e in deployment.use.audit(THREAD) if e["kind"] == "denied"] == ["dana"], (
        "the refusal is on record after the restart"
    )


BY_STEPS = {"Cancel": cancelling("1182", "the customer asked")}


@pytest.mark.parametrize("deployment", [(BY_STEPS, {"dies_on": "press"})], indirect=True)
async def test_after_a_process_died_in_the_middle_of_a_change_nothing_is_changed_until_a_person_has_looked(
    deployment,
):
    """The action reached the application, and the process died before it could write down what came
    back. Nobody knows whether the order was cancelled. The journal knows that it is not known."""
    await deployment.start(first=True)
    await deployment.agent.invoke(TASK, thread_id=THREAD)
    assert await deployment.paused()
    with pytest.raises(ProcessDied):
        await deployment.agent.invoke(None, thread_id=THREAD, action_response=approval(True))
    assert deployment.app.cancellations == [("1182", "the customer asked")], "it did take effect"

    await deployment.restart()

    assert deployment.use.stepper.unknown(deployment.use.key(THREAD)) is True
    tools = {tool.name: tool for tool in deployment.use.tools()}
    deployment.agent.hooks.set_thread(THREAD)
    again = await tools["screen_run_cancel_order"].coroutine(order="1182", reason="the customer asked")
    # The procedure reads its way to the order. Its own check finds it cancelled, before any change.
    assert again.startswith("Stopped at step open-order of cancel-order") and 'holds "cancelled"' in again
    assert len(deployment.app.cancellations) == 1, "nothing was sent a second time"
    assert deployment.use.stepper.unknown(deployment.use.key(THREAD)) is True, "nobody has said they checked"

    assert deployment.use.settle(THREAD, by="dana", note="the order shows as cancelled") is True
    audit = deployment.use.audit(THREAD)
    assert [e["kind"] for e in audit if e["kind"] in ("unknown", "settled")] == ["unknown", "settled"]
    assert any(e["kind"] == "intent" and e["changes"] for e in audit), (
        "what was sent is on record from before"
    )
