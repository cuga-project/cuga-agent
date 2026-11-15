"""Single decision point for which instrumentation is active (none, OpenLit, native OTel)."""

from __future__ import annotations

from typing import Any, Literal

InstrumentationMode = Literal["none", "openlit", "otel"]

CONFLICT_MESSAGE = (
    "Invalid observability configuration: [observability.otel] enabled = true cannot be "
    "combined with [observability] openlit = true (and/or [advanced_features] langfuse_tracing = true). "
    "Enable only one. Override with DYNACONF_OBSERVABILITY__OTEL__ENABLED=false or "
    "DYNACONF_OBSERVABILITY__OPENLIT=false / DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING=false."
)


class ObservabilityConfigError(ValueError):
    """Raised when native OTel is enabled together with OpenLit and/or Langfuse tracing."""


def as_bool(value: Any) -> bool:
    """Coerce a setting value (bool, or a string from an env override) to bool."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def otel_settings(settings: Any) -> Any:
    """Return the ``[observability.otel]`` section, or None when it is missing."""
    return getattr(getattr(settings, "observability", None), "otel", None)


def resolve_instrumentation_mode(settings: Any) -> InstrumentationMode:
    """Return the active instrumentation, or raise ObservabilityConfigError on a conflict."""
    openlit = as_bool(getattr(getattr(settings, "observability", None), "openlit", False))
    langfuse = as_bool(getattr(getattr(settings, "advanced_features", None), "langfuse_tracing", False))
    otel = as_bool(getattr(otel_settings(settings), "enabled", False))
    if otel and (openlit or langfuse):
        raise ObservabilityConfigError(CONFLICT_MESSAGE)
    if otel:
        return "otel"
    return "openlit" if openlit else "none"
