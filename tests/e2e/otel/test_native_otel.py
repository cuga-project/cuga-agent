"""Native OTel against a real OpenTelemetry Collector: what CUGA processes send, and what they do not."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from . import collector as collector_module
from . import conftest

pytestmark = [pytest.mark.e2e, pytest.mark.otel_collector]

ENTRY_POINTS = [("sdk.py", "SDK READY"), ("server.py", "SERVER READY")]


def _otel_on(collector, service_name: str) -> dict[str, str]:
    return {
        **collector.env(),
        "DYNACONF_OBSERVABILITY__TRACING": "otel",
        "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": service_name,
    }


def test_the_collector_refuses_requests_without_the_token(collector):
    # So data that arrives also shows that OTEL_EXPORTER_OTLP_HEADERS is used.
    assert collector.post_without_token() == 401


@pytest.mark.parametrize(("script", "ready"), ENTRY_POINTS)
def test_nothing_arrives_with_tracing_off(collector, run_cuga, script, ready):
    # The endpoint and the token are set: whatever CUGA sent would arrive.
    before = collector.count()
    assert ready in run_cuga(script, env=collector.env()).stdout
    collector.settle()
    assert collector.count() == before


@pytest.mark.parametrize(("script", "ready"), ENTRY_POINTS)
def test_a_span_and_a_metric_arrive_with_otel(collector, run_cuga, service_name, script, ready):
    assert ready in run_cuga(script, env=_otel_on(collector, service_name)).stdout
    span = collector.wait_for(lambda: collector.spans(service_name).get("e2e.probe"))
    assert span and span["resource"]["service.name"] == {"stringValue": service_name}
    assert collector.wait_for(
        lambda: any("e2e.probe.count" in r for r in collector.requests("metrics", service_name))
    )


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"DYNACONF_OBSERVABILITY__TRACING": "jaeger"}, "observability.tracing = 'jaeger'"),
        ({"DYNACONF_OBSERVABILITY__OPENLIT": "true"}, "Turn off observability.openlit"),
        (
            {"DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true"},
            "Turn off advanced_features.langfuse_tracing",
        ),
    ],
    ids=["wrong value", "openlit", "langfuse"],
)
def test_wrong_settings_stop_the_server_startup(collector, run_cuga, service_name, env, message):
    command = ("-m", "uvicorn", "cuga.backend.server.main:app", "--host", "127.0.0.1", "--port", "0")
    result = run_cuga(*command, env={**_otel_on(collector, service_name), **env}, exit_code=1, timeout=60)
    assert "ObservabilityConfigError: " in result.stderr and message in result.stderr
    collector.settle()
    assert not collector.requests("traces", service_name)


# case -> the scope and name of each span that holds the content: it must always arrive, with the content only
# when capture is on
LEAKS = {
    "manual": {("cuga", "manual")},
    "mcp": {("fastmcp", "tools/call fail")},
    "mcp_resource": {("fastmcp", "resources/read")},
    "a2a": {("a2a-python-sdk", "a2a.client.transports.jsonrpc.JsonRpcTransport.send_message")},
    "litellm_active_span": {("cuga", "active")},
    "litellm_own_span": {("litellm", "litellm_request")},
    "langsmith": {("langsmith", "ask")},
    "langfuse_after_reload": {("langfuse-sdk", "turn"), ("a-library", "library")},
}


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
@pytest.mark.parametrize("case", LEAKS)
def test_content_arrives_only_with_capture_on(collector, run_cuga, service_name, case, capture):
    env = {
        **_otel_on(collector, service_name),
        "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
        "LANGFUSE_SECRET_KEY": "sk-lf-test",  # pragma: allowlist secret
        "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
    }
    if capture:
        env["DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT"] = "true"
    assert "LEAKED INTO THE ORIGINAL SPANS" in run_cuga("leaks.py", case, env=env).stdout

    def arrived() -> set[tuple[str, str]]:
        return {(span["scope"], name) for name, span in collector.spans(service_name).items()}

    assert collector.wait_for(lambda: LEAKS[case] | {("cuga.e2e", "e2e.probe")} <= arrived()), arrived()
    collector.settle()
    received = "".join(
        r for signal in ("traces", "metrics", "logs") for r in collector.requests(signal, service_name)
    )
    if capture:
        for _, name in LEAKS[case]:
            assert "SECRET" in json.dumps(collector.spans(service_name)[name]), (name, received)
    else:
        assert "SECRET" not in received, received
    if case == "litellm_active_span":
        active = json.dumps(collector.spans(service_name)["active"])
        assert "hidden_params" not in active, active  # a span of CUGA, also with capture on
    if case == "manual":
        span = json.dumps(collector.spans(service_name)["manual"])
        assert '"exception.type"' in span and '"code": 2' in span
        assert ("Traceback" in span) == ("SECRET-VALUE" in span) == capture


def test_a_mounted_mcp_server_leaves_the_address_only_in_a_span_name(collector, run_cuga, service_name):
    # Accepted: span names always stay. So this is not in LEAKS, where nothing may arrive.
    run_cuga("leaks.py", "mcp_resource_mounted", env=_otel_on(collector, service_name))
    assert collector.wait_for(lambda: "e2e.probe" in collector.spans(service_name))
    collector.settle()
    spans = [
        span
        for request in collector.requests("traces", service_name)
        for resource in json.loads(request)["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    ]
    names = {span.pop("name") for span in spans}
    assert {name for name in names if "SECRET" in name} == {
        "delegate static://SECRET-FIXED/file",
        "delegate users://SECRET-ARG/file",
    }
    rest = json.dumps(spans)
    assert "SECRET" not in rest, rest
    assert "fastmcp.delegate.original_uri_template" in rest  # the pattern stays


def test_acp_spans_hold_no_content(collector, run_cuga, service_name):
    # The opposite of LEAKS: this library writes only the name of the method. With capture on, the filter
    # removes nothing, so what arrives is what the library wrote.
    env = {
        **_otel_on(collector, service_name),
        "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": "true",
    }
    assert "NO CONTENT IN THE ORIGINAL SPANS" in run_cuga("leaks.py", "acp", env=env).stdout
    span = collector.wait_for(lambda: collector.spans(service_name).get("acp.notification"))
    assert span and span["scope"] == "acp.telemetry" and "session/update" in json.dumps(span), span
    assert collector.wait_for(lambda: "e2e.probe" in collector.spans(service_name))
    assert "SECRET" not in "".join(collector.requests("traces", service_name))


@pytest.mark.parametrize(
    "name",
    [
        "OTEL_SERVICE_NAME",
        "LANGFUSE_HOST",
        "DYNACONF_OBSERVABILITY__OPENLIT",
        "OPENAI_API_KEY",
        "SETTINGS_TOML_PATH",
    ],
)
def test_cuga_processes_do_not_inherit_the_shell(monkeypatch, tmp_path, name):
    monkeypatch.setenv(name, "from-the-shell")
    assert conftest.child_env(tmp_path).get(name) != "from-the-shell"
    assert conftest.child_env(tmp_path)["ENV_FILE"] == os.devnull


@pytest.mark.parametrize("failures", [0, 2, 3])
def test_the_pull_of_the_image_is_tried_three_times(monkeypatch, failures):
    pulls = []

    def docker(*args, timeout=60):
        if args[0] == "pull":
            pulls.append(args)
        failed = args[0] == "image" or (args[0] == "pull" and len(pulls) <= failures)
        return subprocess.CompletedProcess(args, int(failed), "", "bad gateway")

    monkeypatch.setattr(collector_module, "_docker", docker)
    monkeypatch.setattr(collector_module.shutil, "which", lambda name: name)
    monkeypatch.setattr(collector_module.time, "sleep", lambda seconds: None)
    if failures == 3:
        with pytest.raises(collector_module.CollectorUnavailable, match="bad gateway"):
            collector_module._ensure_image()
    else:
        collector_module._ensure_image()
    assert len(pulls) == min(failures + 1, 3)


@pytest.mark.parametrize(
    ("command", "result", "reason"),
    [
        ("run", subprocess.TimeoutExpired("docker run", 60), "docker run"),
        ("run", (1, "", "no space left"), "no space left"),
        ("logs", subprocess.TimeoutExpired("docker logs", 60), "the collector is not ready"),
        ("port", (1, "", "no such container"), "no such container"),
        ("port", (0, "", ""), "docker port gave no address"),
    ],
)
@pytest.mark.parametrize("cleanup_times_out", [False, True])
def test_a_failed_start_gives_its_reason(monkeypatch, tmp_path, command, result, reason, cleanup_times_out):
    # No Docker needed. The fixture turns CollectorUnavailable into a skip, or a failure in CI.
    results = {"logs": (0, "Everything is ready", ""), command: result}
    if cleanup_times_out:
        results["rm"] = subprocess.TimeoutExpired("docker rm", 60)
    commands = []

    def docker(*args, timeout=60):
        commands.append(args[0])
        if args[0] == "logs" and "port" in commands:
            raise subprocess.TimeoutExpired("docker logs", timeout)  # while the message is built
        outcome = results.get(args[0], (0, "", ""))
        if isinstance(outcome, Exception):
            raise outcome
        return subprocess.CompletedProcess(args, *outcome)

    monkeypatch.setattr(collector_module, "_docker", docker)
    monkeypatch.setattr(collector_module.shutil, "which", lambda name: name)
    with pytest.raises(collector_module.CollectorUnavailable) as error:
        collector_module.OtelCollector(tmp_path).start(timeout=1)
    assert reason in str(error.value) and commands[-1] == "rm"
    assert ("docker logs timed out" in str(error.value)) == (command != "run")
    assert ("cleanup timed out too" in str(error.value)) == cleanup_times_out
