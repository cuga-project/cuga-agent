"""OpenLit's SessionSpanProcessor still works after the OTel SDK import moved into init_openlit."""

from __future__ import annotations

import pytest

from cuga.backend.observability import openlit_init


@pytest.mark.unit
def test_session_span_processor_tags_spans_when_mixed_with_sdk_base():
    from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    processor_cls = type("SessionSpanProcessor", (openlit_init.SessionSpanProcessor, SpanProcessor), {})
    exporter = InMemorySpanExporter()
    provider = TracerProvider()  # local provider: the global one is left untouched
    provider.add_span_processor(processor_cls())
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    token = openlit_init._current_session_id.set("thread-1")
    try:
        provider.get_tracer("test").start_span("op").end()
    finally:
        openlit_init._current_session_id.reset(token)

    (span,) = exporter.get_finished_spans()
    assert span.attributes["session.id"] == "thread-1"
