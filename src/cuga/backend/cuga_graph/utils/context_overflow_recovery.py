"""Single-pass recovery from provider context-window overflow errors.

Detects typed provider overflow exceptions (such as LiteLLM's
``ContextWindowExceededError`` or OpenAI's structured
``context_length_exceeded`` code) without matching free-text error messages,
compacts conversation history and shortens oversized tool results from the
newest turn, and retries the model call once.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Optional

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from loguru import logger

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import EMPTY_RESPONSE_CORRECTION
from cuga.backend.cuga_graph.utils.context_management_utils import truncate_head_tail
from cuga.backend.cuga_graph.utils.tool_result_text import is_rendered_tool_result

DEFAULT_OVERFLOW_TOOL_RESULT_MAX_CHARS = 4000
DEFAULT_OVERFLOW_KEEP_RECENT_MESSAGES = 4
_COMPACTION_NOTICE_SUFFIX = "from a context-window overflow.]"
_MIN_TOOL_RESULT_CHARS = 500

CONTEXT_WINDOW_EXCEEDED_MESSAGE = (
    "Model request failed because the context window was exceeded, even after "
    "compacting conversation history and shortening oversized tool results."
)


class ContextWindowOverflowError(RuntimeError):
    """Raised when a model call still exceeds the context window after recovery."""


def _is_litellm_context_window_error(err: BaseException) -> bool:
    """Check ``isinstance(err, litellm.ContextWindowExceededError)`` without eager import."""
    litellm_exc_mod = sys.modules.get("litellm.exceptions")
    if litellm_exc_mod is not None:
        cls = getattr(litellm_exc_mod, "ContextWindowExceededError", None)
        if isinstance(cls, type) and isinstance(err, cls):
            return True

    litellm_mod = sys.modules.get("litellm")
    if litellm_mod is not None:
        cls = getattr(litellm_mod, "ContextWindowExceededError", None)
        if isinstance(cls, type) and isinstance(err, cls):
            return True

    return False


def _is_openai_context_length_error(err: BaseException) -> bool:
    """Check structured OpenAI ``BadRequestError`` code == ``context_length_exceeded``."""
    openai_mod = sys.modules.get("openai")
    if openai_mod is None:
        return False
    bad_request_cls = getattr(openai_mod, "BadRequestError", None)
    if not (isinstance(bad_request_cls, type) and isinstance(err, bad_request_cls)):
        return False

    code = getattr(err, "code", None)
    if code == "context_length_exceeded":
        return True

    body = getattr(err, "body", None)
    if isinstance(body, Mapping):
        if body.get("code") == "context_length_exceeded":
            return True
        nested = body.get("error")
        if isinstance(nested, Mapping) and nested.get("code") == "context_length_exceeded":
            return True

    return False


def is_context_window_exceeded_error(exc: BaseException) -> bool:
    """Return True if *exc* (or a chained cause/context) is a typed context-overflow error.

    Uses provider exception types and structured API error codes rather than
    matching error message text.
    """
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _is_litellm_context_window_error(current):
            return True
        if _is_openai_context_length_error(current):
            return True
        if any(base.__name__ == "ContextWindowExceededError" for base in type(current).__mro__):
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_dict_message(msg: Any) -> bool:
    return isinstance(msg, Mapping)


def _message_role(msg: Any) -> str:
    if isinstance(msg, SystemMessage):
        return "system"
    if isinstance(msg, HumanMessage):
        return "user"
    if isinstance(msg, AIMessage):
        return "assistant"
    if isinstance(msg, ToolMessage):
        return "tool"
    if isinstance(msg, Mapping):
        return str(msg.get("role") or "").strip().lower()
    msg_type = str(getattr(msg, "type", "") or "").strip().lower()
    if msg_type == "human":
        return "user"
    if msg_type == "ai":
        return "assistant"
    return msg_type


def _is_system_message(msg: Any) -> bool:
    return _message_role(msg) == "system"


def _is_user_message(msg: Any) -> bool:
    return _message_role(msg) == "user"


def _is_tool_message(msg: Any) -> bool:
    return _message_role(msg) == "tool"


def _get_message_content(msg: Any) -> Any:
    if isinstance(msg, Mapping):
        return msg.get("content", "")
    return getattr(msg, "content", "")


def _with_updated_content(msg: Any, new_content: str) -> Any:
    if isinstance(msg, Mapping):
        return {**msg, "content": new_content}
    if hasattr(msg, "model_copy"):
        return msg.model_copy(update={"content": new_content})
    return msg


def _make_compaction_notice(dropped_count: int, *, as_dict: bool) -> Any:
    text = (
        f"[{dropped_count} earlier conversation messages were compacted to recover "
        f"{_COMPACTION_NOTICE_SUFFIX}"
    )
    if as_dict:
        return {"role": "user", "content": text}
    return HumanMessage(content=text)


def _content_text_for_truncation(content: Any) -> Optional[str]:
    if isinstance(content, str):
        return content
    return None


def _is_codeact_tool_output_message(msg: Any) -> bool:
    if not _is_user_message(msg):
        return False
    content = _content_text_for_truncation(_get_message_content(msg))
    if not content:
        return False
    return is_rendered_tool_result(content)


def _is_user_task_candidate(message: Any) -> bool:
    if not _is_user_message(message) or _is_codeact_tool_output_message(message):
        return False
    content = _get_message_content(message)
    return not isinstance(content, str) or (
        content not in ("continue", EMPTY_RESPONSE_CORRECTION)
        and not content.endswith(_COMPACTION_NOTICE_SUFFIX)
    )


def active_user_task_index(messages: Sequence[Any]) -> int | None:
    """Index of the newest user request, skipping tool output and corrective turns."""
    for index in range(len(messages) - 1, -1, -1):
        if _is_user_task_candidate(messages[index]):
            return index
    return None


def _shorten_newest_turn_tool_results(
    messages: list[Any],
    *,
    max_tool_result_chars: int,
    active_task_index: int | None,
) -> tuple[list[Any], bool]:
    """Shorten oversized tool results from the newest turn.

    Handles both native ``ToolMessage`` / ``role="tool"`` runs and CodeAct
    execution/tool output user messages. Returns ``(updated_messages, changed)``.
    """
    if not messages or max_tool_result_chars <= 0:
        return messages, False

    updated = list(messages)
    changed = False

    # 1. Native tool-result run at the newest turn: walk back from the end,
    #    finding the latest contiguous block of ToolMessages (allowing a single
    #    trailing synthetic user instruction if present).
    end_idx = len(updated) - 1
    while end_idx >= 0 and not _is_tool_message(updated[end_idx]):
        # Stop scanning at the current task or an assistant turn.
        if end_idx == active_task_index or _message_role(updated[end_idx]) == "assistant":
            end_idx = -1
            break
        end_idx -= 1

    if end_idx >= 0 and _is_tool_message(updated[end_idx]):
        start_idx = end_idx
        while start_idx > 0 and _is_tool_message(updated[start_idx - 1]):
            start_idx -= 1

        run_indices = list(range(start_idx, end_idx + 1))
        total_turn_cap = max_tool_result_chars * 3
        per_item_cap = max_tool_result_chars
        total_len = sum(
            len(_content_text_for_truncation(_get_message_content(updated[i])) or "") for i in run_indices
        )
        if total_len > total_turn_cap and len(run_indices) > 1:
            per_item_cap = min(per_item_cap, max(_MIN_TOOL_RESULT_CHARS, total_turn_cap // len(run_indices)))

        for idx in run_indices:
            text = _content_text_for_truncation(_get_message_content(updated[idx]))
            if text is not None and len(text) > per_item_cap:
                shortened = truncate_head_tail(text, per_item_cap, label="tool result")
                updated[idx] = _with_updated_content(updated[idx], shortened)
                changed = True
        return updated, changed

    # 2. CodeAct execution / tool output in the newest user message.
    for idx in range(len(updated) - 1, -1, -1):
        if idx == active_task_index or _is_system_message(updated[idx]):
            break
        if _is_codeact_tool_output_message(updated[idx]):
            text = _content_text_for_truncation(_get_message_content(updated[idx]))
            if text is not None and len(text) > max_tool_result_chars:
                shortened = truncate_head_tail(text, max_tool_result_chars, label="tool result")
                updated[idx] = _with_updated_content(updated[idx], shortened)
                changed = True
            break

    return updated, changed


def compact_messages_for_overflow(
    messages: Sequence[Any],
    *,
    max_tool_result_chars: int = DEFAULT_OVERFLOW_TOOL_RESULT_MAX_CHARS,
    keep_recent_messages: int = DEFAULT_OVERFLOW_KEEP_RECENT_MESSAGES,
    history_start: int = 0,
    active_task_index: int | None = None,
    allow_active_task_truncation: bool = False,
) -> list[Any]:
    """Compact conversation history and shorten oversized newest-turn tool results.

    Keeps the system prefix, every user request, and recent tool-call/result
    pairs; older assistant turns and tool output are dropped. ``history_start``
    excludes outbound few-shot examples from the selection. ``active_task_index``
    is the position of the newest user request in the input messages; without it
    the newest user request is found by position.
    """
    if not messages:
        return []

    working = list(messages)
    use_dict_format = any(_is_dict_message(m) for m in working)

    first_non_system = next(
        (i for i, message in enumerate(working) if not _is_system_message(message)), len(working)
    )
    conversation_start = max(first_non_system, history_start)
    if active_task_index is None:
        active_task = active_user_task_index(working[conversation_start:])
        if active_task is not None:
            active_task_index = conversation_start + active_task
    else:
        active_task = active_task_index - conversation_start

    working, shortened_any = _shorten_newest_turn_tool_results(
        working,
        max_tool_result_chars=max_tool_result_chars,
        active_task_index=active_task_index,
    )
    conversation = working[conversation_start:]
    tail_start = max(0, len(conversation) - max(1, keep_recent_messages))

    # Keep each native tool-result run with the assistant turn that owns it.
    while tail_start > 0 and _is_tool_message(conversation[tail_start]):
        tail_start -= 1

    task_indices = [
        i for i in range(tail_start) if i == active_task or _is_user_task_candidate(conversation[i])
    ]
    dropped_count = tail_start - len(task_indices)
    result = working[:first_non_system]
    result.extend(conversation[i] for i in task_indices)
    if dropped_count:
        result.append(_make_compaction_notice(dropped_count, as_dict=use_dict_format))
    result.extend(conversation[tail_start:])

    # Try to shorten other large messages before shortening the active task itself.
    # Only the outgoing retry is allowed to shorten the task.
    if (
        max_tool_result_chars > 0
        and not dropped_count
        and not shortened_any
        and conversation_start == first_non_system
    ):
        trim_candidates = [i for i in range(len(conversation) - 1, -1, -1) if i != active_task]
        if allow_active_task_truncation and active_task is not None:
            trim_candidates.append(active_task)
        for index in trim_candidates:
            text = _content_text_for_truncation(_get_message_content(conversation[index]))
            if text is not None and len(text) > max_tool_result_chars:
                result[first_non_system + index] = _with_updated_content(
                    conversation[index],
                    truncate_head_tail(text, max_tool_result_chars, label="message"),
                )
                break

    return result


def invoke_with_overflow_recovery(
    model: Any,
    messages: Sequence[Any],
    *,
    config: Optional[dict[str, Any]] = None,
    invoke_fn: Optional[Callable[[list[Any]], Any]] = None,
    max_tool_result_chars: int = DEFAULT_OVERFLOW_TOOL_RESULT_MAX_CHARS,
    keep_recent_messages: int = DEFAULT_OVERFLOW_KEEP_RECENT_MESSAGES,
    history_start: int = 0,
    active_task_index: int | None = None,
) -> tuple[Any, list[Any], bool]:
    """Synchronously invoke *model* with single-pass context-overflow recovery.

    Returns ``(response, effective_messages, recovered)``.
    If the retry still hits a context-window overflow error, raises
    :class:`ContextWindowOverflowError`.
    """
    msg_list = list(messages)

    def _call(payload: list[Any]) -> Any:
        if invoke_fn is not None:
            return invoke_fn(payload)
        if config is not None:
            return model.invoke(payload, config=config)
        return model.invoke(payload)

    try:
        return _call(msg_list), msg_list, False
    except Exception as exc:
        if not is_context_window_exceeded_error(exc):
            raise
        logger.warning(
            "Context window exceeded on sync model call ({}); compacting history and retrying once",
            type(exc).__name__,
        )

    compacted = compact_messages_for_overflow(
        msg_list,
        max_tool_result_chars=max_tool_result_chars,
        keep_recent_messages=keep_recent_messages,
        history_start=history_start,
        active_task_index=active_task_index,
        allow_active_task_truncation=True,
    )
    try:
        return _call(compacted), compacted, True
    except Exception as retry_exc:
        if is_context_window_exceeded_error(retry_exc):
            raise ContextWindowOverflowError(CONTEXT_WINDOW_EXCEEDED_MESSAGE) from retry_exc
        raise


async def ainvoke_with_overflow_recovery(
    model: Any,
    messages: Sequence[Any],
    *,
    config: Optional[dict[str, Any]] = None,
    ainvoke_fn: Optional[Callable[[list[Any]], Awaitable[Any]]] = None,
    max_tool_result_chars: int = DEFAULT_OVERFLOW_TOOL_RESULT_MAX_CHARS,
    keep_recent_messages: int = DEFAULT_OVERFLOW_KEEP_RECENT_MESSAGES,
    history_start: int = 0,
    active_task_index: int | None = None,
) -> tuple[Any, list[Any], bool]:
    """Asynchronously invoke *model* with single-pass context-overflow recovery.

    Returns ``(response, effective_messages, recovered)``.
    If the retry still hits a context-window overflow error, raises
    :class:`ContextWindowOverflowError`.
    """
    msg_list = list(messages)

    async def _call(payload: list[Any]) -> Any:
        if ainvoke_fn is not None:
            return await ainvoke_fn(payload)
        if config is not None:
            return await model.ainvoke(payload, config=config)
        return await model.ainvoke(payload)

    try:
        return await _call(msg_list), msg_list, False
    except Exception as exc:
        if not is_context_window_exceeded_error(exc):
            raise
        logger.warning(
            "Context window exceeded on async model call ({}); compacting history and retrying once",
            type(exc).__name__,
        )

    compacted = compact_messages_for_overflow(
        msg_list,
        max_tool_result_chars=max_tool_result_chars,
        keep_recent_messages=keep_recent_messages,
        history_start=history_start,
        active_task_index=active_task_index,
        allow_active_task_truncation=True,
    )
    try:
        return await _call(compacted), compacted, True
    except Exception as retry_exc:
        if is_context_window_exceeded_error(retry_exc):
            raise ContextWindowOverflowError(CONTEXT_WINDOW_EXCEEDED_MESSAGE) from retry_exc
        raise
