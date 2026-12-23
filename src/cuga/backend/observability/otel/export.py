"""What may leave the process through the span exporter that CUGA creates.

CUGA's tracer provider is global, so spans of other libraries (for example FastMCP) go through it
too, and those libraries record exception messages, which can hold user data. The filter works at
export, on copies: other span processors still see the original spans.
"""

from __future__ import annotations

from typing import Any, Sequence

_EXCEPTION_TEXT = ("exception.message", "exception.stacktrace", "error.message")
# Langfuse attaches to the global provider and records prompts and answers in its spans. They belong
# to the Langfuse server only.
_LANGFUSE_SCOPE = "langfuse-sdk"


class _View:
    """``target`` with some attributes replaced; the target itself is not changed."""

    def __init__(self, target: Any, **replaced: Any) -> None:
        self.__dict__.update(replaced, _target=target)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _without_text(attributes: Any) -> dict[str, Any]:
    return {k: v for k, v in (attributes or {}).items() if k not in _EXCEPTION_TEXT}


def _without_exception_text(span: Any) -> Any:
    """Drop exception messages, stack traces and the status description; keep the type and the status."""
    from opentelemetry.trace import Status

    return _View(
        span,
        attributes=_without_text(span.attributes),
        events=[_View(event, attributes=_without_text(event.attributes)) for event in span.events],
        status=Status(span.status.status_code),
    )


class SafeSpanExporter:
    """Filters spans, then passes them to ``exporter``."""

    def __init__(self, exporter: Any) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        kept = [s for s in spans if getattr(s.instrumentation_scope, "name", None) != _LANGFUSE_SCOPE]
        if not kept:
            return SpanExportResult.SUCCESS
        return self._exporter.export([_without_exception_text(span) for span in kept])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)
