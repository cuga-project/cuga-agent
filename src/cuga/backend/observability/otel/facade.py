"""Public entry point for native OTel instrumentation. Stdlib-only; safe to import anywhere.

Every function is a no-op (or returns None) when native OTel is disabled, which is the
default (``[observability.otel] enabled = false``).

What is recorded
----------------
- Span names, timing, status, parent/child links and trace context.
- GenAI semantic-convention metadata: operation, provider and model names, token counts,
  finish reasons, agent and tool names, ``gen_ai.conversation.id``.
- For errors: ERROR status and ``error.type`` / ``exception.type`` (the exception type only).

What is recorded only when ``capture_message_content = true``
--------------------------------------------------------------
Prompts and model outputs, system instructions, tool definitions, tool call arguments and
results, exception messages and stack traces. Values are not truncated unless
``max_content_length`` is set (0 = no limit, the default). The setting applies to native OTel mode only and is
configured by the setting only (no OTEL_* environment variable changes it).

When ``capture_message_content = false`` (default), none of that content is recorded:
an error records the exception type only.
"""

from __future__ import annotations

from typing import Any

INSTRUMENTATION_SCOPE = "cuga"


def is_enabled() -> bool:
    """True once ``init_otel()`` has set up native OTel in this process."""
    from cuga.backend.observability.otel.bootstrap import is_initialized

    return is_initialized()


def get_tracer() -> Any:
    """The CUGA tracer, or None when native OTel is disabled."""
    if not is_enabled():
        return None
    from opentelemetry import trace

    return trace.get_tracer(INSTRUMENTATION_SCOPE)


def get_meter() -> Any:
    """The CUGA meter, or None when native OTel is disabled."""
    if not is_enabled():
        return None
    from opentelemetry import metrics

    return metrics.get_meter(INSTRUMENTATION_SCOPE)
