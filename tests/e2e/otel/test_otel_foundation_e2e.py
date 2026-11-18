"""Phase 1 native OTel acceptance (E1-E4), observed at a real OpenTelemetry Collector.

E1: native OTel enabled -> a span and a metric from the global providers reach the collector
    with resource service.name from the setting (SDK init path and server startup path).
E2: default settings -> SDK init and server startup send nothing to the collector.
E3: native OTel + OpenLit, and native OTel + Langfuse tracing -> SDK init and server startup
    fail with the exact configuration error.
E4: Langfuse keys set + langfuse_tracing off -> importing e2b_sandbox installs no Langfuse
    provider and sends nothing to Langfuse.
"""

from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .collector import SCRIPTS_DIR, child_env, describe, provider_report, run_cuga_script

pytestmark = [pytest.mark.e2e, pytest.mark.otel_collector]

CONFLICT_MESSAGE = (
    "Invalid observability configuration: [observability.otel] enabled = true cannot be combined with "
    "[observability] openlit = true (and/or [advanced_features] langfuse_tracing = true). Enable only one. "
    "Override with DYNACONF_OBSERVABILITY__OTEL__ENABLED=false or DYNACONF_OBSERVABILITY__OPENLIT=false / "
    "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING=false."
)

ENTRY_POINTS = [
    pytest.param("sdk_init.py", "E2E_SDK_INITIALIZED", id="sdk-initialize"),
    pytest.param("server_start.py", "E2E_SERVER_STARTED", id="server-lifespan"),
]


def _otel_on(service_name: str, **extra: str) -> dict[str, str]:
    return {
        "DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true",
        "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": service_name,
        # The setting must win over the standard env var.
        "OTEL_SERVICE_NAME": "from-otel-service-name-env",
        "E2E_MARKER": service_name,
        **extra,
    }


# --- E1 ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("script", "ready_line"), ENTRY_POINTS)
def test_e1_enabled_exports_span_and_metric(script, ready_line, otel_collector, service_name, state_dir):
    env = child_env({**otel_collector.otlp_env(), **_otel_on(service_name)}, state_dir=state_dir)
    result = run_cuga_script(script, env)
    assert result.returncode == 0, describe(result)
    assert ready_line in result.stdout, describe(result)

    report = provider_report(result)
    assert report["tracer_provider"] == "TracerProvider", report
    assert report["meter_provider"] == "MeterProvider", report
    assert report["span_processors"] == ["BatchSpanProcessor"], report

    spans = otel_collector.wait_for(lambda: otel_collector.spans(service_name=service_name, name="e2e.probe"))
    assert len(spans) == 1, spans
    (span,) = spans
    assert span.attributes["e2e.marker"] == service_name
    assert span.resource["service.name"] == service_name
    assert span.resource["service.version"]
    assert "agent.id" not in span.resource  # openlit_init's env attributes stay out of native mode
    assert not otel_collector.spans(service_name="from-otel-service-name-env")

    counters = otel_collector.wait_for(
        lambda: otel_collector.metrics(service_name=service_name, name="e2e.probe.count")
    )
    assert counters, otel_collector.metrics(service_name=service_name)
    assert counters[0].data_points[0]["attributes"][0]["value"]["stringValue"] == service_name


def test_e1_metrics_off_exports_spans_only(otel_collector, service_name, state_dir):
    env = child_env(
        {
            **otel_collector.otlp_env(),
            **_otel_on(service_name, DYNACONF_OBSERVABILITY__OTEL__METRICS="false"),
        },
        state_dir=state_dir,
    )
    result = run_cuga_script("sdk_init.py", env)
    assert result.returncode == 0, describe(result)
    assert provider_report(result)["meter_provider"] == "_ProxyMeterProvider"
    assert otel_collector.wait_for(lambda: otel_collector.spans(service_name=service_name, name="e2e.probe"))
    otel_collector.mark()  # let pending writes land
    assert otel_collector.metrics(service_name=service_name) == []


def test_e1_otlp_headers_are_sent(otel_collector, service_name, state_dir):
    """The collector rejects requests without its bearer token: data only arrives if
    OTEL_EXPORTER_OTLP_HEADERS reaches the exporter. Control: a wrong token gets nothing in."""
    wrong = child_env(
        {**otel_collector.otlp_env(token="wrong-token"), **_otel_on(service_name + "-wrong")},
        state_dir=state_dir,
    )
    result = run_cuga_script("sdk_init.py", wrong)
    assert result.returncode == 0, describe(result)
    otel_collector.mark()
    assert otel_collector.spans(service_name=service_name + "-wrong") == []
    assert otel_collector.metrics(service_name=service_name + "-wrong") == []

    right = child_env({**otel_collector.otlp_env(), **_otel_on(service_name)}, state_dir=state_dir)
    result = run_cuga_script("sdk_init.py", right)
    assert result.returncode == 0, describe(result)
    assert otel_collector.wait_for(lambda: otel_collector.spans(service_name=service_name, name="e2e.probe"))


# --- E2 ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("script", "ready_line"), ENTRY_POINTS)
def test_e2_defaults_send_nothing(script, ready_line, otel_collector, service_name, state_dir):
    # Endpoint and token are set, so anything CUGA exported would be accepted.
    env = child_env({**otel_collector.otlp_env(), "E2E_MARKER": service_name}, state_dir=state_dir)
    before = otel_collector.mark()
    result = run_cuga_script(script, env)
    assert result.returncode == 0, describe(result)
    assert ready_line in result.stdout, describe(result)

    report = provider_report(result)
    assert report["tracer_provider"] == "ProxyTracerProvider", report
    assert report["meter_provider"] == "_ProxyMeterProvider", report

    received = otel_collector.requests_since(before, settle=2.0)
    assert received == {"traces": [], "metrics": [], "logs": []}, received


# --- E3 ----------------------------------------------------------------------------------------

CONFLICTS = [
    pytest.param({"DYNACONF_OBSERVABILITY__OPENLIT": "true"}, id="otel+openlit"),
    pytest.param({"DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true"}, id="otel+langfuse_tracing"),
]


@pytest.mark.parametrize("conflict", CONFLICTS)
def test_e3_sdk_initialize_fails_with_exact_message(conflict, otel_collector, service_name, state_dir):
    env = child_env({**otel_collector.otlp_env(), **_otel_on(service_name, **conflict)}, state_dir=state_dir)
    result = run_cuga_script("sdk_init.py", env)
    assert result.returncode != 0, describe(result)
    assert "E2E_SDK_INITIALIZED" not in result.stdout
    assert (
        f"cuga.backend.observability.otel.mode.ObservabilityConfigError: {CONFLICT_MESSAGE}" in result.stderr
    ), describe(result)
    otel_collector.mark()
    assert otel_collector.spans(service_name=service_name) == []


@pytest.mark.parametrize("conflict", CONFLICTS)
def test_e3_server_startup_fails_with_exact_message(conflict, otel_collector, service_name, state_dir):
    """The real server command: uvicorn exits with code 3 when the lifespan raises."""
    env = child_env({**otel_collector.otlp_env(), **_otel_on(service_name, **conflict)}, state_dir=state_dir)
    argv = [
        sys.executable,
        "-m",
        "uvicorn",
        "cuga.backend.server.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
    ]
    result = run_cuga_script(argv, env)
    assert result.returncode == 3, describe(result)
    assert (
        f"cuga.backend.observability.otel.mode.ObservabilityConfigError: {CONFLICT_MESSAGE}\n"
        in result.stderr
    ), describe(result)
    assert "Application startup failed. Exiting." in result.stderr
    assert "Application startup complete" not in result.stderr


# --- E4 ----------------------------------------------------------------------------------------


class _RecordingServer:
    """Stands in for the Langfuse host and records every request path it receives."""

    def __init__(self) -> None:
        paths: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def _record(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                paths.append(f"{self.command} {self.path}")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST = do_PUT = do_PATCH = _record

            def log_message(self, *args) -> None:
                return None

        self.paths = paths
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def langfuse_host():
    server = _RecordingServer()
    yield server
    server.close()


def _langfuse_keys(host: str) -> dict[str, str]:
    return {
        "LANGFUSE_PUBLIC_KEY": "pk-lf-e2e-fake",
        "LANGFUSE_SECRET_KEY": "sk-lf-e2e-fake",
        "LANGFUSE_HOST": host,
        "LANGFUSE_BASE_URL": host,
    }


def test_e4_langfuse_off_installs_no_provider_and_sends_nothing(langfuse_host, state_dir):
    env = child_env(
        {**_langfuse_keys(langfuse_host.url), "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "false"},
        state_dir=state_dir,
    )
    result = run_cuga_script("import_e2b.py", env)
    assert result.returncode == 0, describe(result)
    report = provider_report(result)
    assert report["tracer_provider"] == "ProxyTracerProvider", report
    assert "LangfuseSpanProcessor" not in report["span_processors"]
    assert "E2E_LANGFUSE_CLIENT _NoopLangfuse" in result.stdout
    assert langfuse_host.paths == []


def test_e4_langfuse_off_with_native_otel_exports_only_to_collector(
    langfuse_host, otel_collector, service_name, state_dir
):
    env = child_env(
        {
            **_langfuse_keys(langfuse_host.url),
            "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "false",
            **otel_collector.otlp_env(),
            **_otel_on(service_name),
        },
        state_dir=state_dir,
    )
    # import_e2b.py does not call init_otel itself; run it after the SDK init path.
    code = (
        "import runpy, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
        "from cuga.backend.observability.otel.bootstrap import init_otel\n"
        "assert init_otel() is True\n"
        f"runpy.run_path({str(SCRIPTS_DIR / 'import_e2b.py')!r})\n"
    )
    result = run_cuga_script([sys.executable, "-c", code], env)
    assert result.returncode == 0, describe(result)
    report = provider_report(result)
    assert report["span_processors"] == ["BatchSpanProcessor"], report
    assert otel_collector.wait_for(lambda: otel_collector.spans(service_name=service_name, name="e2e.probe"))
    assert langfuse_host.paths == []


def test_e4_control_langfuse_on_does_send(langfuse_host, state_dir):
    """Control: the same script with langfuse_tracing on installs Langfuse and exports to the host,
    so the empty results above are not caused by a broken observation channel."""
    env = child_env(
        {**_langfuse_keys(langfuse_host.url), "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true"},
        state_dir=state_dir,
    )
    result = run_cuga_script("import_e2b.py", env)
    assert result.returncode == 0, describe(result)
    assert "E2E_LANGFUSE_CLIENT _NoopLangfuse" not in result.stdout
    assert any("/otel/" in p for p in langfuse_host.paths), langfuse_host.paths
