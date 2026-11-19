"""Set up native OTel tracer and meter providers (``[observability.otel] enabled = true``).

No OpenTelemetry import at module import time: the OTel SDK and OTLP exporter are imported inside
``init_otel()``, and only when native OTel is enabled.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from loguru import logger

from cuga.backend.observability.otel.mode import as_bool, otel_settings, resolve_instrumentation_mode

INSTALL_HINT = (
    "Native OpenTelemetry is enabled ([observability.otel] enabled = true) but the OpenTelemetry "
    "SDK or OTLP exporter is not installed. Install it with: pip install 'cuga[otel]'"
)

_lock = threading.Lock()
_initialized = False


def is_initialized() -> bool:
    return _initialized


def _is_proxy(provider: Any) -> bool:
    # The OTel API returns a proxy until a real provider is set globally.
    return type(provider).__name__ in ("ProxyTracerProvider", "_ProxyMeterProvider")


def _warn_unsupported_protocol(signal: str) -> None:
    """Warn when the protocol for ``signal`` (TRACES or METRICS) is not OTLP/HTTP.

    Called only where CUGA creates its own exporter: cuga[otel] installs the OTLP/HTTP exporter
    only (no gRPC). A host provider's exporter may support other protocols.
    """
    name = f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL"
    if not os.getenv(name, "").strip():
        name = "OTEL_EXPORTER_OTLP_PROTOCOL"  # the signal-specific variable wins when set
    value = os.getenv(name, "").strip()
    if value and value != "http/protobuf":
        logger.warning(
            f"Native OTel: {name}={value} is ignored; CUGA's {signal.lower()} exporter uses OTLP/HTTP only."
        )


def _resource(settings: Any, section: Any) -> Any:
    from importlib.metadata import PackageNotFoundError, version

    from opentelemetry.sdk.resources import Resource

    try:
        cuga_version = version("cuga")
    except PackageNotFoundError:
        cuga_version = "unknown"
    service = getattr(settings, "service", None)
    # Explicit attributes win over OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES.
    attributes = {
        "service.name": str(getattr(section, "service_name", "") or "cuga"),
        "service.version": cuga_version,
    }
    if getattr(service, "instance_id", ""):
        attributes["service.instance.id"] = str(service.instance_id)
    if getattr(service, "tenant_id", ""):
        attributes["tenant.id"] = str(service.tenant_id)
    return Resource.create(attributes)


def init_otel(*, settings: Any = None) -> bool:
    """Initialize native OTel once per process. Returns True when native OTel is active.

    Raises ObservabilityConfigError when native OTel is combined with OpenLit or Langfuse
    tracing, and ImportError (with an install hint) when the OTel packages are missing.
    A tracer or meter provider that the host application already set globally is reused
    as is; otherwise CUGA creates an OTLP/HTTP provider and sets it globally. The OTel SDK and
    the OTLP/HTTP exporter (cuga[otel]) are required whenever native OTel is enabled, also when
    the host application supplies both providers.
    """
    global _initialized
    if _initialized:
        return True
    with _lock:
        if _initialized:
            return True
        if settings is None:
            from cuga.config import settings
        if resolve_instrumentation_mode(settings) != "otel":
            return False
        if as_bool(os.getenv("OTEL_SDK_DISABLED", "")):
            logger.info("Native OTel: OTEL_SDK_DISABLED is set; not initializing.")
            return False
        section = otel_settings(settings)
        try:
            # Import everything before setting any provider, so a missing package cannot leave
            # a provider set without _initialized (a retry would then "reuse" our own provider).
            from opentelemetry import metrics, trace
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            if _is_proxy(trace.get_tracer_provider()):
                _warn_unsupported_protocol("TRACES")
                tracer_provider = TracerProvider(resource=_resource(settings, section))
                tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
                trace.set_tracer_provider(tracer_provider)
            else:
                logger.info("Native OTel: reusing the tracer provider set by the host application.")

            if as_bool(getattr(section, "metrics", True)) and _is_proxy(metrics.get_meter_provider()):
                _warn_unsupported_protocol("METRICS")
                reader = PeriodicExportingMetricReader(OTLPMetricExporter())
                metrics.set_meter_provider(
                    MeterProvider(resource=_resource(settings, section), metric_readers=[reader])
                )
        except ImportError as e:
            raise ImportError(INSTALL_HINT) from e
        _initialized = True
        logger.info("Native OTel instrumentation initialized.")
        return True
