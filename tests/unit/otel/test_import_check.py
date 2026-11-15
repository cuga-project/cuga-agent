"""Native OTel off (default): importing cuga loads no OTel exporter and creates no provider."""

from __future__ import annotations

import pytest


@pytest.mark.unit
def test_import_cuga_sdk_creates_no_otel_provider_or_exporter(run_python):
    # langsmith (imported by langchain_core) loads opentelemetry.sdk.trace on its own, so the
    # check covers exporters, the metrics SDK and the global providers rather than every
    # opentelemetry.sdk module.
    run_python(
        """
        import sys

        import cuga.sdk
        from opentelemetry import metrics, trace

        loaded = [m for m in sys.modules if m.startswith(("opentelemetry.exporter", "opentelemetry.sdk.metrics"))]
        assert not loaded, loaded
        assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        """
    )


@pytest.mark.unit
def test_observability_modules_import_no_opentelemetry(run_python):
    run_python(
        """
        import sys

        import cuga.backend.observability.openlit_init
        import cuga.backend.observability.otel.bootstrap
        import cuga.backend.observability.otel.content
        import cuga.backend.observability.otel.facade
        import cuga.backend.observability.otel.mode
        import cuga.backend.observability.otel.semconv

        loaded = [m for m in sys.modules if m.startswith("opentelemetry")]
        assert not loaded, loaded
        """
    )
