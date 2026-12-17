"""
Cuga observability integrations.

``observability.tracing`` picks one tracing backend (``DYNACONF_OBSERVABILITY__TRACING``):

- ``off`` (default): no tracing.
- ``openlit``: LLM observability via OpenTelemetry (OTLP).
  Install: pip install cuga[observability]
  Airgapped: uses bundled pricing.json (override with DYNACONF_OBSERVABILITY__PRICING_JSON)
- ``langfuse``: a Langfuse LangChain callback (needs LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY).

This module imports nothing heavy: it is read on every request path.
"""

from __future__ import annotations

TRACING_BACKENDS = ("off", "openlit", "langfuse")


def tracing_backend() -> str:
    """The configured tracing backend, or ``"off"`` when settings cannot be read."""
    try:
        from cuga.config import settings

        value = getattr(getattr(settings, "observability", None), "tracing", "off")
    except Exception:
        return "off"
    return value if value in TRACING_BACKENDS else "off"


def tracing_is(backend: str) -> bool:
    """True when ``observability.tracing`` is ``backend`` (``"openlit"`` or ``"langfuse"``)."""
    return tracing_backend() == backend
