"""What may leave the process through the span exporter that CUGA creates.

CUGA's tracer provider is global, so spans of other libraries (for example FastMCP) go through it
too. Those libraries record exception messages, and litellm writes prompts and answers onto the span
that is active, whoever created it. The filter works at export, on copies: other span processors
still see the original spans.

Other tracing products can use the global provider as well. Their spans would record the same work
twice and belong to their own servers, so they are not exported here. Langfuse also copies trace data
onto the spans of other libraries; that is removed.
"""

from __future__ import annotations

from typing import Any, Sequence

# Attributes that hold prompts, answers, tool data or exception text, on spans and on span events.
_CONTENT = frozenset(
    {
        # Exceptions: record_exception(), litellm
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
        # litellm: includes the response headers of the model provider
        "hidden_params",
        # litellm: the caller's user identifier
        "llm.user",
        # litellm's callbacks for Arize, Langtrace and Weave
        "metadata",
        "input.value",
        "output.value",
        "llm.prompts",
        "llm.completions",
        "llm.invocation_parameters",
        "weave.output",
    }
)
_CONTENT_PREFIXES = (
    "gen_ai.prompt.",  # older names, one attribute per message; also prompt variables
    "gen_ai.completion.",
    "llm.request.functions.",  # litellm: tool definitions
    "metadata.",  # litellm: MCP tool arguments and results, vector store queries, prompt variables, user data
    "llm.input_messages.",  # litellm's Arize callback, this and all below
    "llm.output_messages.",
    "llm.tools.",
    "llm.invocation_parameters.",
    "image.url.",  # can hold the image itself, as base64; the same for audio
    "audio.url.",
    "audio.transcript.",
    "embedding.text.",
    "embedding.vector.",
)
# These match a prefix above, but they name a prompt template and hold no text.
_NOT_CONTENT = frozenset({"gen_ai.prompt.name", "gen_ai.prompt.version"})
# Instrumentation scopes of the other tracing products. LangSmith also uses its module names.
# Known limit: OTEL_TRACER_NAME renames litellm's scope, so its own spans are then exported, with content.
_TRACING_PRODUCTS = frozenset({"langfuse-sdk", "langsmith", "litellm"})
_TRACING_PRODUCT_PREFIX = "langsmith."


class _View:
    """``target`` with some attributes replaced; the target itself is not changed."""

    def __init__(self, target: Any, **replaced: Any) -> None:
        self.__dict__.update(replaced, _target=target)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _is_content(key: str) -> bool:
    return key in _CONTENT or (key.startswith(_CONTENT_PREFIXES) and key not in _NOT_CONTENT)


def _without_content(attributes: Any) -> dict[str, Any]:
    return {k: v for k, v in (attributes or {}).items() if not _is_content(k)}


def _from_tracing_product(span: Any) -> bool:
    scope = getattr(span.instrumentation_scope, "name", None) or ""
    return scope in _TRACING_PRODUCTS or scope.startswith(_TRACING_PRODUCT_PREFIX)


def _without_langfuse(attributes: dict[str, Any]) -> dict[str, Any]:
    kept = {k: v for k, v in attributes.items() if not k.startswith("langfuse.")}
    if len(kept) < len(attributes):
        # Langfuse copies these two along. Without a langfuse.* attribute, the host may have set them.
        kept.pop("user.id", None)
        kept.pop("session.id", None)
    return kept


def _filtered(span: Any) -> Any:
    """Drop content, the status description (exception text) and what Langfuse added.

    Names, token counts, the exception type and the status code stay.
    """
    from opentelemetry.trace import Status

    return _View(
        span,
        attributes=_without_langfuse(_without_content(span.attributes)),
        events=[_View(event, attributes=_without_content(event.attributes)) for event in span.events],
        status=Status(span.status.status_code),
    )


class SafeSpanExporter:
    """Filters spans, then passes them to ``exporter``."""

    def __init__(self, exporter: Any) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        kept = [span for span in spans if not _from_tracing_product(span)]
        if not kept:
            return SpanExportResult.SUCCESS
        return self._exporter.export([_filtered(span) for span in kept])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)
