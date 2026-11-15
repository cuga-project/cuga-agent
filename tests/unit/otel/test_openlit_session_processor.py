"""OpenLit's SessionSpanProcessor is still registered by init_openlit() after the OTel SDK import moved
into the function. Runs the real registration code against a global SDK provider (subprocess)."""

from __future__ import annotations

import pytest


@pytest.mark.unit
def test_init_openlit_registers_session_span_processor(run_python):
    run_python(
        """
        from unittest.mock import MagicMock, patch

        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from cuga.backend.observability import openlit_init

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(provider)

        fake_openlit = MagicMock()
        openlit_init._initialized = False
        openlit_init._openlit_module = fake_openlit
        with patch("cuga.config.settings", make_settings(openlit=True)):
            openlit_init.init_openlit()

        fake_openlit.init.assert_called_once()
        assert openlit_init._initialized is True
        names = [type(p).__name__ for p in provider._active_span_processor._span_processors]
        assert names == ["SimpleSpanProcessor", "SessionSpanProcessor"], names

        openlit_init.set_session_attribute("thread-1")
        trace.get_tracer("test").start_span("op").end()

        (span,) = exporter.get_finished_spans()
        assert span.attributes["session.id"] == "thread-1", dict(span.attributes)
        """
    )
