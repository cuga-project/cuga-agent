"""A tool pauses the run for a user interaction that the host application handles (#1254).

This is one more human-in-the-loop action on the existing path (``SuggestHumanActions`` and
``WaitForResponse``), like tool approval. Only the trigger and the answer differ:

1. A tool given to ``CugaAgent(tools=...)`` and marked with ``metadata={"user_interaction": True}``
   returns :class:`UserInteraction`, after its own work (for example, storing a draft).
   The tool's wrapper raises ``UserInteractionPause``
   (``cuga_lite/adapter/user_interaction_pause.py``). It is a ``BlockPause``, so the code block stops at
   that call: the statements after it do not run, and the variables computed before it are kept.
2. The sandbox node turns the pause into a ``USER_INTERACTION`` action (:func:`interaction_action`).
   The run stops before ``WaitForResponse``, and the checkpoint keeps the pending interaction.
3. ``invoke()`` returns it as ``InvokeResult.pending_interaction``, ``stream()`` ends with it, and
   ``get_pending_interaction()`` reads it again from the checkpoint (:func:`pending_from_snapshot`).
4. The host runs the interaction in its own UI. It resumes once with :class:`InteractionResume`.
   :func:`check_resume` refuses a repeated, stale or late resume before anything runs.
   :func:`apply_resume` gives the agent the result as the paused call's result.

Only marked tools registered with the SDK can pause (opt-in, :data:`USER_INTERACTION_METADATA_KEY`):

- The wrapper is applied to direct LangChain tools only, and it checks for a ``UserInteraction`` instance.
  MCP and OpenAPI tool results are plain data, so a result that only looks like a request does not pause.
- A call to a marked tool runs alone in its code block, so that no other tool call starts after a pause.
  Calls to unmarked tools keep running in parallel (``asyncio.gather``).
- An unmarked SDK tool that returns ``UserInteraction`` gets an error that names the missing mark, and the
  run does not pause.

This module holds the public contract and imports nothing from CugaLite, because ``cuga.sdk`` imports it
when it loads (``InvokeResult.pending_interaction``).
"""

from __future__ import annotations

import ast
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Dict, Literal, Mapping, Optional

from pydantic import BaseModel, Field, JsonValue, field_validator

from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import (
    ActionResponse,
    ActionType,
    AdditionalData,
    FollowUpAction,
)
from cuga.backend.cuga_graph.utils.nodes_names import ActionIds, NodeNames

InteractionStatus = Literal["resolved", "cancelled", "expired"]

# Key of the pending interaction in ``FollowUpAction.additional_data.tool``.
_PENDING_KEY = "user_interaction"
_MAX_CALL_CHARS = 300
_host_interactions_allowed: ContextVar[bool] = ContextVar("host_interactions_allowed", default=True)

#: Tool metadata key that lets a tool start user interactions: ``metadata={"user_interaction": True}``.
USER_INTERACTION_METADATA_KEY = "user_interaction"


def starts_user_interactions(tool: Any) -> bool:
    """Whether the tool's author marked it to start user interactions (``tool.metadata["user_interaction"]``)."""
    return bool((getattr(tool, "metadata", None) or {}).get(USER_INTERACTION_METADATA_KEY))


@contextmanager
def without_host_interactions():
    """A delegated run has no host UI to display or resume an interaction."""
    token = _host_interactions_allowed.set(False)
    try:
        yield
    finally:
        _host_interactions_allowed.reset(token)


def require_interaction_host() -> None:
    if not _host_interactions_allowed.get():
        raise ValueError("Host-managed user interactions are not supported in delegated agents.")


def _check_json(value: Any) -> Any:
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("UserInteraction.data must contain only JSON-compatible values.") from exc
    return value


class UserInteraction(BaseModel):
    """Return this from a tool to pause the run until the host application finishes a user interaction.

    Mark the tool first, with ``metadata={"user_interaction": True}``::

        @tool
        def open_table_editor(rows: list) -> UserInteraction:
            ...
            return UserInteraction(kind="table_designer", data={"draft_id": draft_id})

        open_table_editor.metadata = {"user_interaction": True}
        agent = CugaAgent(tools=[open_table_editor, ...])

    A call to a marked tool runs alone in its code block (calls to other tools still run in parallel).
    An unmarked tool that returns this gets an error instead, and the run does not pause.

    The host gets it back as ``InvokeResult.pending_interaction`` and resumes the run with
    ``agent.invoke(None, thread_id=..., resume=InteractionResume(...))``. The resumed result becomes the
    tool's result; the tool is not called again.
    """

    kind: str = Field(..., min_length=1, description="The host's widget, for example 'table_designer'")
    data: Dict[str, JsonValue] = Field(
        default_factory=dict,
        description="What the host's UI needs to start, for example a draft id. Pass large payloads by reference.",
    )
    expires_at: Optional[datetime] = Field(
        None, description="After this time, only 'expired' or 'cancelled' is accepted. Naive means UTC."
    )

    @field_validator("data")
    @classmethod
    def validate_data(cls, value: Dict[str, JsonValue]) -> Dict[str, JsonValue]:
        return _check_json(value)

    def payload_copy(self) -> "UserInteraction":
        # Validate again because nested values may have changed after construction.
        _check_json(self.data)
        return self.model_copy(deep=True)


class PendingInteraction(BaseModel):
    """A user interaction that a tool started and that the host has not resumed yet."""

    id: str = Field(..., description="Resume with this id; each id can be resumed once")
    tool_name: str
    tool_call_id: Optional[str] = Field(
        None, description="The native tool call id in function-calling mode; None in CodeAct"
    )
    kind: str
    data: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    expires_at: Optional[datetime] = None

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        return self.expires_at is not None and (now or datetime.now(timezone.utc)) >= _utc(self.expires_at)


class InteractionResume(BaseModel):
    """The host's final outcome of a pending interaction.

    - ``resolved``: ``result`` becomes the paused tool's result, unchanged.
    - ``cancelled`` / ``expired``: the tool's result says so (with ``reason``, if given), and the agent
      continues, for example to tell the user.
    """

    id: str
    status: InteractionStatus
    result: Any = Field(
        None, description="The final result (JSON-compatible); used when status is 'resolved'"
    )
    reason: Optional[str] = Field(None, description="Why the interaction was cancelled or expired")

    def to_action_response(self) -> ActionResponse:
        """The ``ActionResponse`` that resumes the paused graph (``WaitForResponse`` keeps ``metadata``)."""
        return ActionResponse(
            action_id=ActionIds.USER_INTERACTION,
            response_type=ActionType.USER_INTERACTION,
            timestamp=datetime.now(timezone.utc).isoformat(),
            metadata={
                "interaction_id": self.id,
                "status": self.status,
                "result": self.result,
                "reason": self.reason,
            },
        )

    @classmethod
    def from_action_response(cls, response: Any) -> Optional["InteractionResume"]:
        """The resume an ``ActionResponse`` carries, or None when it is not a valid user-interaction resume."""
        metadata = getattr(response, "metadata", None) or {}
        try:
            return cls(
                id=metadata.get("interaction_id"),
                status=metadata.get("status"),
                result=metadata.get("result"),
                reason=metadata.get("reason"),
            )
        except ValueError:
            return None


class InteractionPendingError(RuntimeError):
    """A new message was sent to a thread that waits for a user interaction. Nothing was changed.

    Resume the interaction first (``status="cancelled"`` discards it).
    """

    def __init__(self, pending: PendingInteraction):
        self.pending = pending
        super().__init__(
            f"Thread waits for the {pending.kind!r} user interaction {pending.id} (started by {pending.tool_name}). "
            "Resume it with InteractionResume before sending a new message."
        )


class InteractionResumeError(ValueError):
    """A resume was refused (repeated, stale, unknown, 'resolved' after expiry, or sent while another resume
    of the same thread runs). Nothing was changed."""


def call_text(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """``tool(a=1, b='x')`` for the agent's history, shortened."""
    args = ", ".join(f"{k}={v!r}" for k, v in arguments.items())
    if len(args) > _MAX_CALL_CHARS:
        args = args[: _MAX_CALL_CHARS - 3] + "..."
    return f"{tool_name}({args})"


def assigned_variable(code: Optional[str], tool_name: str, line: Optional[int] = None) -> Optional[str]:
    """The variable a CodeAct block assigns the paused call's result to (``x = await tool(...)``), if any.

    ``line``: the line of ``code`` where the block was at the pause, when the executor knows it. Only the
    assignment on that line counts. Without it, every assignment of the tool's result counts, and they must
    all use the same name: when two names are possible, it is not known which call paused, so there is none.
    """
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return None
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if line is not None and not node.lineno <= line <= (node.end_lineno or node.lineno):
            continue
        if isinstance(value, ast.Await):
            value = value.value
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == tool_name
        ):
            names.add(target.id)
    return names.pop() if len(names) == 1 else None


def interaction_action(
    request: UserInteraction,
    *,
    tool_name: str,
    arguments: Mapping[str, Any],
    tool_call_id: Optional[str] = None,
    variable: Optional[str] = None,
    return_to: Optional[str] = None,
) -> tuple[FollowUpAction, PendingInteraction]:
    """The ``USER_INTERACTION`` action that pauses the run, and the pending interaction it carries."""
    pending = PendingInteraction(
        id=f"ui_{uuid.uuid4().hex}",
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        kind=request.kind,
        data=request.data,
        created_at=datetime.now(timezone.utc),
        expires_at=_utc(request.expires_at) if request.expires_at else None,
    )
    action = FollowUpAction(
        action_id=ActionIds.USER_INTERACTION,
        action_name=request.kind,
        description=f"Waiting for the user to finish the {request.kind!r} interaction ({tool_name}).",
        type=ActionType.USER_INTERACTION,
        callback_url="",
        return_to=return_to,
        additional_data=AdditionalData(
            tool={
                _PENDING_KEY: pending.model_dump(mode="json"),
                "call": call_text(tool_name, arguments),
                "variable": variable,
            }
        ),
    )
    return action, pending


def pause_note(pending: PendingInteraction, call: str, output: str, *, locals_recovered: bool = True) -> str:
    """The CodeAct observation for the paused block; the result follows in the next message."""
    note = (
        f"Execution paused at `{call}`: the tool started the {pending.kind!r} user interaction ({pending.id}). "
        "No subsequent tool calls ran in this block. Do not replay calls that already ran. "
        + (
            "Variables computed before the pause were preserved. "
            if locals_recovered
            else "The sandbox could not keep the block's variables as they were at the pause; check a variable "
            "from this block before you use it. "
        )
        + "The tool's result comes in the next message, after the user finishes."
    )
    return f"{note}\n\nOutput before the pause:\n{output}" if output and output.strip() else note


def waiting_reply(pending: PendingInteraction) -> str:
    """The function-calling reply of the paused call until the host resumes; the result replaces it."""
    return f"Waiting for the user to finish the {pending.kind!r} interaction ({pending.id})."


def not_executed_reason(tool_name: str) -> str:
    """The function-calling reply of the calls after the paused one in the same turn."""
    return (
        f"Not executed: the run paused for a user interaction at {tool_name} before this call ran. "
        "Issue the call again if you still need it."
    )


def _tool_data(action_or_data: Any) -> Optional[Mapping[str, Any]]:
    data = getattr(action_or_data, "tool", None)
    if data is None and isinstance(action_or_data, Mapping):
        data = action_or_data.get("tool")
    return data if isinstance(data, Mapping) and _PENDING_KEY in data else None


def pending_from_action(action: Any) -> Optional[PendingInteraction]:
    """The pending interaction of a ``hitl_action`` (a ``FollowUpAction`` or its dict), if it is one."""
    if action is None:
        return None
    if isinstance(action, Mapping):
        action_id, additional = action.get("action_id"), action.get("additional_data")
    else:
        action_id, additional = getattr(action, "action_id", None), getattr(action, "additional_data", None)
    tool = _tool_data(additional)
    if action_id != ActionIds.USER_INTERACTION or tool is None:
        return None
    return PendingInteraction.model_validate(tool[_PENDING_KEY])


def pending_from_snapshot(snapshot: Any) -> Optional[PendingInteraction]:
    """The interaction a thread waits for, from its LangGraph state snapshot."""
    if snapshot is None or NodeNames.WAIT_FOR_RESPONSE not in (getattr(snapshot, "next", None) or ()):
        return None
    return pending_from_action((getattr(snapshot, "values", None) or {}).get("hitl_action"))


def check_resume(
    pending: Optional[PendingInteraction], resume: InteractionResume, now: Optional[datetime] = None
) -> None:
    """Refuse a resume that does not answer the pending interaction. Raises :class:`InteractionResumeError`."""
    if pending is None:
        raise InteractionResumeError(
            f"No user interaction is pending on this thread: {resume.id} was already resumed or does not exist."
        )
    if resume.id != pending.id:
        raise InteractionResumeError(f"{resume.id} is not the pending user interaction ({pending.id}).")
    if resume.status == "resolved" and pending.is_expired(now):
        raise InteractionResumeError(
            f"User interaction {pending.id} expired at {_utc(pending.expires_at).isoformat()}; "
            "resume it with status 'expired' or 'cancelled'."
        )


def apply_resume(state: Any, output_limit: int = 0) -> None:
    """Give the agent the host's outcome as the paused call's result (``state.hitl_response``).

    ``additional_data`` was restored from the run's own action by ``WaitForResponse``, so the pending
    interaction read from it is trusted. The SDK already ran :func:`check_resume`; it runs again here for
    callers that resume the graph directly.

    CodeAct: a resolved result is stored in the variable the block assigned the call to, and the next
    message shows it. Function calling: the paused call's waiting reply is replaced with the result.
    """
    from langchain_core.messages import HumanMessage, ToolMessage

    response = state.hitl_response
    tool = _tool_data(response.additional_data) or {}
    pending = PendingInteraction.model_validate(tool[_PENDING_KEY]) if tool else None
    resume = InteractionResume.from_action_response(response)
    call = str(tool.get("call") or (pending.tool_name if pending else "the paused tool"))
    error: Optional[str] = None
    try:
        if resume is None:
            raise InteractionResumeError("The response is not a valid InteractionResume.")
        check_resume(pending, resume)
    except InteractionResumeError as exc:
        error = str(exc)

    messages = list(state.chat_messages or [])
    if error is not None or pending is None or resume is None:
        text = (
            f"Result of `{call}`: the user interaction could not be continued ({error}). The tool returned no "
            "result. Tell the user and ask whether to start again."
        )
        status = "error"
    elif resume.status == "resolved":
        variable = tool.get("variable") or f"{pending.tool_name}_result"
        state.variables_manager.add_variable(
            resume.result, name=variable, description=f"Result of {call} (user interaction {pending.kind})"
        )
        if pending.tool_call_id:
            text = _clip(_as_text(resume.result), output_limit)
        else:
            text = (
                f"Result of `{call}`: the user finished the {pending.kind!r} interaction ({pending.id}). "
                f"The result is stored in the variable `{variable}`:\n"
                f"```json\n{_clip(_as_json(resume.result), output_limit)}\n```"
            )
        status = "success"
    else:
        what = "cancelled" if resume.status == "cancelled" else "did not finish before it expired"
        reason = f" Reason: {resume.reason}" if resume.reason else ""
        text = (
            f"Result of `{call}`: the user {what} the {pending.kind!r} interaction ({pending.id}).{reason} "
            "The tool returned no result. Do not call the tool again on your own; tell the user and ask how "
            "to continue."
        )
        status = "error"

    call_id = pending.tool_call_id if pending else None
    if call_id:
        reply = ToolMessage(content=text, tool_call_id=call_id, name=pending.tool_name, status=status)
        for index in range(len(messages) - 1, -1, -1):
            if isinstance(messages[index], ToolMessage) and messages[index].tool_call_id == call_id:
                messages[index] = reply.model_copy(update={"name": messages[index].name or pending.tool_name})
                break
        else:
            messages.append(reply)
    else:
        messages.append(HumanMessage(content=text))
    state.chat_messages = messages


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _as_json(value: Any) -> str:
    try:
        return json.dumps(value, indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _clip(text: str, limit: int) -> str:
    if not limit or len(text) <= limit:
        return text
    return text[:limit] + f"\n... [result truncated: {len(text) - limit} more characters]"
