"""
OpenLit initialization for Cuga LLM observability.

OpenLit auto-instruments LLM calls (OpenAI, Groq, LiteLLM, LangChain, LangGraph, MCP, etc.)
and emits traces and metrics via OpenTelemetry (OTLP).

## Enable

In settings.toml:
    [observability]
    openlit = true

## Install

    pip install cuga
    # or:
    uv pip install cuga

Note: OpenLit is included as a core dependency and does not require an extra install.

## Configure OTLP endpoint

Set the environment variable (defaults to http://localhost:4318 if not set):
    OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318

Optional headers (e.g. for authenticated collectors):
    OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer <token>

## Airgapped / no GitHub egress

OpenLit defaults to fetching pricing from raw.githubusercontent.com. CUGA always
passes a local pricing.json from settings.observability.pricing_json (empty =
bundled under observability/assets/). LiteLLM's remote model cost map is
controlled by settings.observability.litellm_local_model_cost_map (default true).

    DYNACONF_OBSERVABILITY__PRICING_JSON=/path/to/pricing.json
    DYNACONF_OBSERVABILITY__LITELLM_LOCAL_MODEL_COST_MAP=true

## Local testing stack

See deployment/docker-compose/openlit/ for a ready-to-use local stack:
    OTel Collector → Tempo (traces) + Prometheus (metrics) → Grafana

    cd deployment/docker-compose/openlit
    docker compose up -d
    # Then open Grafana at http://localhost:3000

## Research spike findings (openlit v1.4.0+)

- openlit.init() is pure global auto-instrumentation via monkey-patching.
  No per-request wiring needed — unlike Langfuse's callback handler approach.
- Internally uses a TRACER_SET global flag in otel/tracing.py — already idempotent.
- Instruments: openai, groq, litellm, langchain_core, langgraph, mcp, mem0, fastapi, httpx, and more.
- If otlp_endpoint=None, openlit reads OTEL_EXPORTER_OTLP_ENDPOINT from the environment automatically.
- Fully synchronous — safe to call from any context (sync or async).
"""

import logging
import os
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from cuga.backend.observability.otel.mode import ObservabilityConfigError, resolve_instrumentation_mode

if TYPE_CHECKING:
    from opentelemetry.context import Context
    from opentelemetry.sdk.trace import ReadableSpan

# Logger for SessionSpanProcessor exception handling
_logger = logging.getLogger(__name__)

_BUNDLED_PRICING_JSON = Path(__file__).resolve().parent / "assets" / "pricing.json"


def bundled_openlit_pricing_json() -> Path:
    """Path to the vendored OpenLit pricing.json shipped with Cuga."""
    return _BUNDLED_PRICING_JSON


def resolve_openlit_pricing_json(settings_pricing_json: str | None = None) -> str:
    """
    Resolve a local pricing.json path so OpenLit never needs GitHub egress.

    Uses settings.observability.pricing_json (DYNACONF_OBSERVABILITY__PRICING_JSON).
    Empty/unset falls back to the bundled asset under observability/assets/.
    """
    if settings_pricing_json and str(settings_pricing_json).strip():
        return str(settings_pricing_json).strip()
    return str(bundled_openlit_pricing_json())


def _merge_otel_resource_attributes(existing: str, new_attrs: dict[str, str]) -> str:
    """
    Parse existing OTEL_RESOURCE_ATTRIBUTES, merge with new attributes by key,
    and return a deduplicated comma-separated string.

    New attributes overwrite existing ones with the same key.

    Args:
        existing: Current OTEL_RESOURCE_ATTRIBUTES value (comma-separated key=value pairs)
        new_attrs: Dictionary of new attributes to merge

    Returns:
        Merged comma-separated string of key=value pairs
    """
    # Parse existing attributes into a dict
    attrs_dict: dict[str, str] = {}
    if existing:
        for pair in existing.split(","):
            pair = pair.strip()
            if "=" in pair:
                key, value = pair.split("=", 1)
                attrs_dict[key.strip()] = value.strip()

    # Merge new attributes (overwriting existing keys)
    attrs_dict.update(new_attrs)

    # Reconstruct as comma-separated string
    return ",".join(f"{k}={v}" for k, v in attrs_dict.items())


# ---------------------------------------------------------------------------
# Set OTel env vars at MODULE LEVEL — before any other import that might
# trigger Langfuse (or another library) to call trace.set_tracer_provider().
#
# OpenLit, and Langfuse when [advanced_features] langfuse_tracing = true (via
# e2b_sandbox.py → langfuse.get_client()), create their TracerProvider with
# Resource.create(), which reads OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES.
# Setting them here, before those imports, gives those resources service.name,
# agent.id and service.version. Native OTel ([observability.otel]) builds its
# own resource, so the env vars are left unchanged in that mode.
# ---------------------------------------------------------------------------

# Use importlib.metadata to read the version — avoids importing the cuga package
# (which may not be fully initialized yet at this point in the import chain).
try:
    from importlib.metadata import version as _pkg_version

    _cuga_version = _pkg_version("cuga")
except Exception:
    _cuga_version = "unknown"


def _native_otel_selected() -> bool:
    """True when [observability.otel] is enabled (also in an invalid combination)."""
    try:
        from cuga.config import settings

        return resolve_instrumentation_mode(settings) == "otel"
    except ObservabilityConfigError:
        return True
    except Exception:
        return False


if not _native_otel_selected():
    # service.name: shown in Tempo's Service column.
    if not os.getenv("OTEL_SERVICE_NAME"):
        os.environ["OTEL_SERVICE_NAME"] = "cuga"
    # Static resource attributes (agent.id, service.version), merged by key. Dynamic
    # attributes (tenant.id, service.instance.id) are added inside init_openlit().
    _static_attrs_dict = {
        "agent.id": "CugaAgent",
        "service.version": _cuga_version,
    }
    _existing = os.getenv("OTEL_RESOURCE_ATTRIBUTES", "")
    os.environ["OTEL_RESOURCE_ATTRIBUTES"] = _merge_otel_resource_attributes(_existing, _static_attrs_dict)

# openlit is imported lazily inside init_openlit() — only when observability is enabled.
# Importing it unconditionally at module level pulls in langchain_litellm → litellm (~270ms)
# on every cold start, even when openlit is disabled (the default).
_openlit_module = None  # populated by _get_openlit() on first call with observability enabled


def _otel_trace():
    """Return ``opentelemetry.trace``, or None when OpenTelemetry is not installed.

    OpenTelemetry is imported inside the functions that use it, so importing this module
    does not load the OTel SDK when OpenLit is disabled (the default).
    """
    try:
        from opentelemetry import trace  # type: ignore[import-untyped]
    except ImportError:
        return None
    return trace


def _get_openlit():
    """Return the openlit module, importing it lazily on first call."""
    global _openlit_module
    if _openlit_module is None:
        try:
            import openlit  # type: ignore[import-untyped]

            _openlit_module = openlit
        except ImportError:
            _openlit_module = False  # sentinel: import attempted, not available
    return _openlit_module if _openlit_module is not False else None


_initialized = False  # Module-level guard: prevents redundant log output on multiple calls
_init_lock = threading.Lock()  # Protects initialization from race conditions
_current_session_id: ContextVar[str | None] = ContextVar(
    "current_session_id", default=None
)  # Task-local session ID for SpanProcessor


class SessionSpanProcessor:
    """
    OTel SpanProcessor methods that automatically tag all spans with session.id.

    The OTel SDK ``SpanProcessor`` base class is mixed in at registration time (in
    ``init_openlit``), so this module does not import the SDK at import time.

    This processor is added to the TracerProvider and runs on every span start,
    allowing us to tag spans even if they're created in different async contexts.
    """

    def on_start(self, span: "ReadableSpan", parent_context: "Context | None" = None) -> None:
        """Called when a span starts — tag it with session.id if available."""
        session_id = _current_session_id.get()
        if session_id:
            try:
                if hasattr(span, 'is_recording') and span.is_recording():
                    span.set_attribute("session.id", session_id)
            except Exception:
                # Log the exception at debug level for troubleshooting
                _logger.debug("Failed to tag span with session.id", exc_info=True)

    def on_end(self, span: "ReadableSpan") -> None:
        """Called when a span ends — no-op."""
        pass

    def shutdown(self) -> None:
        """Called on shutdown — no-op."""
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Called on flush — no-op."""
        return True


def init_openlit() -> None:
    """
    Initialize OpenLit auto-instrumentation if enabled in settings.

    This function is idempotent — safe to call multiple times from different
    entry points (server startup, SDK initialization, AgentRunner, etc.).

    When enabled, OpenLit instruments all LLM calls globally (LangChain, LangGraph,
    OpenAI, Groq, LiteLLM, MCP, etc.) and emits traces/metrics via OTLP.

    Configuration:
        settings.toml:  [observability] openlit = true
        env var:        OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
        env var:        DYNACONF_OBSERVABILITY__PRICING_JSON=/path/to/pricing.json
        env var:        DYNACONF_OBSERVABILITY__LITELLM_LOCAL_MODEL_COST_MAP=true
    """
    global _initialized
    if _initialized:
        return

    with _init_lock:
        # Double-check inside the lock to prevent race conditions
        if _initialized:
            return

        # Check if OpenLit is enabled in settings
        try:
            from cuga.config import settings
        except Exception as e:
            logger.warning(f"OpenLit: could not read observability settings: {e}")
            return
        # Raises ObservabilityConfigError when OpenLit is combined with native OTel.
        if resolve_instrumentation_mode(settings) != "openlit":
            return

        # Lazily import openlit — only when observability is actually enabled.
        _openlit = _get_openlit()
        if _openlit is None:
            logger.warning(
                "OpenLit observability is enabled in settings but 'openlit' is not installed. "
                "This should not happen as openlit is a core dependency. Please reinstall cuga."
            )
            return

        # Determine OTLP endpoint for logging purposes (openlit reads the env var itself)
        otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
        cuga_version = _cuga_version  # set at module level

        # Add dynamic resource attributes from settings (tenant.id, service.instance.id).
        # Static attrs (agent.id, service.version) were already set at module level.
        # These must be appended before openlit.init() creates the TracerProvider.
        tenant_id = getattr(getattr(settings, "service", None), "tenant_id", "") or ""
        instance_id = getattr(getattr(settings, "service", None), "instance_id", "") or ""
        dynamic_attrs: dict = {}
        if tenant_id:
            dynamic_attrs["tenant.id"] = tenant_id
        if instance_id:
            dynamic_attrs["service.instance.id"] = instance_id

        if dynamic_attrs:
            existing = os.getenv("OTEL_RESOURCE_ATTRIBUTES", "")
            os.environ["OTEL_RESOURCE_ATTRIBUTES"] = _merge_otel_resource_attributes(existing, dynamic_attrs)

        # Log OTEL_RESOURCE_ATTRIBUTES with only keys to avoid exposing sensitive values
        attrs = os.getenv("OTEL_RESOURCE_ATTRIBUTES", "")
        attr_keys = [p.split("=", 1)[0].strip() for p in attrs.split(",") if "=" in p]
        logger.debug(f"OpenLit: OTEL_RESOURCE_ATTRIBUTES keys={','.join(attr_keys)}")

        # Airgapped / sovereign: local pricing from settings (bundled when empty).
        # DYNACONF_OBSERVABILITY__PRICING_JSON / observability.pricing_json
        obs = getattr(settings, "observability", None)
        pricing_json = resolve_openlit_pricing_json(
            settings_pricing_json=getattr(obs, "pricing_json", "") or ""
        )
        # Bridge settings → LiteLLM native env (settings win over pre-set native env).
        from cuga.config import apply_litellm_local_model_cost_map

        apply_litellm_local_model_cost_map(bool(getattr(obs, "litellm_local_model_cost_map", True)))

        try:
            # Pass no otlp_endpoint argument so openlit reads OTEL_EXPORTER_OTLP_ENDPOINT
            # from the environment automatically (standard OTel pattern).
            # application_name is the OpenLit-level label; OTEL_SERVICE_NAME (set above)
            # is the OTel resource attribute that Tempo uses for the Service column.
            # pricing_json is always a local path (bundled or settings override) so startup
            # does not depend on public GitHub egress (see issue #475).
            _openlit.init(
                application_name="cuga",
                capture_message_content=False,
                pricing_json=pricing_json,
            )

            # Security: Uninstrument FastAPI and httpx to prevent HTTP-level spans
            # from capturing auth cookies (cuga_session JWT) or headers.
            # OpenLIT instruments these via standard OTel contrib packages.
            # We only need LLM/agent tracing (OpenAI, LangChain, LangGraph, MCP, etc.).
            try:
                from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

                FastAPIInstrumentor().uninstrument()
                logger.debug("FastAPI instrumentation disabled for security")
            except ImportError:
                pass

            try:
                from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

                HTTPXClientInstrumentor().uninstrument()
                logger.debug("httpx instrumentation disabled for security")
            except ImportError:
                pass

            # Register SessionSpanProcessor to auto-tag spans with session.id
            # This works in server mode where set_session_attribute() is called from AgentLoop
            if _otel_trace() is not None:
                try:
                    from opentelemetry import trace as otel_trace_module
                    from opentelemetry.sdk.trace import SpanProcessor

                    trace_provider = otel_trace_module.get_tracer_provider()
                    if hasattr(trace_provider, 'add_span_processor'):
                        processor_cls = type(
                            "SessionSpanProcessor", (SessionSpanProcessor, SpanProcessor), {}
                        )
                        trace_provider.add_span_processor(processor_cls())
                        logger.debug("SessionSpanProcessor registered for session tracking")
                except Exception as e:
                    logger.warning(f"Could not register SessionSpanProcessor: {e}")

            _initialized = True
            logger.info(
                f"✅ OpenLit observability initialized "
                f"(OTLP: {otlp_endpoint}, version: {cuga_version}, "
                f"tenant: {tenant_id or 'unset'}, instance: {instance_id or 'unset'})"
            )
        except Exception as e:
            logger.error(f"Failed to initialize OpenLit: {e}")


def set_session_attribute(session_id: str) -> None:
    """
    Set the current session ID for automatic tagging on all spans.

    This function sets a task-local session ID (via ContextVar) that the
    SessionSpanProcessor will automatically apply to all new spans in the
    current async context. This ensures each concurrent task maintains its
    own session ID without interference.

    Call this at the start of each agent invocation to enable per-session
    aggregation of token usage and latency in Grafana dashboards.

    No-op if OpenLit is not initialized (flag disabled or package not installed).

    Args:
        session_id: The conversation thread ID (e.g. thread_id from AgentRunner or SDK invoke)
    """
    if not _initialized:
        return

    # Set the task-local session ID — SessionSpanProcessor will pick it up
    _current_session_id.set(session_id)

    # Also try to tag any currently active span (best effort)
    otel_trace = _otel_trace()
    if otel_trace is not None:
        try:
            span = otel_trace.get_current_span()
            if span and span.is_recording():
                _logger.debug("Tagging current span with session.id=<redacted>")
                span.set_attribute("session.id", session_id)
                _logger.debug("Successfully tagged current span with session.id=<redacted>")
            else:
                _logger.debug("No active recording span found to tag with session.id=<redacted>")
        except Exception:
            _logger.debug("Failed to tag current span with session.id=<redacted>", exc_info=True)


# ---------------------------------------------------------------------------
# Initialize OpenLit at module import time (process level).
# This ensures instrumentation is set up before any LLM libraries are used,
# regardless of entry point (server, SDK, CLI, tests).
# An invalid combination (native OTel + OpenLit and/or Langfuse tracing) is only
# logged here so that importing cuga does not fail; the explicit init calls (SDK,
# server startup) raise it.
# ---------------------------------------------------------------------------
try:
    init_openlit()
except ObservabilityConfigError as _config_error:
    logger.error(f"{_config_error} Import continues; SDK initialize() and server startup raise this error.")
