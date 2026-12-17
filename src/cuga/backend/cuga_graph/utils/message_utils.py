"""Shared helpers for conversation identity and message type conversion."""

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from langchain_core.messages import (
    BaseMessage,
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    ChatMessage,
)
from loguru import logger


ACTIVE_USER_TASK = "cuga_active_user_task"
_LEGACY_ACTIVE_USER_REQUEST = "cuga_active_user_request"
FC_MODE_VIOLATION_CORRECTION = (
    "You wrote a code block, but this session executes tools through native function-calling only. "
    "Code is never run here. Issue the tool call natively instead, or give the final answer as plain text."
)


def _message_field(message: Any, field: str, default: Any = None) -> Any:
    return message.get(field, default) if isinstance(message, dict) else getattr(message, field, default)


def _is_user_message(message: Any) -> bool:
    return _message_field(message, "type", _message_field(message, "role")) in {
        "human",
        "HumanMessage",
        "user",
    }


def is_summary_message(message: Any) -> bool:
    kwargs = _message_field(message, "additional_kwargs") or {}
    if kwargs.get("lc_source") == "summarization":
        return True
    content = str(_message_field(message, "content", "")).lower()
    return any(
        indicator in content
        for indicator in (
            "summary of previous",
            "summary of the previous",
            "summarizing the previous",
            "here is a summary",
            "previous conversation summary",
            "reference summary of earlier conversation",
        )
    )


def active_user_task_marker(message: Any) -> str | None:
    """Read the durable request identity from a user message or serialized record."""
    if not _is_user_message(message):
        return None
    metadata = _message_field(message, "response_metadata") or {}
    marker = metadata.get(ACTIVE_USER_TASK)
    return marker if isinstance(marker, str) and marker else None


def mark_user_task(message: BaseMessage) -> BaseMessage:
    """Give an incoming user message a request identity and preserve it on re-entry."""
    if active_user_task_marker(message):
        return message
    return message.model_copy(
        update={"response_metadata": {**message.response_metadata, ACTIVE_USER_TASK: uuid4().hex}}
    )


def mark_active_user_task(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Mark the newest human message in an incoming request batch."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if _is_user_message(message):
            marked = mark_user_task(message)
            return messages if marked is message else [*messages[:index], marked, *messages[index + 1 :]]
    return messages


def active_user_task_index(messages: Sequence[Any]) -> int | None:
    """Find the active request, falling back to older checkpoint formats."""
    for index in range(len(messages) - 1, -1, -1):
        if active_user_task_marker(messages[index]):
            return index

    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
        EMPTY_RESPONSE_CORRECTION,
        EXECUTION_OUTPUT_PREFIX,
    )
    from cuga.backend.cuga_graph.nodes.cuga_lite.nl_auto_continue_classifier import BLOCKED_CLAIM_CORRECTION
    from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.verify_result import VERIFY_BLOCKED_PREFIX

    feedback_prefixes = (
        EMPTY_RESPONSE_CORRECTION,
        EXECUTION_OUTPUT_PREFIX,
        FC_MODE_VIOLATION_CORRECTION,
        BLOCKED_CLAIM_CORRECTION,
        VERIFY_BLOCKED_PREFIX,
        "Tool result (",
    )
    fallback = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not _is_user_message(message):
            continue
        content = str(_message_field(message, "content") or "").strip()
        if not content:
            continue
        kwargs = _message_field(message, "additional_kwargs") or {}
        if kwargs.get(_LEGACY_ACTIVE_USER_REQUEST):
            return index
        if (
            fallback is None
            and not is_summary_message(message)
            and not content.startswith(feedback_prefixes)
            and not content.endswith("from a context-window overflow.]")
            and content != "continue"
        ):
            fallback = index
    return fallback


def active_user_task_text(messages: Sequence[Any] | None) -> str | None:
    if not messages:
        return None
    index = active_user_task_index(messages)
    if index is None:
        return None
    return str(_message_field(messages[index], "content") or "").strip() or None


def convert_to_proper_message_type(message: BaseMessage) -> BaseMessage:
    """
    Convert a generic BaseMessage to a proper message subclass.

    This handles cases where messages are instantiated as BaseMessage
    instead of specific types like AIMessage, HumanMessage, etc.

    Args:
        message: A BaseMessage instance (possibly generic)

    Returns:
        A properly typed message (AIMessage, HumanMessage, etc.)
    """
    # Validate that message has content attribute and it's not None
    if not hasattr(message, 'content') or message.content is None:
        logger.warning(f"Message missing content attribute or content is None: {message}")
        return HumanMessage(content='')

    # If already a specific subclass (not just BaseMessage), return as-is
    if type(message) is not BaseMessage:
        return message

    # Try to infer the correct type from message attributes
    # Check for 'type' attribute first (common in serialized messages)
    msg_type = getattr(message, 'type', None)

    if msg_type == 'ai' or msg_type == 'AIMessage':
        return AIMessage(
            content=message.content,
            additional_kwargs=message.additional_kwargs,
            response_metadata=getattr(message, 'response_metadata', {}),
            id=message.id,
            tool_calls=getattr(message, 'tool_calls', []),
        )
    elif msg_type == 'human' or msg_type == 'HumanMessage':
        return HumanMessage(
            content=message.content,
            additional_kwargs=message.additional_kwargs,
            response_metadata=message.response_metadata,
            id=message.id,
        )
    elif msg_type == 'system' or msg_type == 'SystemMessage':
        return SystemMessage(
            content=message.content, additional_kwargs=message.additional_kwargs, id=message.id
        )
    elif msg_type == 'tool' or msg_type == 'ToolMessage':
        # ToolMessage requires tool_call_id
        # First try to get tool_call_id from direct attribute, then fall back to additional_kwargs
        tool_call_id = getattr(message, 'tool_call_id', None) or message.additional_kwargs.get(
            'tool_call_id', 'unknown'
        )
        return ToolMessage(
            content=message.content,
            tool_call_id=tool_call_id,
            additional_kwargs=message.additional_kwargs,
            id=message.id,
        )
    elif msg_type == 'chat' or msg_type == 'ChatMessage':
        role = message.additional_kwargs.get('role', 'user')
        return ChatMessage(
            content=message.content, role=role, additional_kwargs=message.additional_kwargs, id=message.id
        )

    # Default to HumanMessage if we can't determine the type
    logger.debug(f"Could not determine message type for {message}, defaulting to HumanMessage")
    return HumanMessage(content=message.content, additional_kwargs=message.additional_kwargs, id=message.id)


# Made with Bob
