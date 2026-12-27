"""Set up the tracer and meter providers for native OTel (``[observability] tracing = "otel"``).

The OpenTelemetry SDK and the OTLP exporter are imported inside ``init_otel()``, only when it is on.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any

from loguru import logger

from cuga.backend.observability.otel.content import ContentPolicy, content_policy
from cuga.backend.observability.otel.export import SafeSpanExporter
from cuga.backend.observability.otel.mode import read_setting, report_tracing_change, startup_tracing

INSTALL_HINT = (
    "observability.tracing = 'otel' needs the OpenTelemetry SDK and the OTLP/HTTP exporter. "
    "Install them with: pip install 'cuga[otel]'"
)

_lock = threading.Lock()
_initialized = False
_metrics_enabled = False
_content = ContentPolicy()
_own_providers: list[Any] = []  # created by CUGA and in use; not the host application's

# `cuga start` kills the server 3 s after SIGTERM, and the rest of the shutdown needs time too.
FLUSH_LIMIT_SECONDS = 1.5


def is_initialized() -> bool:
    return _initialized


def metrics_enabled() -> bool:
    return _metrics_enabled


def content() -> ContentPolicy:
    """What CUGA may write on its own spans, also when they go through a host's provider."""
    return _content


def _is_unset(provider: Any) -> bool:
    # The OTel API returns a proxy until a provider is set globally. The meter proxy has no public name.
    return type(provider).__name__ in ("ProxyTracerProvider", "_ProxyMeterProvider")


def _metrics_on(settings: Any) -> bool:
    # Dynaconf parses true/false; "off" and "no" from an environment variable stay strings.
    value = read_setting(settings, "observability.otel.metrics", True)
    return str(value).strip().lower() not in ("false", "0", "off", "no", "")


def _warn_unsupported_protocol(signal: str) -> None:
    """Warn when the environment asks for a protocol that CUGA's own exporter does not speak."""
    name = f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL"
    if not os.getenv(name, "").strip():
        name = "OTEL_EXPORTER_OTLP_PROTOCOL"  # the per-signal variable wins when set
    value = os.getenv(name, "").strip()
    if value and value != "http/protobuf":
        logger.warning(f"Native OTel ignores {name}={value}: {signal.lower()} are sent as http/protobuf.")


def cuga_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("cuga")
    except PackageNotFoundError:
        return "unknown"


def _resource(settings: Any) -> Any:
    from opentelemetry.sdk.resources import Resource

    attributes = {
        "service.name": str(read_setting(settings, "observability.otel.service_name") or "cuga"),
        "service.version": cuga_version(),
    }
    if instance_id := read_setting(settings, "service.instance_id"):
        attributes["service.instance.id"] = str(instance_id)
    if tenant_id := read_setting(settings, "service.tenant_id"):
        attributes["tenant.id"] = str(tenant_id)
    # These win over OTEL_SERVICE_NAME; create() adds the rest of OTEL_RESOURCE_ATTRIBUTES.
    return Resource.create(attributes)


def _set_up_providers(settings: Any, policy: ContentPolicy, *, with_metrics: bool) -> None:
    """Reuse the providers the host application set; create and set the missing ones."""
    try:
        from opentelemetry import metrics, trace
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as e:
        raise ImportError(INSTALL_HINT) from e

    tracer_provider = meter_provider = metric_exporter = reader = None
    reused = []
    try:
        if _is_unset(trace.get_tracer_provider()):
            _warn_unsupported_protocol("TRACES")
            tracer_provider = TracerProvider(resource=_resource(settings))
            exporter = SafeSpanExporter(OTLPSpanExporter(), policy)
            tracer_provider.add_span_processor(BatchSpanProcessor(exporter))
        else:
            # Whoever set this provider controls its export: SafeSpanExporter does not apply, and
            # spans of other libraries already go there without CUGA.
            reused.append("tracer")
        if with_metrics and _is_unset(metrics.get_meter_provider()):
            _warn_unsupported_protocol("METRICS")
            metric_exporter = OTLPMetricExporter()
            reader = PeriodicExportingMetricReader(metric_exporter)
            meter_provider = MeterProvider(resource=_resource(settings), metric_readers=[reader])
        elif with_metrics:
            reused.append("meter")
    except Exception as e:
        # The reader has a worker thread; its shutdown also shuts the exporter down.
        for built in (tracer_provider, reader or metric_exporter):
            if built:
                built.shutdown()
        raise RuntimeError(f"CUGA could not set up native OTel (observability.tracing = 'otel'): {e}") from e

    # Set them only after both exist: after a failure above, a retry must not take CUGA's own
    # provider for the host's. OTel keeps the first provider that is set: when another thread of the host
    # was faster since the check above, CUGA's is not used.
    if tracer_provider:
        trace.set_tracer_provider(tracer_provider)
        if trace.get_tracer_provider() is not tracer_provider:
            tracer_provider.shutdown()
            reused.append("tracer")
        else:
            _own_providers.append(tracer_provider)
            if policy.capture:
                logger.warning(
                    "Native OTel sends prompts, answers and tool data: observability.otel.capture_message_content is "
                    "on. Spans of other libraries can also hold request headers with access tokens."
                )
            else:
                logger.info(
                    "Native OTel removes known private text (prompts, answers, tool data, error text) from all spans "
                    "that CUGA sends, including those of other libraries. To keep it, set "
                    "observability.otel.capture_message_content = true and restart."
                )
    if meter_provider:
        metrics.set_meter_provider(meter_provider)
        if metrics.get_meter_provider() is not meter_provider:
            meter_provider.shutdown()
            reused.append("meter")
        else:
            _own_providers.append(meter_provider)
    if "tracer" in reused:
        logger.warning(
            "Native OTel uses the tracer provider that the host application or a library set. CUGA adds no "
            "exporter to it, so CUGA itself sends no spans to OTEL_EXPORTER_OTLP_ENDPOINT. CUGA does not filter it: "
            "its spans can carry private text, such as prompts and answers."
        )
    if "meter" in reused:
        logger.info(
            "Native OTel uses the meter provider that the host application or a library set. CUGA adds no "
            "exporter to it, so CUGA itself sends no metrics to OTEL_EXPORTER_OTLP_ENDPOINT."
        )


def init_otel() -> bool:
    """Set up native OTel once per process. Returns True when it is active.

    Does nothing unless ``tracing`` was ``otel`` at startup. Raises ImportError with an install hint
    when ``cuga[otel]`` is missing, also when the host application set both providers.
    """
    global _initialized, _metrics_enabled, _content
    from cuga.config import settings

    conflict = report_tracing_change(settings, running=_initialized)
    if _initialized:
        return True
    if startup_tracing() != "otel" or conflict:
        return False
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        logger.debug("Native OTel is off: OTEL_SDK_DISABLED is set.")
        return False
    with _lock:
        if not _initialized:
            with_metrics = _metrics_on(settings)
            policy = content_policy(settings)
            _set_up_providers(settings, policy, with_metrics=with_metrics)
            _content = policy
            _metrics_enabled = with_metrics
            _initialized = True
            logger.info("Native OTel is on.")
    return True


def _flush(provider: Any) -> None:
    try:
        provider.force_flush()
    except Exception as e:
        logger.warning(f"Native OTel could not send the waiting data of {type(provider).__name__}: {e}")


async def flush_otel(limit: float = FLUSH_LIMIT_SECONDS) -> None:
    """Send the waiting spans and metrics of CUGA's own providers, for at most ``limit`` seconds in total.

    Does nothing while native OTel is off. The providers stay usable.
    """
    # Daemon threads: the SDK ignores the timeout of force_flush() for spans, and asyncio would wait for the
    # threads of its own pool when the loop closes.
    threads = [threading.Thread(target=_flush, args=(p,), daemon=True) for p in _own_providers]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + limit
    while any(thread.is_alive() for thread in threads):
        if time.monotonic() >= deadline:
            logger.warning(f"Native OTel did not send all waiting data in {limit} s. The rest can be lost.")
            return
        await asyncio.sleep(0.02)
