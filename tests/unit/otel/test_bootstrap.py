"""Native OTel provider setup (init_otel)."""

from __future__ import annotations

import pytest

from cuga.backend.observability.otel import bootstrap, facade

# Nothing listens here: a test that creates the OTLP exporter must never reach a collector.
OTLP_ENV = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "OTEL_EXPORTER_OTLP_TIMEOUT": "1"}


@pytest.mark.unit
def test_disabled_creates_no_provider(monkeypatch, make_settings):
    from opentelemetry import trace

    monkeypatch.setattr(bootstrap, "_initialized", False)
    before = trace.get_tracer_provider()
    assert bootstrap.init_otel(settings=make_settings(otel=False)) is False
    assert trace.get_tracer_provider() is before
    assert facade.is_enabled() is False
    assert facade.get_tracer() is None
    assert facade.get_meter() is None


@pytest.mark.unit
def test_otel_sdk_disabled_env_skips_init(monkeypatch, make_settings):
    monkeypatch.setattr(bootstrap, "_initialized", False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert bootstrap.init_otel(settings=make_settings(otel=True)) is False
    assert bootstrap.is_initialized() is False


@pytest.mark.unit
def test_missing_packages_raise_install_hint(monkeypatch, make_settings):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("opentelemetry"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(bootstrap, "_initialized", False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)  # would return before the imports
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError, match=r"cuga\[otel\]"):
        bootstrap.init_otel(settings=make_settings(otel=True))
    assert bootstrap.is_initialized() is False


@pytest.mark.unit
def test_host_provider_is_reused(run_python):
    run_python(
        """
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from cuga.backend.observability.otel import bootstrap, facade

        host = TracerProvider()
        host.add_span_processor(SimpleSpanProcessor(InMemorySpanExporter()))
        trace.set_tracer_provider(host)
        host_meter = MeterProvider(metric_readers=[InMemoryMetricReader()])
        metrics.set_meter_provider(host_meter)

        assert bootstrap.init_otel(settings=make_settings(otel=True)) is True
        assert trace.get_tracer_provider() is host
        assert metrics.get_meter_provider() is host_meter
        # No exporter of ours was added to the host provider.
        assert len(host._active_span_processor._span_processors) == 1
        assert facade.is_enabled() is True
        assert facade.get_tracer() is not None
        """,
        env=OTLP_ENV,
    )


@pytest.mark.unit
def test_own_provider_is_set_global_and_idempotent(run_python):
    run_python(
        """
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        from cuga.backend.observability.otel import bootstrap

        settings = make_settings(otel=True, service_name="cuga-test")
        assert bootstrap.init_otel(settings=settings) is True
        provider = trace.get_tracer_provider()
        assert isinstance(provider, TracerProvider)
        processors = provider._active_span_processor._span_processors
        assert len(processors) == 1 and isinstance(processors[0], BatchSpanProcessor)
        assert type(processors[0].span_exporter).__name__ == "OTLPSpanExporter"
        # The setting wins over OTEL_SERVICE_NAME.
        assert provider.resource.attributes["service.name"] == "cuga-test"
        assert isinstance(metrics.get_meter_provider(), MeterProvider)

        # Idempotent: a second call changes nothing.
        assert bootstrap.init_otel(settings=settings) is True
        assert trace.get_tracer_provider() is provider
        assert len(provider._active_span_processor._span_processors) == 1
        """,
        env={**OTLP_ENV, "OTEL_SERVICE_NAME": "from-env"},
    )


@pytest.mark.unit
def test_metrics_off_leaves_meter_provider_unset(run_python):
    run_python(
        """
        from opentelemetry import metrics

        from cuga.backend.observability.otel import bootstrap

        assert bootstrap.init_otel(settings=make_settings(otel=True, metrics=False)) is True
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        """,
        env=OTLP_ENV,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("protocol_env", "warned"),
    [
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, ["OTEL_EXPORTER_OTLP_PROTOCOL=grpc"] * 2),
        ({"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc"}, ["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=grpc"]),
        (
            {"OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/json"},
            ["OTEL_EXPORTER_OTLP_METRICS_PROTOCOL=http/json"],
        ),
        (
            {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf"},
            ["OTEL_EXPORTER_OTLP_PROTOCOL=grpc"],  # traces: the signal-specific value wins
        ),
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, []),
        ({}, []),
    ],
)
def test_unsupported_protocol_logs_warning_for_own_exporters(run_python, protocol_env, warned):
    result = run_python(
        """
        from cuga.backend.observability.otel import bootstrap

        assert bootstrap.init_otel(settings=make_settings(otel=True)) is True
        """,
        env={**OTLP_ENV, **protocol_env},
    )
    found = [line for line in result.stderr.splitlines() if "is ignored; CUGA's" in line]
    assert len(found) == len(warned), result.stderr
    for line, expected in zip(found, warned):
        assert f"{expected} is ignored; CUGA's" in line, result.stderr


@pytest.mark.unit
def test_unsupported_protocol_not_warned_when_host_providers_are_reused(run_python):
    # The host's exporters may support gRPC; CUGA creates no exporter, so there is nothing to warn about.
    result = run_python(
        """
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.trace import TracerProvider

        from cuga.backend.observability.otel import bootstrap

        trace.set_tracer_provider(TracerProvider())
        metrics.set_meter_provider(MeterProvider())
        assert bootstrap.init_otel(settings=make_settings(otel=True)) is True
        """,
        env={**OTLP_ENV, "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"},
    )
    assert "is ignored" not in result.stderr, result.stderr


@pytest.mark.unit
def test_failed_import_sets_no_provider_and_retry_creates_own(run_python):
    # N3: a package missing for metrics must not leave our tracer provider set; otherwise a
    # retry would log "reusing the tracer provider set by the host application" for our own.
    result = run_python(
        """
        import builtins

        from opentelemetry import metrics, trace
        from opentelemetry.sdk.trace import TracerProvider

        from cuga.backend.observability.otel import bootstrap

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "opentelemetry.exporter.otlp.proto.http.metric_exporter":
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        builtins.__import__ = fake_import
        try:
            bootstrap.init_otel(settings=make_settings(otel=True))
            raise AssertionError("expected ImportError")
        except ImportError as e:
            assert "cuga[otel]" in str(e)
        finally:
            builtins.__import__ = real_import
        assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        assert bootstrap.is_initialized() is False

        assert bootstrap.init_otel(settings=make_settings(otel=True)) is True
        assert isinstance(trace.get_tracer_provider(), TracerProvider)
        """,
        env=OTLP_ENV,
    )
    assert "reusing the tracer provider" not in result.stderr, result.stderr
