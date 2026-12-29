"""A lifecycle hook asks the user for a yes before a tool call runs (``AskUser``).

It uses the pause of ``user_interaction.py``. Two things differ: the action is a confirmation, which the page of the
server already shows as a card with two buttons, and the paused call has not run. After the answer the model makes the
call again, and the hook, which was told the answer, checks it again.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionType, FollowUpAction
from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import (
    InteractionResume,
    PendingInteraction,
    UserInteraction,
    apply_resume,
    pending_from_action,
    require_interaction_host,
)
from cuga.backend.cuga_graph.utils.nodes_names import ActionIds

KIND = "hook_question"


def pause_for(ask: Any, tool: str, args: Dict[str, Any]) -> BaseException:
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.user_interaction_pause import UserInteractionPause

    require_interaction_host()  # a delegated agent has nobody to ask: the call fails and does not run
    request = UserInteraction(kind=KIND, data={"text": ask.text, "yes": ask.yes, "data": ask.data})
    return UserInteractionPause(request.payload_copy(), tool_name=tool, arguments=args)


def as_card(action: FollowUpAction, pending: PendingInteraction) -> FollowUpAction:
    """The question as a confirmation. Any other interaction is for the host application and stays as it is."""
    if pending.kind != KIND:
        return action
    return action.model_copy(
        update={
            "action_name": "Please confirm",
            "description": pending.data["text"],
            "type": ActionType.CONFIRMATION.value,
            "button_text": pending.data["yes"],
        }
    )


async def continue_after_answer(state: Any, hooks: Any, output_limit: int = 0) -> None:
    """The run goes on after a user interaction: ``state.hitl_response`` becomes the reply of the paused call."""
    response = state.hitl_response
    pending = _pending(response.additional_data)
    if pending is None or pending.kind != KIND:
        return apply_resume(state, output_limit=output_limit)

    yes = _answer(response, pending)
    note = None
    if yes is None:
        text = (
            "The answer was for an older question. The call has not run. Make it again if it is still needed."
        )
    else:
        note = await hooks.aon_user_answer(pending.data["data"], yes) if hooks else None
        text = (
            "The user said yes. The call has not run yet. Make exactly the same call again now."
            if yes
            else "The user said no. The call did not run. Do not make it again. Tell the user that nothing was done."
        )
    response.metadata = (
        InteractionResume(id=pending.id, status="resolved", result=f"{text}\n{note}" if note else text)
        .to_action_response()
        .metadata
    )
    apply_resume(state)


def forget_unanswered(state: Any) -> None:
    """The user wrote a new message instead of an answer: the old question must not come back after this turn."""
    if pending_from_action(state.hitl_action) is not None:
        state.hitl_action = None


def _answer(response: Any, pending: PendingInteraction) -> Optional[bool]:
    """Yes or no, or None when it does not answer this question: a click on an old card, or no clear answer."""
    resume = InteractionResume.from_action_response(response)
    if resume is not None:  # the SDK
        return resume.status == "resolved" and resume.result is True if resume.id == pending.id else None
    submitted = _pending(response.submitted_additional_data)
    if submitted is None or submitted.id != pending.id:
        return None
    return response.confirmed is True


def _pending(additional_data: Any) -> Optional[PendingInteraction]:
    return pending_from_action({"action_id": ActionIds.USER_INTERACTION, "additional_data": additional_data})
