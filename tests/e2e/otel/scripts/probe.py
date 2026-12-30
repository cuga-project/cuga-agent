"""One span and one counter through the global providers. Without native OTel nothing receives them."""

from opentelemetry import metrics, trace


def flush() -> None:
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        if hasattr(provider, "force_flush"):
            provider.force_flush()


def emit_probe() -> None:
    trace.get_tracer("cuga.e2e").start_span("e2e.probe").end()
    metrics.get_meter("cuga.e2e").create_counter("e2e.probe.count").add(1)
    flush()
