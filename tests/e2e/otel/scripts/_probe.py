"""Shared helpers for the e2e child processes: report the global providers, emit a probe, flush."""

from __future__ import annotations

import json
import os


def provider_report() -> dict:
    from opentelemetry import metrics, trace

    tracer_provider = trace.get_tracer_provider()
    processors = getattr(getattr(tracer_provider, "_active_span_processor", None), "_span_processors", ())
    resource = getattr(tracer_provider, "resource", None)
    return {
        "tracer_provider": type(tracer_provider).__name__,
        "meter_provider": type(metrics.get_meter_provider()).__name__,
        "span_processors": [type(p).__name__ for p in processors],
        "resource": dict(resource.attributes) if resource is not None else None,
    }


def print_report() -> None:
    print("E2E_PROVIDER " + json.dumps(provider_report(), default=str), flush=True)


def emit_probe() -> None:
    """Emit one span and one counter through the GLOBAL providers, then force-flush them.

    The span is named ``e2e.probe`` and the counter ``e2e.probe.count``; both carry the
    ``e2e.marker`` value from the E2E_MARKER env var so a test can find its own data.
    """
    from opentelemetry import metrics, trace

    marker = os.environ.get("E2E_MARKER", "")
    with trace.get_tracer("cuga.e2e").start_as_current_span("e2e.probe") as span:
        span.set_attribute("e2e.marker", marker)
    metrics.get_meter("cuga.e2e").create_counter("e2e.probe.count").add(1, {"e2e.marker": marker})
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        flush = getattr(provider, "force_flush", None)
        if flush is not None:
            print(f"E2E_FLUSH {type(provider).__name__} {flush(10_000)}", flush=True)
