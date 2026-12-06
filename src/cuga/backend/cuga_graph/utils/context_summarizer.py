"""
Context summarization manager for conversation history.

This module provides intelligent context summarization using LangChain's
SummarizationMiddleware to compress older messages while preserving recent context.
"""

import contextvars
import time
import traceback
from typing import List, Optional, Tuple, Dict, Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain.agents.middleware import SummarizationMiddleware
from loguru import logger

from cuga.config import settings
from cuga.backend.cuga_graph.utils.token_counter import (
    TokenCounter,
    ensure_model_context_profile,
    resolve_model_identifier,
)
from cuga.backend.cuga_graph.utils.message_utils import (
    ACTIVE_USER_REQUEST,
    convert_to_proper_message_type,
)
from cuga.backend.llm.finish_reason import extract_finish_reason, is_length_finish_reason

PRESERVED_TOOL_NAMES = frozenset({"load_skill", "get_agent_result"})
DEFAULT_PRESERVED_RESULTS_MAX_CHARS = 24000
_MAX_SUMMARY_MESSAGE_CHARS = 100000

SUMMARY_REFERENCE_HEADER = (
    "[Reference summary of earlier conversation — background context only; follow the current user request.]"
)
_LANGCHAIN_SUMMARY_PREFIX = "Here is a summary of the conversation to date:"
_PLACEHOLDER_SUMMARIES = frozenset(
    {
        "Previous conversation was too long to summarize.",
        "No previous conversation history.",
    }
)
_REFETCH_NOTE_PREFIX = "[Earlier "
_AGENT_RESULT_EXCERPT_PREFIX = "[Earlier get_agent_result output was shortened during summarization"
_AGENT_RESULT_EXCERPT_MAX_CHARS = 256
_AGENT_RESULT_EXCERPT_TOTAL_CHARS = 2048

# Per-async-task slot populated by _SummaryResponseRecorder when the underlying
# LangChain SummarizationMiddleware invokes its summary model.
_last_summary_finish_reason: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_last_summary_finish_reason", default=None
)


class _SummaryResponseRecorder:
    """Thin proxy around a summary Runnable that captures finish_reason per call."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        response = self._inner.invoke(*args, **kwargs)
        _last_summary_finish_reason.set(extract_finish_reason(response))
        return response

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        response = await self._inner.ainvoke(*args, **kwargs)
        _last_summary_finish_reason.set(extract_finish_reason(response))
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _resolve_trim_tokens(config: Any) -> Optional[int]:
    """Return configured trim_tokens_to_summarize as positive int, or None (no cut)."""
    raw = getattr(config, "trim_tokens_to_summarize", None)
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _resolve_preserved_results_max_chars(config: Any) -> int:
    """Return configured character cap for verbatim preserved tool results."""
    raw = getattr(config, "preserved_results_max_chars", None)
    if raw is None or raw == "" or isinstance(raw, bool):
        return DEFAULT_PRESERVED_RESULTS_MAX_CHARS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_PRESERVED_RESULTS_MAX_CHARS
    return value if value >= 0 else DEFAULT_PRESERVED_RESULTS_MAX_CHARS


def _build_refetch_note(tool_name: str, args: Any) -> str:
    """Short note replacing an evicted preserved tool result so the agent can re-fetch it."""
    arg_map = args if isinstance(args, dict) else {}
    if tool_name == "load_skill":
        skill_name = arg_map.get("skill_name") or arg_map.get("name")
        if skill_name:
            return (
                f"{_REFETCH_NOTE_PREFIX}load_skill({skill_name!r}) result omitted to fit context cap. "
                "Call load_skill again if you still need it.]"
            )
        return (
            f"{_REFETCH_NOTE_PREFIX}load_skill result omitted to fit context cap. "
            "Call load_skill again with the same arguments if you still need it.]"
        )
    return (
        f"{_REFETCH_NOTE_PREFIX}{tool_name} result omitted to fit context cap. "
        f"Call {tool_name} again if you still need it.]"
    )


# Optional imports for middleware invocation (may not be available in all LangChain versions)
try:
    from langchain.agents.middleware.types import AgentState as LangChainAgentState
    from langgraph.runtime import Runtime

    LANGCHAIN_MIDDLEWARE_AVAILABLE = True
except ImportError:
    LANGCHAIN_MIDDLEWARE_AVAILABLE = False
    LangChainAgentState = None
    Runtime = None


class ContextSummarizer:
    """
    Manages context summarization for conversation history

    This is a wrapper around LangChain's SummarizationMiddleware that provides:
    - Configuration from settings.toml
    - Metrics tracking for demo mode
    - Simplified API for AgentState
    """

    def __init__(
        self,
        model: Any,  # BaseChatModel
        model_name: str = "gpt-4",
        tracker: Optional[Any] = None,  # ActivityTracker (passed to TokenCounter)
    ):
        """
        Initialize context summarizer.

        Args:
            model: LangChain BaseChatModel instance for generating summaries
            model_name: Model name for token counting
            tracker: Optional ActivityTracker instance (passed to TokenCounter for usage tracking)
        """
        self.model = model
        self.model_name = model_name
        self.config = settings.context_summarization
        self.token_counter = TokenCounter(model=model, model_name=model_name, tracker=tracker)

        # Initialize LangChain middleware if enabled
        self.middleware: Optional[SummarizationMiddleware] = None
        if self.config.enabled:
            self._init_middleware()

    def _init_middleware(self):
        """Initialize the LangChain SummarizationMiddleware."""
        try:
            self._setup_model_profile()
            trigger = self._build_trigger_config()
            keep_config = ("messages", self.config.keep_last_n_messages)
            kwargs = self._build_middleware_kwargs(trigger, keep_config)

            self.middleware = SummarizationMiddleware(**kwargs)
            if isinstance(SummarizationMiddleware, type) and isinstance(
                self.middleware, SummarizationMiddleware
            ):
                summary_model = getattr(self.middleware, "_summary_model", None)
                if summary_model is not None:
                    self.middleware._summary_model = _SummaryResponseRecorder(summary_model)

            logger.info(
                f"Context summarization initialized: trigger={trigger}, "
                f"keep={keep_config}, model={self.model_name}"
            )
        except Exception as e:
            logger.error(f"Failed to initialize SummarizationMiddleware: {e}")
            self.middleware = None

    def _setup_model_profile(self):
        """Setup model profile with correct context window for the resolved model."""
        resolved_name = resolve_model_identifier(self.model, fallback_name=self.model_name)
        try:
            context_size = ensure_model_context_profile(self.model, resolved_name)
            logger.info(f"Set model profile: max_input_tokens={context_size} for {resolved_name}")
            if not hasattr(self.model, 'profile'):
                logger.error("Failed to set model.profile - attribute doesn't exist after assignment")
        except Exception as e:
            logger.error(f"Failed to set model.profile: {e}")

    def _build_trigger_config(self):
        """Build trigger configuration from config settings.

        Returns:
            Trigger configuration as tuple or list of tuples.
        """
        trigger_config = []

        if hasattr(self.config, 'trigger_fraction') and self.config.trigger_fraction:
            trigger_config.append(("fraction", self.config.trigger_fraction))
        if hasattr(self.config, 'trigger_tokens') and self.config.trigger_tokens:
            trigger_config.append(("tokens", self.config.trigger_tokens))
        if hasattr(self.config, 'trigger_messages') and self.config.trigger_messages:
            trigger_config.append(("messages", self.config.trigger_messages))

        # Return single trigger, list of triggers, or default
        if len(trigger_config) == 1:
            return trigger_config[0]
        elif len(trigger_config) > 1:
            return trigger_config
        else:
            logger.warning("No trigger conditions specified, defaulting to 75% fraction")
            return ("fraction", 0.75)

    def _build_middleware_kwargs(self, trigger, keep_config):
        """Build kwargs dict for SummarizationMiddleware initialization.

        Args:
            trigger: Trigger configuration (from config, but we override it)
            keep_config: Keep configuration tuple

        Returns:
            Dict of kwargs for middleware initialization.
        """
        # IMPORTANT: We do our own trigger checking in should_summarize() which includes
        # tools, system prompt, and overhead. The middleware only counts message tokens.
        # So we pass a very low trigger (1 token) to ensure the middleware always summarizes
        # when we call it (after our trigger check passes).
        middleware_trigger = ("tokens", 1)

        kwargs = {
            "model": self.model,
            "trigger": middleware_trigger,  # Use low trigger, we check ourselves
            "keep": keep_config,
            "token_counter": self.token_counter.token_counter,
            "trim_tokens_to_summarize": _resolve_trim_tokens(self.config),
        }

        # Add custom prompt if provided
        if hasattr(self.config, 'custom_summary_prompt') and self.config.custom_summary_prompt:
            kwargs["summary_prompt"] = self.config.custom_summary_prompt

        return kwargs

    def should_summarize(
        self,
        messages: List[BaseMessage],
        tools: Optional[List[Any]] = None,
        system_prompt: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Check if summarization should be triggered.

        Args:
            messages: List of messages to check
            tools: Optional list of tools that will be sent with messages
            system_prompt: Optional system prompt that will be sent with messages

        Returns:
            Tuple of (should_summarize, metrics_dict)
        """
        if not self.config.enabled or not messages or not self.middleware:
            return False, {}

        # Get current metrics (including tools and prompt for accurate context usage)
        metrics = self._calculate_metrics(messages, tools, system_prompt)

        # Check trigger conditions
        should_trigger, trigger_reason = self._check_trigger_conditions(messages, metrics)

        # Only log when summarization is actually triggered
        if should_trigger:
            logger.info(
                f"📊 Context summarization triggered: {metrics['message_count']} messages, "
                f"{metrics.get('total_token_count', 0)} total tokens "
                f"({metrics['usage_percentage']:.1f}% usage), "
                f"reason: {trigger_reason}"
            )

        if trigger_reason:
            metrics["trigger_reason"] = trigger_reason

        return should_trigger, metrics

    def _calculate_metrics(
        self,
        messages: List[BaseMessage],
        tools: Optional[List[Any]] = None,
        system_prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Calculate current context usage metrics.

        Args:
            messages: List of messages to analyze
            tools: Optional list of tools for accurate token counting
            system_prompt: Optional system prompt for accurate token counting

        Returns:
            Dict containing token_count, context_size, usage_percentage, message_count
        """
        # Count only messages for the metrics (what we'll summarize)
        message_token_count = self.token_counter.count_message_tokens(messages)

        # Count total context including tools and prompt (for accurate trigger calculation)
        total_token_count = self.token_counter.count_total_context_tokens(messages, tools, system_prompt)

        context_size = self.token_counter.get_model_context_size(self.model)

        # Use total tokens for usage percentage (this is what matters for context limits)
        usage_percentage = (total_token_count / context_size) * 100

        metrics = {
            "token_count": message_token_count,  # Messages only (for metrics display)
            "total_token_count": total_token_count,  # Including tools/prompt (for triggering)
            "context_size": context_size,
            "usage_percentage": usage_percentage,  # Based on total tokens
            "message_count": len(messages),
        }

        return metrics

    def _check_trigger_conditions(
        self, messages: List[BaseMessage], metrics: Dict[str, Any]
    ) -> Tuple[bool, Optional[str]]:
        """Check if any trigger condition is met.

        Args:
            messages: List of messages to check
            metrics: Pre-calculated metrics dict

        Returns:
            Tuple of (should_trigger, trigger_reason)
        """
        # Check fraction trigger
        if hasattr(self.config, 'trigger_fraction') and self.config.trigger_fraction:
            threshold = self.config.trigger_fraction * 100
            if metrics["usage_percentage"] >= threshold:
                return True, f"fraction ({metrics['usage_percentage']:.1f}% >= {threshold}%)"

        # Check token count trigger
        # Use total_token_count (includes tools, prompt, overhead) not just message tokens
        # This ensures we trigger based on actual context usage, not just message content
        if hasattr(self.config, 'trigger_tokens') and self.config.trigger_tokens:
            total_tokens = metrics.get("total_token_count", metrics["token_count"])
            if total_tokens >= self.config.trigger_tokens:
                return True, f"tokens ({total_tokens} >= {self.config.trigger_tokens})"

        # Check message count trigger
        if hasattr(self.config, 'trigger_messages') and self.config.trigger_messages:
            messages_since_summary = self._count_messages_since_last_summary(messages)
            if messages_since_summary >= self.config.trigger_messages:
                return (
                    True,
                    f"messages ({messages_since_summary} since last summary >= {self.config.trigger_messages})",
                )

        return False, None

    def _count_messages_since_last_summary(self, messages: List[BaseMessage]) -> int:
        """Count messages after the last summary message.

        This prevents re-triggering immediately after summarization.

        Args:
            messages: List of messages to analyze

        Returns:
            Number of messages since last summary (or total if no summary found)
        """
        last_summary_idx = -1
        for i, msg in enumerate(messages):
            if self._is_summary_message(msg):
                last_summary_idx = i

        # Count messages after the last summary (or all if no summary found)
        return len(messages) - (last_summary_idx + 1) if last_summary_idx >= 0 else len(messages)

    async def summarize_messages(
        self, messages: List[BaseMessage]
    ) -> Tuple[List[BaseMessage], Dict[str, Any]]:
        """
        Summarize older messages while keeping recent ones.

        This method uses LangChain's SummarizationMiddleware to perform the actual
        summarization, then tracks metrics for monitoring and demo mode display.

        Args:
            messages: List of messages to potentially summarize

        Returns:
            Tuple of (summarized_messages, summary_metrics)
        """
        if not self.config.enabled or not messages or not self.middleware:
            return messages, {"skipped": "summarization disabled or no messages"}

        # Check if we have enough messages to summarize
        keep_n = self.config.keep_last_n_messages
        if len(messages) <= keep_n:
            return messages, {"skipped": "not enough messages to summarize"}

        # Get metrics before summarization (only after confirming summarization will proceed)
        before_metrics = {
            "message_count": len(messages),
            "token_count": self.token_counter.count_message_tokens(messages),
        }

        request_index = self._active_request_index(messages)
        try:
            typed_messages = self._convert_messages_to_typed(messages)
            finish_token = _last_summary_finish_reason.set(None)
            try:
                result = await self._invoke_middleware(typed_messages, messages, keep_n)
                summary_finish_reason = _last_summary_finish_reason.get()
            finally:
                _last_summary_finish_reason.reset(finish_token)

            if result is None:
                return messages, {"skipped": "middleware decided not to summarize"}

            raw_new_messages = self._extract_new_messages(result, messages, keep_n)
            active_request = None
            if request_index is not None:
                request = convert_to_proper_message_type(messages[request_index])
                if isinstance(request.content, str) and len(request.content) > _MAX_SUMMARY_MESSAGE_CHARS:
                    request = typed_messages[request_index]
                active_request = (request_index, request)
            new_messages, post_meta = self._assemble_summarized_messages(
                typed_messages=typed_messages,
                raw_new_messages=raw_new_messages,
                active_request=active_request,
                summary_finish_reason=summary_finish_reason,
                keep_n=keep_n,
            )
            summary_metrics = self._calculate_summary_metrics(before_metrics, new_messages, messages, keep_n)
            summary_metrics.update(post_meta)

            return new_messages, summary_metrics

        except Exception as e:
            # Hard truncation is the maximal state-loss mode (dropped IDs, variables,
            # partial results) — signal it loudly with counts, and return metrics rich
            # enough for the tracker/eval analysis to find affected tasks (issue #563).
            # keep_n <= 0 must keep nothing: messages[-0:] would return the WHOLE list.
            keep_start = max(0, len(messages) - keep_n)
            kept_messages = messages[keep_start:]
            if request_index is not None and request_index < keep_start:
                kept_messages = [messages[request_index], *kept_messages]
            dropped = len(messages) - len(kept_messages)
            logger.exception(f"Failed to summarize messages: {e}")
            logger.error(
                f"🚨 Context summarization FAILED — hard truncation applied: dropped {dropped} "
                f"of {before_metrics['message_count']} messages (~{before_metrics['token_count']} "
                f"tokens before), kept last {len(kept_messages)} only. State loss is likely."
            )
            return kept_messages, {
                "error": str(e),
                "fallback": "kept recent messages and the active user request",
                "hard_truncation": True,
                "messages_dropped": dropped,
                "messages_kept": len(kept_messages),
                "message_count_before": before_metrics["message_count"],
                "token_count_before": before_metrics["token_count"],
            }

    def _sanitize_content(self, content: Any) -> str:
        """
        Sanitize message content before processing.

        Args:
            content: Raw message content

        Returns:
            Sanitized content string
        """
        # Convert to string if not already
        if not isinstance(content, str):
            content = str(content)

        # Enforce maximum length (100k characters to prevent memory issues)
        if len(content) > _MAX_SUMMARY_MESSAGE_CHARS:
            logger.warning(
                f"Message content exceeds max length ({len(content)} > {_MAX_SUMMARY_MESSAGE_CHARS}), truncating"
            )
            content = content[:_MAX_SUMMARY_MESSAGE_CHARS]

        # Basic validation - preserve exact empty strings (e.g., for tool calls),
        # but replace whitespace-only or None-like content with placeholder
        stripped_content = content.strip()
        if stripped_content:
            content = stripped_content
        elif content != "":
            content = "[empty message]"

        return content

    def _convert_messages_to_typed(self, messages: List[BaseMessage]) -> List[BaseMessage]:
        """
        Convert generic BaseMessage objects to proper typed messages.

        LangChain's middleware requires specific message types (HumanMessage, AIMessage, etc.)

        Args:
            messages: List of messages to convert

        Returns:
            List of typed messages
        """
        typed_messages = []
        for msg in messages:
            # Convert to proper type using shared utility
            converted_msg = convert_to_proper_message_type(msg)
            # Sanitize content before adding to list
            sanitized_content = self._sanitize_content(converted_msg.content)
            # Preserve all existing fields/tool metadata while only normalizing content.
            if hasattr(converted_msg, "model_copy"):
                typed_messages.append(converted_msg.model_copy(update={"content": sanitized_content}))
            else:
                typed_messages.append(converted_msg.copy(update={"content": sanitized_content}))
        return typed_messages

    async def _invoke_middleware(
        self, typed_messages: List[BaseMessage], original_messages: List[BaseMessage], keep_n: int
    ) -> Optional[Dict[str, Any]]:
        """
        Invoke LangChain's SummarizationMiddleware to perform summarization.

        NOTE: This uses LangChain internal APIs (AgentState, Runtime) which may change
        in future versions. Integration tests should catch breaking changes.

        LangChain >=1.4.6 retries summary-model failures, then raises on exhaustion.
        The wrapper below propagates a RuntimeError into summarize_messages, which
        retains the last N messages and reports hard_truncation. Earlier versions
        returned an "Error generating summary" placeholder as a successful summary;
        the first-party MCP migration intentionally adopts the honest failure metrics.

        Args:
            typed_messages: List of typed messages for middleware
            original_messages: Original message list for fallback
            keep_n: Number of recent messages to keep

        Returns:
            Middleware result dict or None if no summarization needed
        """
        if not LANGCHAIN_MIDDLEWARE_AVAILABLE:
            raise ImportError(
                "LangChain middleware types not available. "
                "This may be due to an incompatible LangChain version. "
                "Please ensure langchain and langgraph are properly installed."
            )

        if not self.middleware:
            raise RuntimeError("Middleware not initialized")

        try:
            state = LangChainAgentState(messages=typed_messages)  # type: ignore
            runtime = Runtime()  # type: ignore
            # Check if middleware has async method, otherwise use sync
            if hasattr(self.middleware, 'abefore_model'):
                return await self.middleware.abefore_model(state, runtime)
            else:
                # Fallback to sync method if async not available
                return self.middleware.before_model(state, runtime)
        except ImportError as e:
            logger.error(f"Import error during middleware invocation: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise RuntimeError(f"middleware_invocation_failed: Missing required imports - {str(e)}") from e
        except ValueError as e:
            logger.error(f"Value error during middleware invocation: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise RuntimeError(f"middleware_invocation_failed: Invalid value - {str(e)}") from e
        except AttributeError as e:
            logger.error(f"Attribute error during middleware invocation: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise RuntimeError(f"middleware_invocation_failed: Missing attribute - {str(e)}") from e
        except Exception as e:
            logger.error(f"Unexpected error during middleware invocation: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            logger.error("Falling back to keeping recent messages")
            raise RuntimeError(f"middleware_invocation_failed: {str(e)}") from e

    def _extract_new_messages(
        self, result: Dict[str, Any], original_messages: List[BaseMessage], keep_n: int
    ) -> List[BaseMessage]:
        """
        Extract new messages from middleware result.

        The middleware returns RemoveMessage + new summary + preserved messages.

        Args:
            result: Middleware result dict
            original_messages: Original message list for fallback
            keep_n: Number of recent messages to keep

        Returns:
            List of new messages after summarization
        """
        new_messages = []
        for msg in result.get("messages", []):
            if hasattr(msg, '__class__') and msg.__class__.__name__ == 'RemoveMessage':
                continue
            new_messages.append(msg)

        if not new_messages:
            logger.warning("Middleware returned no messages, using fallback")
            return original_messages[-keep_n:]

        return new_messages

    def _assemble_summarized_messages(
        self,
        *,
        typed_messages: List[BaseMessage],
        raw_new_messages: List[BaseMessage],
        active_request: Optional[Tuple[int, BaseMessage]],
        summary_finish_reason: Optional[str],
        keep_n: int,
    ) -> Tuple[List[BaseMessage], Dict[str, Any]]:
        """Rebuild the post-summarization transcript with verbatim anchors and validated summary.

        Preserves from the summarized prefix:
        - The active user request, verbatim.
        - Every ``load_skill`` and ``get_agent_result`` call/result pair, capped by
          ``preserved_results_max_chars``. Older results become a skill re-fetch note
          or a bounded excerpt of the consumed sub-agent result.

        Discards the generated summary when it is empty, a placeholder, or cut off
        (``finish_reason`` indicates the output token limit was hit). Valid summaries
        are framed as background reference material.
        """
        summary_msg: Optional[BaseMessage] = None
        recent_messages: List[BaseMessage] = list(raw_new_messages)
        if recent_messages and self._is_summary_message(recent_messages[0]):
            summary_msg = recent_messages[0]
            recent_messages = recent_messages[1:]

        prefix_end = max(0, len(typed_messages) - len(recent_messages))
        prefix_messages = typed_messages[:prefix_end]

        reframed_summary, discard_reason = self._validate_and_reframe_summary(
            summary_msg, summary_finish_reason
        )
        if discard_reason:
            logger.warning(
                "Context summarization produced an unusable summary ({}); discarding summary text",
                discard_reason,
            )

        request_from_prefix = None
        if active_request is not None:
            request_index, request_message = active_request
            if request_index < prefix_end:
                request_from_prefix = request_message
            else:
                recent_messages[request_index - prefix_end] = request_message

        max_chars = _resolve_preserved_results_max_chars(self.config)
        preserved_tool_msgs = self._extract_preserved_tool_messages(prefix_messages, max_chars=max_chars)

        assembled: List[BaseMessage] = []
        if request_from_prefix is not None:
            assembled.append(request_from_prefix)
        if reframed_summary is not None:
            assembled.append(reframed_summary)
        assembled.extend(preserved_tool_msgs)
        assembled.extend(recent_messages)

        if not assembled:
            assembled = typed_messages[-keep_n:] if keep_n > 0 else []

        post_meta: Dict[str, Any] = {
            "summary_discarded": bool(discard_reason),
            "preserved_verbatim_count": (1 if request_from_prefix is not None else 0)
            + len(preserved_tool_msgs),
        }
        if discard_reason:
            post_meta["summary_discard_reason"] = discard_reason

        return assembled, post_meta

    @staticmethod
    def _extract_summary_body(content: str) -> str:
        """Strip LangChain's boilerplate header from a summary message."""
        text = content.strip()
        if text.lower().startswith(_LANGCHAIN_SUMMARY_PREFIX.lower()):
            text = text[len(_LANGCHAIN_SUMMARY_PREFIX) :].strip()
        return text

    @classmethod
    def _validate_and_reframe_summary(
        cls,
        summary_msg: Optional[BaseMessage],
        finish_reason: Optional[str],
    ) -> Tuple[Optional[HumanMessage], Optional[str]]:
        """Validate the middleware summary and frame it as reference material, or discard it."""
        if summary_msg is None:
            return None, None
        if is_length_finish_reason(finish_reason):
            return None, f"cut off (finish_reason={finish_reason})"
        body = cls._extract_summary_body(str(getattr(summary_msg, "content", "") or ""))
        if not body:
            return None, "empty summary"
        if body in _PLACEHOLDER_SUMMARIES:
            return None, f"placeholder summary ({body})"
        reframed = HumanMessage(
            content=f"{SUMMARY_REFERENCE_HEADER}\n\n{body}",
            additional_kwargs={"lc_source": "summarization"},
        )
        return reframed, None

    @classmethod
    def _active_request_index(cls, messages: List[BaseMessage]) -> Optional[int]:
        """Find the task boundary, with a fallback for older unmarked message histories."""
        from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
            EMPTY_RESPONSE_CORRECTION,
            EXECUTION_OUTPUT_PREFIX,
        )

        fallback = None
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.type not in {"human", "HumanMessage", "user"} or not str(msg.content).strip():
                continue
            if msg.additional_kwargs.get(ACTIVE_USER_REQUEST):
                return i
            if fallback is None and not cls._is_summary_message(msg):
                if not str(msg.content).startswith((EMPTY_RESPONSE_CORRECTION, EXECUTION_OUTPUT_PREFIX)):
                    fallback = i
        return fallback

    @staticmethod
    def _extract_preserved_tool_messages(
        prefix_messages: List[BaseMessage], *, max_chars: int
    ) -> List[BaseMessage]:
        """Extract verbatim ``load_skill`` / ``get_agent_result`` call+result pairs from prefix.

        Only keeps calls that have a matching ``ToolMessage`` in *prefix_messages*, and
        filters mixed ``AIMessage.tool_calls`` down to the kept calls so every ``tool_call_id``
        remains paired. Enforces *max_chars* across kept tool results from newest to oldest,
        storing a bounded excerpt for consumed agent results and a re-fetch note
        for skills when over the cap.
        """
        tool_msgs_by_id: Dict[str, ToolMessage] = {}
        for msg in prefix_messages:
            if isinstance(msg, ToolMessage) and getattr(msg, "tool_call_id", None):
                tool_msgs_by_id[msg.tool_call_id] = msg

        # Collect chronological (AIMessage, [(call_dict, ToolMessage), ...]) groups.
        groups: List[Tuple[AIMessage, List[Tuple[Dict[str, Any], ToolMessage]]]] = []
        for msg in prefix_messages:
            if not isinstance(msg, AIMessage) or not getattr(msg, "tool_calls", None):
                continue
            matched_calls: List[Dict[str, Any]] = []
            matched_pairs: List[Tuple[Dict[str, Any], ToolMessage]] = []
            for call in msg.tool_calls:
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "")
                call_id = str(call.get("id") or "")
                if name in PRESERVED_TOOL_NAMES and call_id and call_id in tool_msgs_by_id:
                    matched_calls.append(call)
                    matched_pairs.append((call, tool_msgs_by_id[call_id]))
            if matched_pairs:
                ai_copy = msg.model_copy(
                    update={"content": "", "tool_calls": matched_calls, "invalid_tool_calls": []}
                )
                groups.append((ai_copy, matched_pairs))

        if not groups:
            return []

        # Keep the newest results verbatim, then reserve a separate bounded
        # excerpt budget for results that cannot be retrieved again.
        used_chars = 0
        excerpt_chars = _AGENT_RESULT_EXCERPT_TOTAL_CHARS
        updated_tool_msgs: Dict[str, ToolMessage] = {}
        for _, pairs in reversed(groups):
            for call, tmsg in reversed(pairs):
                content_str = str(tmsg.content or "")
                tool_name = str(call.get("name") or tmsg.name or "")
                if tool_name == "get_agent_result":
                    if content_str.startswith(_AGENT_RESULT_EXCERPT_PREFIX):
                        _, _, excerpt = content_str.partition("\n")
                        excerpt = excerpt[:excerpt_chars]
                    elif content_str.startswith("[Earlier get_agent_result"):
                        # Older checkpoints may already contain a re-fetch note
                        # for an output that was discarded by a prior summary.
                        excerpt = ""
                    elif used_chars + len(content_str) <= max_chars:
                        used_chars += len(content_str)
                        updated_tool_msgs[tmsg.tool_call_id] = tmsg
                        continue
                    else:
                        excerpt = content_str[: min(_AGENT_RESULT_EXCERPT_MAX_CHARS, excerpt_chars)]
                    excerpt_chars -= len(excerpt)
                    note = f"{_AGENT_RESULT_EXCERPT_PREFIX}; the result was already collected.]"
                    if excerpt:
                        note = f"{note}\n{excerpt}"
                    updated_tool_msgs[tmsg.tool_call_id] = tmsg.model_copy(update={"content": note})
                elif (
                    content_str.startswith(_REFETCH_NOTE_PREFIX) or used_chars + len(content_str) <= max_chars
                ):
                    if not content_str.startswith(_REFETCH_NOTE_PREFIX):
                        used_chars += len(content_str)
                    updated_tool_msgs[tmsg.tool_call_id] = tmsg
                else:
                    note = _build_refetch_note(tool_name, call.get("args"))
                    updated_tool_msgs[tmsg.tool_call_id] = tmsg.model_copy(update={"content": note})

        out: List[BaseMessage] = []
        for ai_copy, pairs in groups:
            out.append(ai_copy)
            for _, tmsg in pairs:
                out.append(updated_tool_msgs[tmsg.tool_call_id])
        return out

    def _calculate_summary_metrics(
        self,
        before_metrics: Dict[str, Any],
        new_messages: List[BaseMessage],
        original_messages: List[BaseMessage],
        keep_n: int,
    ) -> Dict[str, Any]:
        """
        Calculate and log summarization metrics.

        Args:
            before_metrics: Metrics before summarization
            new_messages: Messages after summarization
            original_messages: Original message list
            keep_n: Number of recent messages kept

        Returns:
            Dictionary containing summarization metrics
        """
        after_metrics = {
            "message_count": len(new_messages),
            "token_count": self.token_counter.count_message_tokens(new_messages),
        }

        summary_metrics = {
            "before": before_metrics,
            "after": after_metrics,
            "messages_summarized": len(original_messages) - keep_n,
            "messages_kept": keep_n,
            "tokens_saved": before_metrics["token_count"] - after_metrics["token_count"],
            "compression_ratio": after_metrics["token_count"] / before_metrics["token_count"]
            if before_metrics["token_count"] > 0
            else 1.0,
            "timestamp": time.time(),
        }

        logger.info(
            f"Context summarized: {summary_metrics['messages_summarized']} messages → "
            f"{summary_metrics['tokens_saved']} tokens saved "
            f"({summary_metrics['compression_ratio']:.1%} compression)"
        )

        return summary_metrics

    @staticmethod
    def _is_summary_message(message: BaseMessage) -> bool:
        """
        Check if a message is a summary message created by the middleware.

        Summary messages typically:
        - Carry ``additional_kwargs["lc_source"] == "summarization"``
        - Or contain phrases like "Summary of previous messages" / our reference header
        """
        additional_kwargs = getattr(message, "additional_kwargs", None)
        if isinstance(additional_kwargs, dict) and additional_kwargs.get("lc_source") == "summarization":
            return True

        if not hasattr(message, 'content'):
            return False

        content = str(message.content).lower()

        # Check for common summary indicators
        summary_indicators = [
            'summary of previous',
            'summary of the previous',
            'summarizing the previous',
            'here is a summary',
            'previous conversation summary',
            'reference summary of earlier conversation',
        ]

        return any(indicator in content for indicator in summary_indicators)
