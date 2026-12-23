"""What instrumented code uses to record native OTel data. Imports only the standard library.

Every function returns False or None while native OTel is off, which is the default.

Never record credentials (API keys, tokens, auth headers) on a CUGA span or metric: no filter removes them.
"""

from __future__ import annotations

from typing import Any

INSTRUMENTATION_SCOPE = "cuga"


def is_enabled() -> bool:
    """True once ``init_otel()`` has set up native OTel in this process."""
    from cuga.backend.observability.otel import bootstrap

    return bootstrap.is_initialized()


def get_tracer() -> Any:
    """The CUGA tracer, or None while native OTel is off."""
    if not is_enabled():
        return None
    from opentelemetry import trace

    return trace.get_tracer(INSTRUMENTATION_SCOPE)


def get_meter() -> Any:
    """The CUGA meter, or None while native OTel or ``[observability.otel] metrics`` is off."""
    from cuga.backend.observability.otel import bootstrap

    if not bootstrap.metrics_enabled():
        return None
    from opentelemetry import metrics

    return metrics.get_meter(INSTRUMENTATION_SCOPE)
