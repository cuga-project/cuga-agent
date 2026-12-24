"""What may leave the process through the span exporter that CUGA creates.

CUGA's tracer provider is global, so spans of other libraries go through it too: FastMCP, litellm, and
the tracing products LangSmith and Langfuse when they use the global provider. Every span is exported,
but without private text: prompts, answers, tool data, exception text and user data. litellm and
Langfuse also write such text onto spans of others. The filter works at export, on copies: other span
processors still see the original spans.
"""

from __future__ import annotations

import re
from typing import Any, Sequence

# Attributes that hold prompts, answers, tool data, exception text or user data, on spans and on events.
_CONTENT = frozenset(
    {
        # Exceptions: record_exception(), litellm
        "error",
        "exception",
        "exception.message",
        "exception.stacktrace",
        "error.message",
        "error.stack_trace",
        # GenAI conventions, current and older names
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.tool.definitions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "gen_ai.retrieval.query.text",
        "gen_ai.retrieval.documents",
        "gen_ai.prompt",
        "gen_ai.completion",
        # LangSmith
        "gen_ai.request.extra_body",
        "gen_ai.request.extra_query",
        "gen_ai.serialized.doc",
        "gen_ai.serialized.signature",
        # litellm; hidden_params includes the response headers of the model provider
        "guardrail_response",
        "hidden_params",
        # litellm's callbacks for Arize and Weave
        "metadata",
        "input.value",
        "output.value",
        "weave.output",
        # The same callbacks: the session ID (litellm uses it as trace ID too) and a name, both from the caller
        "litellm.trace_id",
        "wandb.display_name",
        "wandb.thread_id",
    }
)
_CONTENT_PREFIXES = (
    "gen_ai.prompt.",  # older names, one attribute per message; also prompt variables
    "gen_ai.completion.",
    "metadata.",  # litellm: MCP tool arguments and results, vector store queries, prompt variables, user data
    "image.url.",  # litellm's Arize callback, this and all below; can hold the image itself, as base64
    "audio.url.",
    "audio.transcript.",
    "embedding.text.",
    "embedding.vector.",
)
# These match a prefix above, but they name a prompt template and hold no text.
_NOT_CONTENT = frozenset({"gen_ai.prompt.name", "gen_ai.prompt.version"})

# Namespaces of other tracing products. Their keys are open-ended: litellm writes every field of the raw
# request and response as llm.<provider>.<field>, headers included. So only the names below pass.
# thread_id is the conversation ID: it stays because it links the turns of a conversation.
_PRODUCT_NAMESPACES = ("langfuse.", "langsmith.", "llm.")
_PRODUCT_SAFE = frozenset(
    {
        "langfuse.environment",
        "langfuse.internal.as_root",
        "langfuse.observation.completion_start_time",
        "langfuse.observation.cost_details",
        "langfuse.observation.level",
        "langfuse.observation.metadata.langgraph_node",
        "langfuse.observation.metadata.thread_id",
        "langfuse.observation.model.name",
        "langfuse.observation.prompt.name",
        "langfuse.observation.prompt.version",
        "langfuse.observation.type",
        "langfuse.observation.usage_details",
        "langfuse.release",
        "langfuse.trace.metadata.langgraph_node",
        "langfuse.trace.metadata.thread_id",
        "langfuse.version",
        "langsmith.metadata.langgraph_node",
        "langsmith.metadata.thread_id",
        "langsmith.span.kind",
        "langsmith.trace.name",
        "langsmith.trace.session_id",
        "langsmith.trace.session_name",
        "llm.cost.total",
        "llm.frequency_penalty",
        "llm.is_streaming",
        "llm.max_tokens",
        "llm.model",
        "llm.model_name",
        "llm.presence_penalty",
        "llm.provider",
        "llm.request.max_tokens",
        "llm.request.repetition_penalty",
        "llm.request.temperature",
        "llm.request.top_p",
        "llm.request.type",
        "llm.response.cost",
        "llm.response.finish_reason",
        "llm.response.id",
        "llm.response.model",
        "llm.stream",
        "llm.system",
        "llm.temperature",
        "llm.top_k",
        "llm.top_p",
        "llm.usage.token_type",
        "llm.usage.total_tokens",
    }
)
_PRODUCT_SAFE_PREFIXES = ("llm.token_count.", "llm.token.counts.")
# Names of offered and called tools, from litellm and its Arize and Weave callbacks. They match the rules above.
_TOOL_NAME = re.compile(
    r"llm\.(request\.functions|tools)\.\d+\.name"
    r"|gen_ai\.completion\.\d+\.function_call\.name"
    r"|llm\.output_messages\.\d+\.message\.tool_calls\.\d+\.tool_call\.function\.name"
)


class _View:
    """``target`` with some attributes replaced; the target itself is not changed."""

    def __init__(self, target: Any, **replaced: Any) -> None:
        self.__dict__.update(replaced, _target=target)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _is_content(key: str) -> bool:
    if _TOOL_NAME.fullmatch(key):
        return False
    if key.startswith(_PRODUCT_NAMESPACES):
        return key not in _PRODUCT_SAFE and not key.startswith(_PRODUCT_SAFE_PREFIXES)
    return key in _CONTENT or (key.startswith(_CONTENT_PREFIXES) and key not in _NOT_CONTENT)


def _without_content(attributes: Any) -> dict[str, Any]:
    attributes = attributes or {}
    kept = {k: v for k, v in attributes.items() if not _is_content(k)}
    if any(k.startswith(_PRODUCT_NAMESPACES) for k in attributes):
        # Langfuse and litellm write these two next to their own. A host's own value on such a span is removed
        # too, because the writer cannot be told apart. On other spans, both stay.
        kept.pop("user.id", None)
        kept.pop("session.id", None)
    return kept


def _filtered(span: Any) -> Any:
    """Drop content and the status description (exception text).

    Names, token counts, the exception type and the status code stay.
    """
    from opentelemetry.trace import Status

    return _View(
        span,
        attributes=_without_content(span.attributes),
        events=[_View(event, attributes=_without_content(event.attributes)) for event in span.events],
        status=Status(span.status.status_code),
    )


class SafeSpanExporter:
    """Filters spans, then passes them to ``exporter``."""

    def __init__(self, exporter: Any) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[Any]) -> Any:
        return self._exporter.export([_filtered(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)
