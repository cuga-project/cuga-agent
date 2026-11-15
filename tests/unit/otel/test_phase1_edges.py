"""Edge cases for the Phase 1 native OTel foundation that the other unit tests do not cover."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

# Nothing listens here: a test that creates the OTLP exporter must never reach a collector.
OTLP_ENV = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "OTEL_EXPORTER_OTLP_TIMEOUT": "1"}


@pytest.mark.unit
def test_facade_calls_while_disabled_import_no_opentelemetry(run_python):
    # AGENTS.md: the facade stays stdlib-only. Calling it (not just importing it) while native
    # OTel is off must not load any opentelemetry module either.
    run_python(
        """
        import sys

        from cuga.backend.observability.otel import facade

        assert facade.is_enabled() is False
        assert facade.get_tracer() is None
        assert facade.get_meter() is None
        loaded = [m for m in sys.modules if m.startswith("opentelemetry")]
        assert not loaded, loaded
        """
    )


@pytest.mark.unit
def test_real_settings_have_otel_defaults():
    # Run with observability overrides removed from the environment, so a developer's shell or
    # CI env cannot change what the shipped defaults are.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DYNACONF_OBSERVABILITY", "DYNACONF_ADVANCED_FEATURES__LANGFUSE"))
    }
    code = textwrap.dedent(
        """
        from cuga.config import settings
        from cuga.backend.observability.otel.mode import resolve_instrumentation_mode

        otel = settings.observability.otel
        assert otel.enabled is False, otel.enabled
        assert otel.service_name == "cuga", otel.service_name
        assert otel.metrics is True, otel.metrics
        assert otel.capture_message_content is False, otel.capture_message_content
        assert otel.max_content_length == 8192, otel.max_content_length
        assert resolve_instrumentation_mode(settings) == "none"
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.unit
def test_dynaconf_env_enables_otel_through_real_settings(run_python):
    # The Dynaconf env override is the documented way to turn native OTel on; init_otel()
    # without a settings argument must read it from cuga.config.settings.
    run_python(
        """
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider

        from cuga.backend.observability.otel import bootstrap, facade

        assert bootstrap.init_otel() is True
        provider = trace.get_tracer_provider()
        assert isinstance(provider, TracerProvider)
        assert provider.resource.attributes["service.name"] == "svc-from-dynaconf"
        assert facade.is_enabled() is True
        """,
        env={
            **OTLP_ENV,
            "DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true",
            "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": "svc-from-dynaconf",
            "DYNACONF_OBSERVABILITY__OPENLIT": "false",
            "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "false",
        },
    )


@pytest.mark.unit
def test_conflict_leaves_global_providers_untouched(run_python):
    run_python(
        """
        from opentelemetry import metrics, trace

        from cuga.backend.observability.otel import bootstrap
        from cuga.backend.observability.otel.mode import ObservabilityConfigError

        try:
            bootstrap.init_otel(settings=make_settings(otel=True, langfuse=True))
        except ObservabilityConfigError:
            pass
        else:
            raise AssertionError("conflict did not raise")
        assert bootstrap.is_initialized() is False
        assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        """,
        env=OTLP_ENV,
    )


@pytest.mark.unit
def test_empty_service_name_falls_back_and_service_ids_are_resource_attributes(run_python):
    run_python(
        """
        from opentelemetry import metrics, trace

        from cuga.backend.observability.otel import bootstrap

        settings = make_settings(otel=True, service_name="")
        settings.service.instance_id = "instance-7"
        settings.service.tenant_id = "tenant-3"
        assert bootstrap.init_otel(settings=settings) is True
        attributes = trace.get_tracer_provider().resource.attributes
        assert attributes["service.name"] == "cuga", dict(attributes)
        assert attributes["service.instance.id"] == "instance-7"
        assert attributes["tenant.id"] == "tenant-3"
        assert attributes["service.version"]
        meter_attributes = metrics.get_meter_provider()._sdk_config.resource.attributes
        assert meter_attributes["service.name"] == "cuga"
        """,
        env={**OTLP_ENV, "OTEL_SERVICE_NAME": "from-env"},
    )


@pytest.mark.unit
def test_host_tracer_provider_reused_while_meter_provider_is_created(run_python):
    # Host set only a tracer provider: it is reused untouched, and CUGA still creates the
    # meter provider (metrics = true) because the global one is a proxy.
    run_python(
        """
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.trace import TracerProvider

        from cuga.backend.observability.otel import bootstrap

        host = TracerProvider()
        trace.set_tracer_provider(host)
        assert bootstrap.init_otel(settings=make_settings(otel=True, service_name="svc")) is True
        assert trace.get_tracer_provider() is host
        assert host._active_span_processor._span_processors == ()
        meter_provider = metrics.get_meter_provider()
        assert isinstance(meter_provider, MeterProvider)
        assert meter_provider._sdk_config.resource.attributes["service.name"] == "svc"
        """,
        env=OTLP_ENV,
    )
