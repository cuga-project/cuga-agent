"""init_otel(): reuse of the host's providers, CUGA's own providers, and what turns it off."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

IMPORTS = """
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from cuga.backend.observability.otel import facade
from cuga.backend.observability.otel.bootstrap import init_otel

def exporters(provider):
    return [type(p.span_exporter).__name__ for p in provider._active_span_processor._span_processors]

def unset():
    names = type(trace.get_tracer_provider()).__name__, type(metrics.get_meter_provider()).__name__
    return names == ("ProxyTracerProvider", "_ProxyMeterProvider")
"""


def test_creates_global_providers_once(run_python, otel_on):
    run_python(
        IMPORTS
        + """
assert init_otel() is True
tracer_provider, meter_provider = trace.get_tracer_provider(), metrics.get_meter_provider()
assert isinstance(tracer_provider, TracerProvider) and isinstance(meter_provider, MeterProvider)
assert exporters(tracer_provider) == ["SafeSpanExporter"]
for resource in (tracer_provider.resource, meter_provider._sdk_config.resource):
    assert resource.attributes["service.name"] == "cuga"
    assert resource.attributes["service.version"]
    assert resource.attributes["service.instance.id"] == "i-7"
    assert resource.attributes["tenant.id"] == "t-3"
    assert resource.attributes["team"] == "obs"

assert init_otel() is True
assert trace.get_tracer_provider() is tracer_provider
assert exporters(tracer_provider) == ["SafeSpanExporter"]
with facade.get_tracer().start_as_current_span("probe") as span:
    assert span.is_recording()
assert facade.get_meter() is not None
""",
        {
            **otel_on,
            "DYNACONF_SERVICE__INSTANCE_ID": "i-7",
            "DYNACONF_SERVICE__TENANT_ID": "t-3",
            "OTEL_RESOURCE_ATTRIBUTES": "team=obs",
        },
    )


def test_concurrent_first_calls_create_one_provider_of_each_kind(run_python, otel_on):
    run_python(
        IMPORTS
        + """
import threading
import time

created = []

def count(cls):
    original = cls.__init__
    def __init__(self, *args, **kwargs):
        created.append(cls.__name__)
        time.sleep(0.05)  # widen the window for a second creator
        original(self, *args, **kwargs)
    cls.__init__ = __init__

count(TracerProvider)
count(MeterProvider)
barrier, results = threading.Barrier(16), []

def first_call():
    barrier.wait()
    active = init_otel()
    results.append((active, facade.get_tracer() is not None, facade.get_meter() is not None))

threads = [threading.Thread(target=first_call) for _ in range(16)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
assert results == [(True, True, True)] * 16, results
assert sorted(created) == ["MeterProvider", "TracerProvider"], created
""",
        otel_on,
    )


def test_host_providers_are_used_unchanged(run_python, otel_on):
    result = run_python(
        IMPORTS
        + """
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
resource = Resource.create({"service.name": "host-app"})
host = TracerProvider(resource=resource)
host.add_span_processor(SimpleSpanProcessor(spans))
trace.set_tracer_provider(host)
host_meter = MeterProvider(resource=resource, metric_readers=[reader])
metrics.set_meter_provider(host_meter)

assert init_otel() is True
assert trace.get_tracer_provider() is host and metrics.get_meter_provider() is host_meter
assert exporters(host) == ["InMemorySpanExporter"]
facade.get_tracer().start_span("probe").end()
facade.get_meter().create_counter("probe").add(1)
(span,) = spans.get_finished_spans()
assert span.resource.attributes["service.name"] == "host-app"
assert "service.version" not in span.resource.attributes
assert len(reader.get_metrics_data().resource_metrics) == 1
""",
        # The host's exporters may speak gRPC, so there is no protocol warning.
        {**otel_on, "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"},
    )
    assert "ignores OTEL_EXPORTER" not in result.stderr
    for kind in ("tracer", "meter"):
        assert f"uses the {kind} provider that the host application or a library set" in result.stderr
    (warning,) = [line for line in result.stderr.splitlines() if "uses the tracer provider" in line]
    assert "WARNING" in warning and "does not filter it: its spans can carry private text" in warning


HOST_PROVIDER = "trace.set_tracer_provider(TracerProvider())\n"


@pytest.mark.parametrize(
    ("capture", "host", "removed", "sent"),
    [
        ("false", "", 1, 0),
        ("true", "", 0, 1),
        ("false", HOST_PROVIDER, 0, 0),
        ("true", HOST_PROVIDER, 0, 0),
    ],
    ids=["capture off", "capture on", "host provider", "host provider, capture on"],
)
def test_startup_log_says_what_happens_to_private_text(run_python, otel_on, capture, host, removed, sent):
    result = run_python(
        IMPORTS + host + "assert init_otel() is True and init_otel() is True",
        {**otel_on, "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": capture},
    )
    lines = [line for line in result.stderr.splitlines() if "removes known private text" in line]
    assert len(lines) == removed, result.stderr
    for line in lines:
        assert "INFO" in line and "including those of other libraries" in line
        assert "observability.otel.capture_message_content = true" in line
    lines = [line for line in result.stderr.splitlines() if "sends prompts, answers and tool data" in line]
    assert len(lines) == sent, result.stderr
    for line in lines:
        assert "WARNING" in line and "request headers with access tokens" in line


@pytest.mark.parametrize("metrics_on", ["true", "false"])
@pytest.mark.parametrize(
    "hosts", [(), ("tracer",), ("meter",), ("tracer", "meter")], ids=lambda h: "+".join(h) or "none"
)
def test_the_log_says_which_data_cuga_does_not_send(run_python, otel_on, hosts, metrics_on):
    setup = {
        "tracer": "trace.set_tracer_provider(TracerProvider())\n",
        "meter": "metrics.set_meter_provider(MeterProvider())\n",
    }
    result = run_python(
        IMPORTS + "".join(setup[kind] for kind in hosts) + "assert init_otel() is True",
        {**otel_on, "DYNACONF_OBSERVABILITY__OTEL__METRICS": metrics_on},
    )
    no_spans = "CUGA itself sends no spans to OTEL_EXPORTER_OTLP_ENDPOINT" in result.stderr
    no_metrics = "CUGA itself sends no metrics to OTEL_EXPORTER_OTLP_ENDPOINT" in result.stderr
    assert no_spans == ("tracer" in hosts), result.stderr
    # With metrics off, CUGA uses no meter provider, so there is nothing to say about the host's.
    assert no_metrics == ("meter" in hosts and metrics_on == "true"), result.stderr


def test_missing_meter_provider_is_created_next_to_the_hosts_tracer_provider(run_python, otel_on):
    run_python(
        IMPORTS
        + """
host = TracerProvider()
trace.set_tracer_provider(host)
assert init_otel() is True
assert trace.get_tracer_provider() is host and exporters(host) == []
assert isinstance(metrics.get_meter_provider(), MeterProvider)
""",
        otel_on,
    )


@pytest.mark.parametrize("value", ["false", "off"])
def test_metrics_off(run_python, otel_on, value):
    # "off" as CUGA itself reads it from the variable.
    run_python(
        IMPORTS
        + """
assert init_otel() is True
assert facade.get_tracer() is not None and facade.get_meter() is None
assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
""",
        {**otel_on, "DYNACONF_OBSERVABILITY__OTEL__METRICS": value},
        env_at_import=value == "off",
    )


@pytest.mark.parametrize(
    "env",
    [{"DYNACONF_OBSERVABILITY__TRACING": "off"}, {"OTEL_SDK_DISABLED": "TRUE"}],
    ids=["off", "disabled"],
)
def test_off_creates_nothing(run_python, otel_on, env):
    run_python(
        IMPORTS
        + """
assert init_otel() is False
assert unset() and not facade.is_enabled()
assert facade.get_tracer() is None and facade.get_meter() is None
""",
        {**otel_on, **env},
    )


def test_missing_package_gives_the_install_hint_and_leaves_no_provider(run_python, otel_on):
    run_python(
        IMPORTS
        + """
import sys

# None makes the import fail. The metric exporter is the last package that is needed.
name = "opentelemetry.exporter.otlp.proto.http.metric_exporter"
sys.modules[name] = None
try:
    init_otel()
except ImportError as e:
    assert "pip install 'cuga[otel]'" in str(e), e
else:
    raise AssertionError("no ImportError")
assert unset() and not facade.is_enabled()

del sys.modules[name]
assert init_otel() is True
assert exporters(trace.get_tracer_provider()) == ["SafeSpanExporter"]
""",
        otel_on,
    )


@pytest.mark.parametrize(
    ("protocol_env", "expected"),
    [
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, ["PROTOCOL=grpc: traces", "PROTOCOL=grpc: metrics"]),
        ({"OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/json"}, ["METRICS_PROTOCOL=http/json: metrics"]),
        (
            {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf"},
            ["OTLP_PROTOCOL=grpc: metrics"],
        ),
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, []),
    ],
)
def test_other_protocols_log_a_warning(run_python, otel_on, protocol_env, expected):
    result = run_python(IMPORTS + "assert init_otel() is True", {**otel_on, **protocol_env})
    lines = [line for line in result.stderr.splitlines() if "ignores OTEL_EXPORTER" in line]
    assert len(lines) == len(expected), result.stderr
    for line, text in zip(lines, expected):
        assert "WARNING" in line and text in line


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("OTEL_METRIC_EXPORT_INTERVAL", "0"),  # the reader fails
        (
            "OTEL_METRICS_EXEMPLAR_FILTER",
            "invalid",
        ),  # the provider fails, after the reader started its thread
    ],
)
def test_failed_metrics_setup_leaves_no_thread_and_names_cuga(run_python, otel_on, name, value):
    run_python(
        IMPORTS
        + """
import os, threading

before = threading.active_count()
for _ in range(2):
    try:
        init_otel()
    except RuntimeError as e:
        assert "CUGA could not set up native OTel" in str(e), e
    else:
        raise AssertionError("no error")
    assert unset() and not facade.is_enabled()
    assert threading.active_count() == before, threading.enumerate()
"""
        + f"""
del os.environ[{name!r}]
assert init_otel() is True
assert isinstance(metrics.get_meter_provider(), MeterProvider)
""",
        {**otel_on, name: value},
    )


@pytest.mark.parametrize("raced", [("tracer",), ("meter",), ("tracer", "meter")], ids="+".join)
def test_a_provider_that_the_host_sets_during_the_setup_is_reused(run_python, otel_on, raced):
    result = run_python(
        IMPORTS
        + f"raced = {raced!r}"
        + """
import threading

hosts = {"tracer": TracerProvider(), "meter": MeterProvider()}
unused = []

def host_is_faster(module, kind):
    original = getattr(module, f"set_{kind}_provider")
    def set_provider(provider):
        original(hosts[kind])
        unused.append(provider)
        original(provider)
    setattr(module, f"set_{kind}_provider", set_provider)

for kind in raced:
    host_is_faster({"tracer": trace, "meter": metrics}[kind], kind)
before = threading.active_count()
assert init_otel() is True
assert len(unused) == len(raced)
installed = {"tracer": trace.get_tracer_provider(), "meter": metrics.get_meter_provider()}
for kind, provider in installed.items():
    assert (provider is hosts[kind]) == (kind in raced), (kind, provider)
# Each provider of CUGA has one worker thread; those of the unused ones have ended.
assert threading.active_count() == before + 2 - len(raced), threading.enumerate()
""",
        otel_on,
    )
    for kind in ("tracer", "meter"):
        reused = f"uses the {kind} provider that the host application or a library set" in result.stderr
        assert reused == (kind in raced), result.stderr
    assert ("removes known private text" in result.stderr) == ("tracer" not in raced)
