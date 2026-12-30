"""With tracing off, CUGA imports no OTel exporter or metrics SDK."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


def test_importing_the_sdk_loads_no_exporter_and_sets_no_provider(run_python):
    # langsmith (through langchain_core) loads opentelemetry.sdk.trace itself, so that is not checked.
    run_python(
        """
        import sys

        from cuga import CugaAgent
        from cuga.sdk import init_otel
        from opentelemetry import metrics, trace

        assert init_otel() is False
        loaded = [m for m in sys.modules if m.startswith(("opentelemetry.exporter", "opentelemetry.sdk.metrics"))]
        assert not loaded, loaded
        assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        """,
        fresh=True,
    )


def test_otel_modules_load_no_opentelemetry_while_off(run_python):
    run_python(
        """
        import sys

        from cuga.backend.observability.otel import facade
        assert "cuga.config" not in sys.modules
        from cuga.backend.observability.otel.bootstrap import init_otel

        assert init_otel() is False
        assert facade.get_tracer() is None and facade.get_meter() is None
        loaded = [m for m in sys.modules if m.startswith("opentelemetry")]
        assert not loaded, loaded
        """,
        fresh=True,
    )


def test_importing_the_server_sets_no_provider_before_init_otel(run_python, otel_on):
    # init_otel() would take a provider that an import set for the host application's, and native data
    # would go to that library's exporter. Langfuse (keys are set here) and Evolve can both set one.
    run_python(
        """
        import cuga.backend.evolve.integration
        import cuga.backend.server.main
        import cuga.backend.server.memory_routes
        from opentelemetry import metrics, trace

        assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        """,
        {
            **otel_on,
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "LANGFUSE_SECRET_KEY": "sk-lf-test",  # pragma: allowlist secret
            "LANGFUSE_HOST": "http://127.0.0.1:9",
        },
        fresh=True,
    )
