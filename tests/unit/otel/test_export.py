"""What leaves the process, as received by a local OTLP endpoint."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

RECEIVER = """
import os, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

received = {}  # path -> bodies

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        received.setdefault(self.path, []).append(body)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass

server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{server.server_port}"
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = URL

def scopes():
    # scope name -> spans that CUGA's exporter sent
    found = {}
    for body in received.get("/v1/traces", []):
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                found.setdefault(scope.scope.name, []).extend(scope.spans)
    return found

from opentelemetry import trace
from cuga.backend.observability.otel import facade
from cuga.backend.observability.otel.bootstrap import init_otel
assert init_otel() is True
provider = trace.get_tracer_provider()
"""


def test_library_spans_are_sent_without_exception_text(run_python, otel_on):
    run_python(
        RECEIVER
        + """
import asyncio
from fastmcp import Client, FastMCP
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

others = InMemorySpanExporter()
provider.add_span_processor(SimpleSpanProcessor(others))
mcp = FastMCP("guidelines")

@mcp.tool
def get_guidelines(task: str) -> str:
    raise ValueError("SECRET-EXC could not handle: " + task)

async def call():
    async with Client(mcp) as client:
        await client.call_tool("get_guidelines", {"task": "SECRET-QUESTION"})

try:
    asyncio.run(call())
except Exception as e:
    assert "SECRET-QUESTION" in str(e)
else:
    raise AssertionError("the tool did not fail")
provider.force_flush()

assert not [b for bodies in received.values() for b in bodies if b"SECRET" in b or b"Traceback" in b]
failed = [s for spans in scopes().values() for s in spans if s.status.code == s.status.STATUS_CODE_ERROR]
assert {s.name for s in failed} >= {"tools/call get_guidelines"}, scopes()
assert not any(s.status.message for s in failed)
types = {a.value.string_value for s in failed for e in s.events for a in e.attributes if a.key == "exception.type"}
assert types, failed

# Only the export is filtered: another span processor still sees the original spans.
assert any("SECRET-QUESTION" in (s.status.description or "") for s in others.get_finished_spans())
""",
        otel_on,
    )


def test_exception_text_in_span_attributes_is_removed(run_python, otel_on):
    run_python(
        RECEIVER
        + """
from opentelemetry.trace import Link

tracer = facade.get_tracer()
with tracer.start_as_current_span("parent") as parent:
    link = Link(parent.get_span_context())
    span = tracer.start_span("probe", links=[link], attributes={"error.type": "ValueError", "kept": 1})
    for key in ("exception.message", "exception.stacktrace", "error.message"):
        span.set_attribute(key, "SECRET")
    span.add_event("note", {"kept": True})
    span.end()
provider.force_flush()

(sent,) = [s for s in scopes()["cuga"] if s.name == "probe"]
assert {a.key for a in sent.attributes} == {"error.type", "kept"}
assert [e.name for e in sent.events] == ["note"] and sent.events[0].attributes[0].key == "kept"
assert len(sent.links) == 1 and sent.parent_span_id and sent.end_time_unix_nano
""",
        otel_on,
    )


def test_langfuse_spans_go_to_langfuse_only(run_python, otel_on):
    # A reload can turn on the old Langfuse switch next to native OTel (accepted, with a warning).
    run_python(
        RECEIVER
        + """
from cuga.config import settings
settings.set("advanced_features.langfuse_tracing", True)
assert init_otel() is True

from langfuse import Langfuse
langfuse = Langfuse(public_key="pk-lf-test", secret_key="sk-lf-test", base_url=URL)
with langfuse.start_as_current_observation(name="turn", input="SECRET-PROMPT", output="SECRET-ANSWER"):
    facade.get_tracer().start_span("probe").end()
langfuse.flush()
provider.force_flush()

(langfuse_path,) = [path for path in received if "langfuse" in path or "/api/public/otel" in path]
assert any(b"SECRET-PROMPT" in body for body in received[langfuse_path])
assert set(scopes()) == {"cuga"}, scopes()
assert not any(b"SECRET" in body for body in received["/v1/traces"])
""",
        otel_on,
    )


LITELLM = """
import litellm
from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig

litellm.callbacks = [OpenTelemetry(config=OpenTelemetryConfig(exporter="in_memory"))]
litellm.completion(
    model="gpt-4o", messages=[{"role": "user", "content": "SECRET-PROMPT"}], mock_response="SECRET-ANSWER"
)
"""
LANGSMITH = """
from langsmith import Client, traceable
from langsmith.run_helpers import tracing_context

@traceable(run_type="llm")
def ask(prompt):
    return "SECRET-ANSWER"

client = Client(api_url="http://127.0.0.1:9", api_key="test", tracing_mode="otel")
with tracing_context(enabled=True, client=client):
    ask("SECRET-PROMPT")
client.flush()
"""


@pytest.mark.parametrize(
    ("product", "scope", "env"),
    [
        (LANGSMITH, "langsmith", {}),
        (LITELLM, "litellm", {}),
        (LITELLM, "renamed", {"OTEL_TRACER_NAME": "renamed"}),
    ],
    ids=["langsmith", "litellm", "litellm renamed"],
)
def test_spans_of_other_tracing_products_are_not_sent(run_python, otel_on, product, scope, env):
    run_python(
        RECEIVER
        + """
import time
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

others = InMemorySpanExporter()
provider.add_span_processor(SimpleSpanProcessor(others))
"""
        + product
        + f"""
def recorded():
    return [s for s in others.get_finished_spans() if s.instrumentation_scope.name == {scope!r}]

deadline = time.monotonic() + 20  # both products write their spans in a background thread
while not recorded() and time.monotonic() < deadline:
    time.sleep(0.05)
facade.get_tracer().start_span("probe").end()
provider.force_flush()

# The product really wrote the prompt to CUGA's provider.
assert any("SECRET-PROMPT" in str(dict(s.attributes)) for s in recorded()), others.get_finished_spans()
assert set(scopes()) == {{"cuga"}}, scopes()
assert not any(b"SECRET" in body for body in received["/v1/traces"])
""",
        {**otel_on, **env},
    )


def test_langfuse_data_on_other_spans_is_removed(run_python, otel_on):
    run_python(
        RECEIVER
        + """
from langfuse import Langfuse, propagate_attributes
langfuse = Langfuse(public_key="pk-lf-test", secret_key="sk-lf-test", base_url=URL)
library = trace.get_tracer("a-library")
with propagate_attributes(
    trace_name="SECRET-NAME", user_id="SECRET-USER", session_id="SECRET-SESSION", metadata={"k": "SECRET-META"}
):
    marked = library.start_span("marked", attributes={"kept": 1})
    assert marked.attributes["user.id"] == "SECRET-USER" and "langfuse.trace.name" in marked.attributes
    marked.end()
library.start_span("from the host", attributes={"user.id": "u1", "session.id": "s1"}).end()
provider.force_flush()

sent = {s.name: {a.key for a in s.attributes} for s in scopes()["a-library"]}
assert sent == {"marked": {"kept"}, "from the host": {"user.id", "session.id"}}, sent
assert not any(b"SECRET" in body for body in received["/v1/traces"])
""",
        otel_on,
    )


def test_nested_exceptions_leave_only_their_type(run_python, otel_on):
    # The stack trace of a group, a cause or a note repeats the text of every nested exception.
    run_python(
        RECEIVER
        + """
def chained():
    try:
        raise KeyError("SECRET-CAUSE")
    except KeyError as cause:
        error = RuntimeError("SECRET-OUTER")
        error.__notes__ = ["SECRET-NOTE"]
        raise error from cause

class Group(Exception):
    def __str__(self):
        return "SECRET-GROUP: " + "; ".join(str(e) for e in self.args[0])

def grouped():
    raise Group([ValueError("SECRET-INNER")])

for name, fail in (("chained", chained), ("grouped", grouped)):
    try:
        with trace.get_tracer("another-library").start_as_current_span(name):
            fail()
    except Exception:
        pass
provider.force_flush()

assert not any(b"SECRET" in body or b"Traceback" in body for body in received["/v1/traces"])
types = {
    s.name: a.value.string_value
    for s in scopes()["another-library"] for e in s.events for a in e.attributes if a.key == "exception.type"
}
assert types["chained"] == "RuntimeError" and types["grouped"].endswith("Group"), types
""",
        otel_on,
    )


def test_exporter_calls_and_harmless_spans_pass_through():
    # A FAILURE that is reported as SUCCESS would hide lost data; force_flush and shutdown must arrive.
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Link, SpanKind

    from cuga.backend.observability.otel.export import SafeSpanExporter

    finished, calls = InMemorySpanExporter(), []

    class Exporter:
        def export(self, spans):
            calls.append(("export", spans))
            return SpanExportResult.FAILURE

        def force_flush(self, timeout_millis):
            calls.append(("force_flush", timeout_millis))
            return False

        def shutdown(self):
            calls.append(("shutdown", None))

    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(finished))
    tracer = provider.get_tracer("lib", "1.2")
    with tracer.start_as_current_span("parent") as parent:
        link = Link(parent.get_span_context(), {"n": 1})
        with tracer.start_as_current_span("child", kind=SpanKind.CLIENT, links=[link]) as child:
            child.set_attribute("list", ["a", "b"])
            child.add_event("event", {"x": 1.5})
    spans = finished.get_finished_spans()

    exporter = SafeSpanExporter(Exporter())
    assert exporter.export(spans) is SpanExportResult.FAILURE
    assert exporter.force_flush(7) is False
    exporter.shutdown()
    assert [name for name, _ in calls] == ["export", "force_flush", "shutdown"] and calls[1][1] == 7
    assert encode_spans(calls[0][1]).SerializeToString() == encode_spans(spans).SerializeToString()
