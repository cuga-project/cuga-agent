"""A lifecycle hook asks the user before a tool call runs (``AskUser``).

It uses the pause of ``user_interaction.py``. Two things differ: the action is a confirmation or a choice, which the page
of the server shows as a card with buttons, and the paused call has not run. After the answer the model makes the
call again, and the hook, which was told the answer, checks it again.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Union

from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import (
    ActionType,
    FollowUpAction,
    SelectOption,
)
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
    request = UserInteraction(
        kind=KIND,
        data={"text": ask.text, "yes": ask.yes, "no": ask.no, "choices": ask.choices, "data": ask.data},
    )
    return UserInteractionPause(request.payload_copy(), tool_name=tool, arguments=args)


def as_card(action: FollowUpAction, pending: PendingInteraction) -> FollowUpAction:
    """The question as a card with buttons. Any other interaction is for the host application and stays as it is."""
    if pending.kind != KIND:
        return action
    card: Dict[str, Any] = {"description": pending.data["text"], "cancel_text": pending.data["no"]}
    if pending.data["choices"]:
        options = [SelectOption(value=value, label=label) for value, label in pending.data["choices"].items()]
        card |= {"action_name": "Please choose", "type": ActionType.SINGLE_SELECT.value, "options": options}
    else:
        card |= {
            "action_name": "Please confirm",
            "type": ActionType.CONFIRMATION.value,
            "button_text": pending.data["yes"],
        }
    return action.model_copy(update=card)


async def continue_after_answer(state: Any, hooks: Any, output_limit: int = 0) -> None:
    """The run goes on after a user interaction: ``state.hitl_response`` becomes the reply of the paused call."""
    response = state.hitl_response
    pending = _pending(response.additional_data)
    if pending is None or pending.kind != KIND:
        return apply_resume(state, output_limit=output_limit)

    answer = _answer(response, pending)
    note = None
    if answer is not None and hooks:
        note = await hooks.aon_user_answer(pending.data["data"], answer)
    if answer is None:
        text = (
            "The answer was for an older question. The call has not run. Make it again if it is still needed."
        )
    elif answer is True:
        text = "The user said yes. The call has not run yet. Make exactly the same call again now."
    elif answer:
        text = (
            f"The user answered: {answer}. The call has not run yet. Make it again now. "
            "Change its arguments only where this answer makes them wrong."
        )
    else:
        text = "The user said no. The call did not run. Do not make it again. Tell the user that nothing was done."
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


def _answer(response: Any, pending: PendingInteraction) -> Optional[Union[bool, str]]:
    """The answer as ``on_user_answer`` gets it, or None for a click on an old card. What is not clear is a no."""
    resume = InteractionResume.from_action_response(response)
    if resume is not None:  # the SDK
        id, given = resume.id, resume.result if resume.status == "resolved" else False
    else:
        submitted = _pending(response.submitted_additional_data)
        id = submitted.id if submitted else None
        given = (response.selected_values or [False])[0] if pending.data["choices"] else response.confirmed
    if id != pending.id:
        return None
    if pending.data["choices"]:
        return given if isinstance(given, str) and given in pending.data["choices"] else False
    return given is True


def _pending(additional_data: Any) -> Optional[PendingInteraction]:
    return pending_from_action({"action_id": ActionIds.USER_INTERACTION, "additional_data": additional_data})
