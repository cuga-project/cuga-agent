"""What may leave the process through the span exporter that CUGA creates.

CUGA's tracer provider is global, so spans of other libraries (for example FastMCP) go through it
too, and those libraries record exception messages, which can hold user data. The filter works at
export, on copies: other span processors still see the original spans.

Other tracing products can use the global provider as well. Their spans hold full prompts and answers
and belong to their own servers, so they are not exported here. Langfuse also copies trace data onto
the spans of other libraries; that is removed.
"""

from __future__ import annotations

import os
from typing import Any, Sequence

_EXCEPTION_TEXT = ("exception.message", "exception.stacktrace", "error.message")
# Instrumentation scopes of the other tracing products. litellm's can be renamed with OTEL_TRACER_NAME.
_TRACING_PRODUCTS = frozenset({"langfuse-sdk", "langsmith", "litellm"})


class _View:
    """``target`` with some attributes replaced; the target itself is not changed."""

    def __init__(self, target: Any, **replaced: Any) -> None:
        self.__dict__.update(replaced, _target=target)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _without_text(attributes: Any) -> dict[str, Any]:
    return {k: v for k, v in (attributes or {}).items() if k not in _EXCEPTION_TEXT}


def _without_langfuse(attributes: dict[str, Any]) -> dict[str, Any]:
    kept = {k: v for k, v in attributes.items() if not k.startswith("langfuse.")}
    if len(kept) < len(attributes):
        # Langfuse copies these two along. Without a langfuse.* attribute, the host may have set them.
        kept.pop("user.id", None)
        kept.pop("session.id", None)
    return kept


def _filtered(span: Any) -> Any:
    """Drop exception messages, stack traces, the status description and what Langfuse added.

    The exception type and the status code stay.
    """
    from opentelemetry.trace import Status

    return _View(
        span,
        attributes=_without_langfuse(_without_text(span.attributes)),
        events=[_View(event, attributes=_without_text(event.attributes)) for event in span.events],
        status=Status(span.status.status_code),
    )


class SafeSpanExporter:
    """Filters spans, then passes them to ``exporter``."""

    def __init__(self, exporter: Any) -> None:
        self._exporter = exporter
        self._skipped_scopes = _TRACING_PRODUCTS | {os.getenv("OTEL_TRACER_NAME", "litellm")}

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        kept = [
            s for s in spans if getattr(s.instrumentation_scope, "name", None) not in self._skipped_scopes
        ]
        if not kept:
            return SpanExportResult.SUCCESS
        return self._exporter.export([_filtered(span) for span in kept])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)
