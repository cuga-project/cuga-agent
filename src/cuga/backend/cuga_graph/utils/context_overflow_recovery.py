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

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import EXECUTION_OUTPUT_PREFIX
from cuga.backend.cuga_graph.utils.context_management_utils import truncate_head_tail

DEFAULT_OVERFLOW_TOOL_RESULT_MAX_CHARS = 4000
DEFAULT_OVERFLOW_KEEP_RECENT_MESSAGES = 4
_TOOL_RESULT_TEXT_PREFIX = "Tool result ("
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
        f"from a context-window overflow.]"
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
    return content.startswith(EXECUTION_OUTPUT_PREFIX) or content.startswith(_TOOL_RESULT_TEXT_PREFIX)


def _shorten_newest_turn_tool_results(
    messages: list[Any],
    *,
    max_tool_result_chars: int,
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
        # Stop scanning if we cross an assistant turn before finding tool results
        if _message_role(updated[end_idx]) == "assistant":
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
        if _is_system_message(updated[idx]):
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
) -> list[Any]:
    """Compact conversation history and shorten oversized newest-turn tool results.

    Preserves leading system messages, the first user message (task goal), and
    the newest turn (without orphaning ``ToolMessage``s from their owning
    assistant ``tool_calls`` turn). Works for both LangChain ``BaseMessage``
    lists and OpenAI-style ``dict`` message lists.
    """
    if not messages:
        return []

    working = list(messages)
    use_dict_format = any(_is_dict_message(m) for m in working)

    # Step 1: Shorten oversized tool results from the newest turn.
    working, shortened_any = _shorten_newest_turn_tool_results(
        working,
        max_tool_result_chars=max_tool_result_chars,
    )

    # Step 2: Compact older history while preserving system prefix, first user
    # message, and the newest `keep_recent_messages` messages.
    first_non_system = 0
    while first_non_system < len(working) and _is_system_message(working[first_non_system]):
        first_non_system += 1

    system_prefix = working[:first_non_system]
    conversation = working[first_non_system:]

    if not conversation:
        return working

    keep_n = max(1, keep_recent_messages)
    tail_start = max(0, len(conversation) - keep_n)

    # Never split a ToolMessage run away from its preceding assistant tool_calls turn.
    while tail_start > 0 and _is_tool_message(conversation[tail_start]):
        tail_start -= 1

    first_user_idx = next((i for i, m in enumerate(conversation) if _is_user_message(m)), None)

    compacted_conversation: list[Any]
    dropped_count = 0

    if first_user_idx is not None and first_user_idx < tail_start:
        dropped_count = tail_start - (first_user_idx + 1)
        if dropped_count > 0:
            compacted_conversation = [
                conversation[first_user_idx],
                _make_compaction_notice(dropped_count, as_dict=use_dict_format),
                *conversation[tail_start:],
            ]
        else:
            compacted_conversation = list(conversation)
    elif tail_start > 0:
        dropped_count = tail_start
        compacted_conversation = [
            _make_compaction_notice(dropped_count, as_dict=use_dict_format),
            *conversation[tail_start:],
        ]
    else:
        compacted_conversation = list(conversation)

    result = system_prefix + compacted_conversation

    # Last-resort guard: if nothing was dropped and no tool result was shortened,
    # shorten the newest non-system message if it exceeds the limit so the retry
    # sends a strictly smaller payload.
    if dropped_count == 0 and not shortened_any and result:
        for idx in range(len(result) - 1, first_non_system - 1, -1):
            text = _content_text_for_truncation(_get_message_content(result[idx]))
            if text is not None and len(text) > max_tool_result_chars:
                result[idx] = _with_updated_content(
                    result[idx],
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
        )
        try:
            return await _call(compacted), compacted, True
        except Exception as retry_exc:
            if is_context_window_exceeded_error(retry_exc):
                raise ContextWindowOverflowError(CONTEXT_WINDOW_EXCEEDED_MESSAGE) from retry_exc
            raise
