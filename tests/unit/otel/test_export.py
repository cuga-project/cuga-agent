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
assert set(scopes()) == {"fastmcp", "mcp-python-sdk"}  # the allowed list finds their spans by these names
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


def test_the_client_id_and_the_addresses_that_fastmcp_writes_are_removed(run_python, otel_on):
    # An authenticated caller reads a fixed address, then a template that fails.
    run_python(
        RECEIVER
        + """
import asyncio
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

originals = InMemorySpanExporter()
provider.add_span_processor(SimpleSpanProcessor(originals))
mcp = FastMCP("files")

@mcp.resource("static://SECRET-FIXED")
def fixed() -> str:
    return "text"

@mcp.resource("users://{name}/file")
def file(name: str) -> str:
    raise ValueError("SECRET-EXC " + name)

async def read():
    token = AccessToken(token="SECRET-TOKEN", client_id="SECRET-CLIENT", scopes=["read"])
    auth_context_var.set(AuthenticatedUser(token))
    await mcp.read_resource("static://SECRET-FIXED")
    try:
        await mcp.read_resource("users://SECRET-ARG/file")
    except Exception as e:
        assert "SECRET-ARG" in str(e), e
    else:
        raise AssertionError("the resource did not fail")

asyncio.run(read())
provider.force_flush()

written = {(k, str(v)) for s in originals.get_finished_spans() for k, v in s.attributes.items()}
assert written >= {
    ("enduser.id", "SECRET-CLIENT"),
    ("fastmcp.component.key", "resource:static://SECRET-FIXED@"),
    ("mcp.resource.uri", "static://SECRET-FIXED"),
    ("mcp.resource.uri", "users://SECRET-ARG/file"),
}, written
assert [s.name for s in scopes()["fastmcp"]] == ["resources/read"] * 2, scopes()
assert not [b for bodies in received.values() for b in bodies if b"SECRET" in b or b"Traceback" in b]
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


# The real libraries, with a model server that answers with real content. Each one records a parent and a
# child span through CUGA's provider.
MODEL_SERVER = """
import json, time

class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        answer = {
            "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o",
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "SECRET-ANSWER"}}
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        }
        status = 200
        if "fail" in self.path:
            status, answer = 400, {"error": {"message": "SECRET-ERROR", "type": "invalid_request_error"}}
        body = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Provider", "SECRET-HEADER")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

model_server = HTTPServer(("127.0.0.1", 0), Model)
threading.Thread(target=model_server.serve_forever, daemon=True).start()
MODEL_URL = f"http://127.0.0.1:{model_server.server_port}/v1"
MESSAGES = [{"role": "user", "content": "SECRET-PROMPT"}]
HEADERS = {"Authorization": "Bearer SECRET-TOKEN"}
"""
# litellm reads the name of its tracer (OTEL_TRACER_NAME) at its import, and it is loaded already.
READ_TRACER_NAME = """
import importlib, litellm.integrations.opentelemetry
importlib.reload(litellm.integrations.opentelemetry)
"""
LITELLM = (
    READ_TRACER_NAME
    + """
import litellm
from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig

litellm.callbacks = [OpenTelemetry(config=OpenTelemetryConfig(exporter="in_memory"))]
for url in (MODEL_URL, MODEL_URL + "/fail"):
    try:
        litellm.completion(
            model="openai/gpt-4o", messages=MESSAGES, api_base=url, api_key="SECRET-KEY",
            extra_headers=HEADERS, user="SECRET-USER", metadata={"note": "SECRET-NOTE"},
        )
    except litellm.BadRequestError:
        assert "fail" in url
"""
)
LANGSMITH = """
import openai
from langsmith import Client, traceable
from langsmith.run_helpers import tracing_context
from langsmith.wrappers import wrap_openai

@traceable(run_type="chain", tags=["SECRET-TAG"], metadata={"note": "SECRET-NOTE"})
def turn(question):
    for url in (MODEL_URL, MODEL_URL + "/fail"):
        model = wrap_openai(openai.OpenAI(base_url=url, api_key="SECRET-KEY", max_retries=0))
        try:
            model.chat.completions.create(
                model="gpt-4o", messages=MESSAGES, stop=["SECRET-STOP"], extra_headers=HEADERS,
                extra_body={"note": "SECRET-BODY"}, extra_query={"note": "SECRET-QUERY"},
            )
        except openai.BadRequestError:
            assert "fail" in url
    return "SECRET-ANSWER"

client = Client(api_url="http://127.0.0.1:9", api_key="SECRET-KEY", tracing_mode="otel")
with tracing_context(enabled=True, client=client):
    turn("SECRET-QUESTION")
client.flush()
"""
# A reload can turn on the old Langfuse switch next to native OTel (accepted, with a warning).
LANGFUSE = """
from cuga.config import settings
settings.set("advanced_features.langfuse_tracing", True)
assert init_otel() is True

from langfuse import Langfuse, propagate_attributes
langfuse = Langfuse(public_key="pk-lf-test", secret_key="SECRET-KEY", base_url=URL)
with propagate_attributes(user_id="SECRET-USER", session_id="SECRET-SESSION", tags=["SECRET-TAG"]):
    with langfuse.start_as_current_observation(name="turn", input="SECRET-QUESTION", metadata={"a": "SECRET-NOTE"}):
        try:
            with langfuse.start_as_current_observation(
                as_type="generation", name="answer", model="gpt-4o", input=MESSAGES, output="SECRET-ANSWER",
                model_parameters={"stop": "SECRET-STOP"}, usage_details={"input": 3, "output": 4},
                status_message="SECRET-STATUS",
            ):
                raise ValueError("SECRET-ERROR")
        except ValueError:
            pass
langfuse.flush()
"""
TOKENS = {"gen_ai.usage.input_tokens": 3, "gen_ai.usage.output_tokens": 4}
# What each product must have written on its original spans. Without this, a "nothing arrived" proves nothing.
IN_LITELLM = ["PROMPT", "ANSWER", "USER", "TOKEN", "HEADER", "ERROR"]
IN_LANGSMITH = ["QUESTION", "PROMPT", "ANSWER", "TOKEN", "ERROR", "NOTE", "TAG", "STOP", "BODY", "QUERY"]
IN_LANGFUSE = ["QUESTION", "PROMPT", "ANSWER", "ERROR", "NOTE", "TAG", "STOP", "USER", "SESSION", "STATUS"]


@pytest.mark.parametrize(
    ("product", "env", "scope", "parent", "child", "span_with_tokens", "expected", "written"),
    [
        pytest.param(
            LITELLM, {}, "litellm", "litellm_request", "raw_gen_ai_request", "litellm_request",
            {"gen_ai.request.model": "gpt-4o", "gen_ai.response.model": "gpt-4o", **TOKENS},
            IN_LITELLM, id="litellm",
        ),
        pytest.param(
            LITELLM, {"OTEL_TRACER_NAME": "renamed"}, "renamed", "litellm_request", "raw_gen_ai_request",
            "litellm_request", {"gen_ai.request.model": "gpt-4o", **TOKENS}, IN_LITELLM,
            id="litellm renamed",
        ),
        pytest.param(
            LANGSMITH, {}, "langsmith", "turn", "ChatOpenAI", "ChatOpenAI",
            {"gen_ai.request.model": "gpt-4o", "gen_ai.response.model": "gpt-4o", **TOKENS},
            IN_LANGSMITH, id="langsmith",
        ),
        pytest.param(
            LANGFUSE, {}, "langfuse-sdk", "turn", "answer", "answer",
            {
                "langfuse.observation.model.name": "gpt-4o",
                "langfuse.observation.usage_details": '{"input": 3, "output": 4}',
            },
            IN_LANGFUSE, id="langfuse",
        ),
    ],
)  # fmt: skip
@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
def test_spans_of_other_tracing_products_arrive_and_their_content_follows_the_setting(
    run_python, otel_on, product, env, scope, parent, child, span_with_tokens, expected, written, capture
):
    run_python(
        RECEIVER
        + MODEL_SERVER
        + """
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

originals = InMemorySpanExporter()
provider.add_span_processor(SimpleSpanProcessor(originals))
"""
        + product
        + f"""
scope, parent, child, with_tokens, expected = {(scope, parent, child, span_with_tokens, expected)!r}
written = {["SECRET-" + name for name in written]!r}
capture = {capture}
"""
        + """
def recorded():
    return [s for s in originals.get_finished_spans() if s.instrumentation_scope.name == scope]

def missing():
    text = " ".join(s.to_json() for s in recorded())
    return [secret for secret in written if secret not in text]

deadline = time.monotonic() + 20  # litellm and LangSmith write their spans in a background thread
while not (
    {parent, child} <= {s.name for s in recorded()}
    and any(s.status.status_code.name == "ERROR" for s in recorded())
    and not missing()
) and time.monotonic() < deadline:
    time.sleep(0.05)
provider.force_flush()

# The product really wrote private text on both spans.
for name in (parent, child):
    assert any("SECRET" in s.to_json() for s in recorded() if s.name == name), (name, recorded())
assert not missing(), missing()

spans = scopes()[scope]
assert len(spans) == len(recorded())  # none is lost
if capture:
    # Nothing is lost: each span arrives with every attribute, event and status text that the product wrote.
    before = {s.context.span_id: s for s in recorded()}
    for s in spans:
        original = before[int.from_bytes(s.span_id, "big")]
        assert {a.key for a in s.attributes} == set(original.attributes), s.name
        assert [{a.key for a in e.attributes} for e in s.events] == [set(e.attributes) for e in original.events]
        assert s.status.message == (original.status.description or "")
    assert all(any("SECRET" in str(s) for s in spans if s.name == name) for name in (parent, child)), spans
else:
    leaks = {(s.name, a.key) for s in spans for a in s.attributes if "SECRET" in str(a.value)}
    assert not leaks, leaks
    assert not any(b"SECRET" in body or b"Traceback" in body for body in received["/v1/traces"])
parents = {s.span_id for s in spans if s.name == parent}
assert any(s.parent_span_id in parents for s in spans if s.name == child)
sent = [
    {a.key: a.value.int_value or a.value.string_value for a in s.attributes} for s in spans if s.name == with_tokens
]
assert any(expected.items() <= attributes.items() for attributes in sent), sent
""",
        {**otel_on, **env, "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": str(capture).lower()},
    )


def test_content_that_litellms_weave_callback_writes_is_removed(run_python, otel_on):
    # This callback always creates its own span, also inside an active one, and no span for the raw request.
    run_python(
        RECEIVER
        + MODEL_SERVER
        + """
import litellm
from litellm.integrations.opentelemetry import OpenTelemetryConfig
from litellm.integrations.weave.weave_otel import WeaveOtelLogger
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

originals = InMemorySpanExporter()
provider.add_span_processor(SimpleSpanProcessor(originals))
litellm.callbacks = [WeaveOtelLogger(config=OpenTelemetryConfig(exporter="in_memory"))]
for url in (MODEL_URL, MODEL_URL + "/fail"):
    try:
        litellm.completion(
            model="openai/gpt-4o", messages=MESSAGES, api_base=url, api_key="SECRET-KEY",
            extra_headers=HEADERS, user="SECRET-USER", metadata={"session_id": "SECRET-SESSION"},
        )
    except litellm.BadRequestError:
        assert "fail" in url

def recorded():
    return [s for s in originals.get_finished_spans() if s.instrumentation_scope.name == "litellm"]

deadline = time.monotonic() + 20  # litellm writes in the background
while {s.status.status_code.name for s in recorded()} != {"OK", "ERROR"} and time.monotonic() < deadline:
    time.sleep(0.05)
provider.force_flush()

text = " ".join(s.to_json() for s in recorded())
missing = [
    name for name in ("PROMPT", "ANSWER", "USER", "SESSION", "ERROR") if "SECRET-" + name not in text
]
assert not missing and "output.value" in text, (missing, text)

spans = scopes()["litellm"]
assert len(spans) == len(recorded()) == 2
leaks = {(s.name, a.key) for s in spans for a in s.attributes if "SECRET" in str(a.value)}
assert not leaks, leaks
assert not any(b"SECRET" in body or b"Traceback" in body for body in received["/v1/traces"])
assert all(any(a.key == "llm.model_name" for a in s.attributes) for s in spans), spans
""",
        otel_on,
    )


OTEL_CALLBACK = "OpenTelemetry(config=config)"
LANGTRACE_CALLBACK = 'OpenTelemetry(config=config, callback_name="langtrace")'
ARIZE_CALLBACK = 'ArizeLogger(config=config, callback_name="arize")'


@pytest.mark.parametrize(
    ("callback", "tracer_name", "last_written", "secrets", "kept"),
    [
        pytest.param(
            OTEL_CALLBACK, tracer_name, "gen_ai.completion.0.function_call.arguments", ["SECRET-TOOL"],
            {
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.usage.input_tokens": 10,
                "gen_ai.usage.output_tokens": 20,
                "llm.request.functions.0.name": "lookup",
                "gen_ai.completion.0.function_call.name": "lookup",
            },
            id=tracer_name,
        )
        for tracer_name in ("litellm", "cuga")
    ]
    + [
        pytest.param(
            LANGTRACE_CALLBACK, "litellm", "llm.usage.total_tokens", ["SECRET-STOP"],
            {
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.usage.prompt_tokens": 10,
                "gen_ai.usage.completion_tokens": 20,
            },
            id="langtrace callback",
        ),
        pytest.param(
            ARIZE_CALLBACK, "litellm", "llm.response.cost", ["SECRET-TOOL", "SECRET-STOP", "SECRET-SESSION"],
            {
                "llm.model_name": "gpt-4o",
                "llm.token_count.prompt": 10,
                "llm.token_count.completion": 20,
                "llm.tools.0.name": "lookup",
                "llm.output_messages.0.message.tool_calls.0.tool_call.function.name": "lookup",
            },
            id="arize callback",
        ),
    ],
)  # fmt: skip
def test_content_that_litellm_writes_on_the_active_span_is_removed(
    run_python, otel_on, callback, tracer_name, last_written, secrets, kept
):
    # By default litellm creates no span inside an active one: it writes on that span instead.
    # OTEL_TRACER_NAME renames litellm's scope, also to CUGA's.
    run_python(
        RECEIVER
        + f"""
last_written = {{"success": {last_written!r}, "failure": "error.stack_trace"}}
secrets, kept = {["SECRET-PROMPT", "SECRET-USER", *secrets]!r}, {kept!r}
"""
        + READ_TRACER_NAME
        + f"assert litellm.integrations.opentelemetry.LITELLM_TRACER_NAME == {tracer_name!r}"
        + """
import asyncio, time
import litellm
from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig

from litellm.integrations.arize.arize import ArizeLogger

config = OpenTelemetryConfig(exporter="in_memory")
litellm.callbacks = [CALLBACK]
function = {"name": "lookup", "description": "SECRET-TOOL", "parameters": {"type": "object", "properties": {}}}
call = {"id": "1", "type": "function", "function": {"name": "lookup", "arguments": '{"a": "SECRET-ARGUMENT"}'}}
request = {
    "model": "gpt-4o",
    "messages": [{"role": "system", "content": "SECRET-SYSTEM"}, {"role": "user", "content": "SECRET-PROMPT"}],
    "tools": [{"type": "function", "function": function}],
    "user": "SECRET-USER",
    "stop": ["SECRET-STOP"],
}
METADATA = {"session_id": "SECRET-SESSION"}  # litellm changes the dictionary: each call needs its own
answers = {
    "success": {"mock_response": "SECRET-ANSWER", "mock_tool_calls": [call]},
    "failure": {"mock_response": Exception("SECRET-ERROR")},
}

def written(span, outcome):
    return last_written[outcome] in span.attributes

def check_written(span, outcome):
    text = str([dict(span.attributes)] + [dict(event.attributes) for event in span.events])
    assert written(span, outcome) and all(secret in text for secret in secrets), text

for outcome, answer in answers.items():
    with facade.get_tracer().start_as_current_span("sync " + outcome) as span:
        try:
            litellm.completion(**request, **answer, metadata=dict(METADATA))
        except Exception:
            assert outcome == "failure"
        deadline = time.monotonic() + 20  # litellm writes in the background
        while not written(span, outcome) and time.monotonic() < deadline:
            time.sleep(0.05)
        check_written(span, outcome)

async def main():
    for outcome, answer in answers.items():
        with facade.get_tracer().start_as_current_span("async " + outcome) as span:
            try:
                await litellm.acompletion(**request, **answer, metadata=dict(METADATA))
            except Exception:
                assert outcome == "failure"
            deadline = time.monotonic() + 20
            while not written(span, outcome) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            check_written(span, outcome)

asyncio.run(main())
provider.force_flush()

leaks = {(s.name, a.key) for s in scopes()["cuga"] for a in s.attributes if "SECRET" in str(a.value)}
assert not leaks, leaks
assert not any(b"SECRET" in body or b"Traceback" in body for body in received["/v1/traces"])
sent = {
    s.name: {a.key: a.value.int_value or a.value.string_value for a in s.attributes} for s in scopes()["cuga"]
}
assert set(sent) >= {f"{mode} {outcome}" for mode in ("sync", "async") for outcome in answers}, set(sent)
for mode in ("sync", "async"):
    success, failure = sent[mode + " success"], sent[mode + " failure"]
    assert kept.items() <= success.items(), success
    assert failure["error.type"] == "InternalServerError"
""".replace("CALLBACK", callback),
        {**otel_on, "OTEL_TRACER_NAME": tracer_name},
    )


CONTENT = [
    "cuga.hook.input",
    "cuga.hook.output",
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    "gen_ai.tool.definitions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "gen_ai.retrieval.query.text",
    "gen_ai.retrieval.documents",
    "gen_ai.memory.query.text",
    "gen_ai.memory.records",
    "gen_ai.evaluation.explanation",
    "gen_ai.prompt",
    "gen_ai.prompt.0.content",
    "gen_ai.prompt.variables",
    "gen_ai.completion",
    "gen_ai.completion.0.content",
    "gen_ai.completion.0.function_call.arguments",
    "error",
    "error.message",
    "error.stack_trace",
    "exception.message",
    "exception.stacktrace",
    "hidden_params",
    "llm.user",
    "metadata",
    "metadata.mcp_tool_call_metadata",
    "llm.request.functions.0.description",
    "llm.request.functions.0.parameters",
    "llm.response.stop_reason",
    "llm.tools.0.description",
    "llm.tools.0.name.x",
    "llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments",
    "user.id",  # these two only next to an attribute of a tracing product
    "session.id",
    "litellm.trace_id",
    "wandb.display_name",
    "wandb.thread_id",
    "llm.input_messages.0.message.content",
    "llm.output_messages.0.message.content",
    "llm.tools.0.tool.json_schema",
    "llm.invocation_parameters",
    "llm.invocation_parameters.tools.0.description",
    "image.url.0",
    "audio.url.0",
    "audio.transcript.0",
    "embedding.text.0",
    "embedding.vector.0",
    "llm.prompts",
    "llm.completions",
    "input.value",
    "output.value",
    "weave.output",
    "exception",
    "guardrail_response",
    "gen_ai.request.extra_body",
    "gen_ai.request.extra_query",
    "gen_ai.serialized.doc",
    "gen_ai.serialized.signature",
    "langfuse.observation.input",
    "langfuse.trace.metadata.note",
    "langsmith.metadata.responses",
    "langsmith.metadata.thread_id.note",
    "langsmith.request.headers",
    "langsmith.request.streaming",
    "langsmith.span.tags",
    "llm.openai.messages",
    "llm.openai.extra_headers",
    "llm.any_new_provider.stringified_raw_response",
    "llm.a_new_name",
]
NAMES_AND_COUNTS = [
    "gen_ai.prompt.name",
    "gen_ai.prompt.version",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.completion_tokens",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "gen_ai.response.finish_reasons",
    "gen_ai.conversation.id",
    "cuga.thread.id",
    "cuga.outcome",
    "cuga.policy.name",
    "cuga.policy.id",
    "cuga.policy.confidence",
    "cuga.policy.type",
    "cuga.policy.stage",
    "cuga.hook.name",
    "cuga.hook.class",
    "gen_ai.evaluation.name",
    "gen_ai.evaluation.score.label",
    "gen_ai.tool.name",
    "gen_ai.tool.type",
    "gen_ai.tool.call.id",
    "gen_ai.output.type",
    "error.type",
    "exception.type",
    "mcp.method.name",
    "cuga.find_tools.result_count",
    "langfuse.observation.usage_details",
    "langfuse.observation.metadata.langgraph_node",
    "langfuse.observation.metadata.thread_id",
    "langfuse.trace.metadata.langgraph_node",
    "langfuse.trace.metadata.thread_id",
    "langsmith.metadata.langgraph_node",
    "langsmith.metadata.thread_id",
    "langsmith.span.kind",
    "gen_ai.completion.0.function_call.name",
    "llm.request.functions.12.name",
    "llm.tools.0.name",
    "llm.output_messages.0.message.tool_calls.1.tool_call.function.name",
    "llm.request.type",
    "llm.is_streaming",
    "llm.token_count.prompt",
]


def _export(record, **policy):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from cuga.backend.observability.otel.content import ContentPolicy
    from cuga.backend.observability.otel.export import SafeSpanExporter

    sent, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(SafeSpanExporter(sent, ContentPolicy(**policy))))
    record(provider)
    return sent.get_finished_spans()


@pytest.mark.parametrize("capture", [False, True])
def test_content_follows_the_setting_and_names_and_counts_stay(capture):
    attributes = dict.fromkeys(CONTENT + NAMES_AND_COUNTS, "x")

    def record(provider):
        span = provider.get_tracer("a-library").start_span("probe", attributes=attributes)
        span.add_event("event", attributes)
        span.add_link(span.get_span_context(), attributes)
        span.end()

    (span,) = _export(record, capture=capture)
    expected = set(NAMES_AND_COUNTS + (CONTENT if capture else []))
    assert set(span.attributes) == expected
    assert set(span.events[0].attributes) == expected
    assert set(span.links[0].attributes) == expected
    assert span.links[0].context == span.context


# FastMCP, the MCP SDK and the A2A SDK, without captured content: what stays, and what they write that does not.
ALLOWED = {
    "error.type",
    "exception.escaped",
    "exception.type",
    "fastmcp.component.type",
    "fastmcp.delegate.original_name",
    "fastmcp.delegate.original_uri_template",
    "fastmcp.provider.type",
    "fastmcp.proxy.backend_name",
    "fastmcp.proxy.backend_uri_template",
    "fastmcp.server.name",
    "fastmcp.span.seam",
    "gen_ai.operation.name",
    "gen_ai.prompt.name",
    "gen_ai.tool.name",
    "mcp.method.name",
    "mcp.protocol.version",
    "mcp.session.id",
    "rpc.response.status_code",
}
HELD_BACK = {
    "enduser.id",
    "enduser.scope",
    "fastmcp.component.key",  # the address of a resource; for tools and prompts it repeats the name
    "fastmcp.delegate.original_uri",
    "fastmcp.proxy.backend_uri",
    "jsonrpc.request.id",  # the client chooses it
    "mcp.resource.uri",
}


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
@pytest.mark.parametrize("scope", ["fastmcp", "mcp-python-sdk", "a2a-python-sdk", "a-library"])
def test_unknown_attributes_of_mcp_and_a2a_spans_are_held_back(scope, capture):
    # Numbers and names that pass on every other span do not pass here either.
    unknown = {"new.text": "x", "new.count": 7, "gen_ai.usage.input_tokens": 3, "user.id": "u"}
    attributes = {**dict.fromkeys(ALLOWED | HELD_BACK, "x"), **unknown}

    def record(provider):
        span = provider.get_tracer(scope).start_span("probe", attributes=attributes)
        span.add_event("event", attributes)
        span.add_link(span.get_span_context(), attributes)
        span.end()

    (span,) = _export(record, capture=capture)
    expected = set(attributes) if capture or scope == "a-library" else ALLOWED
    for holder in (span, span.events[0], span.links[0]):
        assert set(holder.attributes) == expected


@pytest.mark.parametrize(("max_length", "exported"), [(0, 5000), (300, 300)])
def test_captured_content_is_cut_and_names_are_not(max_length, exported):
    long = "x" * 5000

    def record(provider):
        attributes = {
            "gen_ai.input.messages": long,
            "gen_ai.prompt.0.content": [long, long],
            "error.type": long,
        }
        try:
            with provider.get_tracer("a-library").start_as_current_span("probe", attributes=attributes):
                raise ValueError(long)
        except ValueError:
            pass

    (span,) = _export(record, capture=True, max_length=max_length)
    assert len(span.attributes["gen_ai.input.messages"]) == exported
    assert [len(text) for text in span.attributes["gen_ai.prompt.0.content"]] == [exported, exported]
    assert len(span.attributes["error.type"]) == 5000
    (event,) = span.events
    assert len(event.attributes["exception.message"]) == exported
    assert event.attributes["exception.type"] == "ValueError"
    if max_length:
        assert len(event.attributes["exception.stacktrace"]) == len(span.status.description) == max_length
    else:
        assert long in event.attributes["exception.stacktrace"] and long in span.status.description


def test_invalid_characters_in_the_status_text_do_not_lose_the_batch():
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.trace import Status, StatusCode

    def record(provider):
        tracer = provider.get_tracer("a-library")
        tracer.start_span("other").end()
        span = tracer.start_span("probe")
        span.set_status(Status(StatusCode.ERROR, "caf\u00e9 \ud83d failed"))
        span.end()

    request = encode_spans(_export(record, capture=True))
    sent = {s.name: s.status.message for s in request.resource_spans[0].scope_spans[0].spans}
    assert sent == {"other": "", "probe": "caf\u00e9 ? failed"}


def test_nested_content_is_cut_and_keeps_its_form(run_python, otel_on):
    # OTel before 1.45 drops such attributes when they are set, so this gives the filter a finished span.
    run_python(
        RECEIVER
        + """
from types import SimpleNamespace
from cuga.backend.observability.otel.content import ContentPolicy
from cuga.backend.observability.otel.export import SafeSpanExporter
from opentelemetry.trace import Status

long = "x" * 6000
value = {"a": long, "n": 7, "none": None, "parts": ({"text": long, "ok": True}, [long, 1.5]), "raw": b"y" * 6000}
event = SimpleNamespace(name="event", attributes={"gen_ai.tool.call.result": value})
link = SimpleNamespace(attributes={"gen_ai.tool.call.result": value})
span = SimpleNamespace(
    attributes={"gen_ai.tool.call.arguments": value}, events=[event], links=[link], status=Status(),
    instrumentation_scope=None,
)

def export(max_length):
    sent = []
    SafeSpanExporter(SimpleNamespace(export=sent.extend), ContentPolicy(capture=True, max_length=max_length)).export([span])
    (sent,) = sent
    on_others = [other.attributes["gen_ai.tool.call.result"] for other in (*sent.events, *sent.links)]
    return [sent.attributes["gen_ai.tool.call.arguments"], *on_others]

for limit in (256, 5000):
    text = "x" * (limit - 14) + "...[truncated]"
    cut = {"a": text, "n": 7, "none": None, "parts": [{"text": text, "ok": True}, [text, 1.5]], "raw": b"y" * limit}
    assert export(limit) == [cut] * 3
assert export(0) == [value] * 3

# Where the SDK accepts such a value, it also leaves the process cut.
probe = facade.get_tracer().start_span("probe", attributes={"gen_ai.tool.call.arguments": {"a": long}})
accepted = "gen_ai.tool.call.arguments" in probe.attributes
probe.end()
provider.force_flush()
(sent,) = scopes()["cuga"]
values = [a.value.kvlist_value.values[0].value.string_value for a in sent.attributes]
assert [len(v) for v in values] == ([256] if accepted else [])
from importlib.metadata import version
assert accepted or version("opentelemetry-sdk") < "1.45"
""",
        {
            **otel_on,
            "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": "true",
            "DYNACONF_OBSERVABILITY__OTEL__MAX_CONTENT_LENGTH": "256",
        },
    )


def test_captured_attributes_of_other_products_are_cut_too():
    keys = [
        "metadata",
        "hidden_params",
        "error",
        "llm.openai.extra_headers",
        "langfuse.trace.name",
        "langsmith.metadata.note",
        "user.id",
        "session.id",
    ]

    def record(provider):
        attributes = {**dict.fromkeys(keys, "x" * 5000), "llm.model": "gpt-4o", "llm.is_streaming": False}
        provider.get_tracer("a-library").start_span("probe", attributes=attributes).end()

    (span,) = _export(record, capture=True, max_length=300)
    assert {key: len(span.attributes[key]) for key in keys} == dict.fromkeys(keys, 300)
    assert span.attributes["llm.model"] == "gpt-4o" and span.attributes["llm.is_streaming"] is False


def test_what_a_library_adds_to_a_span_of_cuga_never_leaves():
    # CUGA records messages and tool data under its own names; everything else with content is of a library.
    own = {"gen_ai.input.messages": "text", "gen_ai.tool.call.arguments": "text", "cuga.node.name": "n"}
    foreign = {"llm.openai.extra_headers": "SECRET", "hidden_params": "SECRET", "metadata.headers": "SECRET"}

    def record(provider):
        for scope in ("cuga", "a-library"):
            provider.get_tracer(scope).start_span(
                scope, attributes={**own, **foreign, "llm.model": "m"}
            ).end()

    spans = {span.name: span.attributes for span in _export(record, capture=True)}
    assert spans == {"cuga": {**own, "llm.model": "m"}, "a-library": {**own, **foreign, "llm.model": "m"}}


def test_the_ids_of_a_library_do_not_leave_when_its_content_was_made_empty():
    # litellm writes both. CUGA made the prompt empty at the end of the span.
    attributes = {"llm.input_messages.0.message.content": "", "user.id": "SECRET", "cuga.node.name": "n"}

    def record(provider):
        provider.get_tracer("cuga").start_span("x", attributes=attributes).end()

    (span,) = _export(record, capture=True)
    assert span.attributes == {"cuga.node.name": "n"}


def test_what_litellm_writes_on_a_span_of_cuga_is_cleaned(run_python, otel_on):
    # litellm's own span for the raw request keeps the request headers with capture on.
    run_python(
        RECEIVER
        + MODEL_SERVER
        + """
import litellm
from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig

litellm.callbacks = [OpenTelemetry(config=OpenTelemetryConfig(exporter="in_memory"))]
question = [{"role": "user", "content": "login with api_key='SECRET-IN-TEXT' now"}]
with facade.get_tracer().start_as_current_span("active") as span:
    litellm.completion(
        model="openai/gpt-4o", messages=question, api_base=MODEL_URL, api_key="SECRET-KEY", extra_headers=HEADERS
    )
    deadline = time.monotonic() + 20  # litellm writes in the background
    while "gen_ai.output.messages" not in span.attributes and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "SECRET-HEADER" in span.attributes["hidden_params"]
    assert "SECRET-IN-TEXT" in str(span.attributes["gen_ai.input.messages"])
provider.force_flush()
(sent,) = [s for s in scopes()["cuga"] if s.name == "active"]
assert "SECRET-HEADER" not in str(sent) and "SECRET-TOKEN" not in str(sent), sent
assert "SECRET-IN-TEXT" not in str(sent) and "login with api_key=" in str(sent), sent
""",
        {**otel_on, "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": "true"},
    )


@pytest.mark.parametrize(("capture", "sent"), [(None, False), ("false", False), ("true", True)])
def test_the_setting_reaches_the_exporter(run_python, otel_on, capture, sent):
    env = {"DYNACONF_OBSERVABILITY__OTEL__MAX_CONTENT_LENGTH": "300"}
    if capture:
        env["DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT"] = capture
    run_python(
        RECEIVER
        + f"""
facade.get_tracer().start_span("probe", attributes={{"gen_ai.input.messages": "x" * 5000}}).end()
provider.force_flush()
(span,) = scopes()["cuga"]
assert [len(a.value.string_value) for a in span.attributes] == {[300] if sent else []}
""",
        {**otel_on, **env},
        env_at_import=sent,  # as CUGA itself reads it from the variables
    )


def test_only_the_startup_setting_turns_capture_on(run_python, otel_on):
    # The standard variables are not read, and a settings reload does not start the export of content.
    run_python(
        RECEIVER
        + """
from cuga.config import settings
os.environ["DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT"] = "true"
settings.reload()
assert settings.observability.otel.capture_message_content is True and init_otel() is True

facade.get_tracer().start_span("probe", attributes={"gen_ai.input.messages": "x", "kept": 1}).end()
provider.force_flush()
(span,) = scopes()["cuga"]
assert [a.key for a in span.attributes] == ["kept"]
""",
        {
            **otel_on,
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "true",
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT": "true",
        },
    )


def test_private_langfuse_data_on_other_spans_is_removed(run_python, otel_on):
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


def test_a_collector_that_does_not_answer_is_one_error_and_the_turn_works(run_python, otel_on, the_agent):
    run_python(
        """
import asyncio, socket, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from loguru import logger
from opentelemetry import trace
import os
from cuga import CugaAgent

# A port where nothing listens yet. The address has a login, as some hosted collectors need.
free = socket.socket()
free.bind(("127.0.0.1", 0))
port = free.getsockname()[1]
free.close()
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://user:SECRET@127.0.0.1:{port}"
os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = "api-key=SECRET"
said = []
logger.add(lambda m: said.append((m.record["level"].name, m.record["message"])), level="INFO")

def reports():
    return [(level, text) for level, text in said if "Native OTel" in text and " spans" in text and "private" not in text]

agent = CugaAgent(model=FakeListChatModel(responses=["TEXT-ANSWER"]), tools=[])
for turn in range(3):
    result = asyncio.run(agent.invoke("x", thread_id=str(turn)))
    assert result.answer == "TEXT-ANSWER" and result.error is None, result
    trace.get_tracer_provider().force_flush()  # a batch for each turn
((level, text),) = reports()
assert level == "ERROR" and "OTEL_EXPORTER_OTLP_ENDPOINT" in text and "CUGA continues" in text, text
assert "SECRET" not in text and str(port) not in text and "127.0.0.1" not in text, text

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass

server = HTTPServer(("127.0.0.1", port), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
for turn in range(2):
    trace.get_tracer("x").start_span("probe").end()
    trace.get_tracer_provider().force_flush()
assert [level for level, _ in reports()] == ["ERROR", "INFO"], reports()
""",
        {
            **otel_on,
            "OTEL_EXPORTER_OTLP_TIMEOUT": "0.7",  # too short for a second attempt, which comes after 0.8 s or more
            "DYNACONF_POLICY__ENABLED": "false",
            "DYNACONF_EVOLVE__ENABLED": "false",
            "DYNACONF_OBSERVABILITY__OTEL__METRICS": "false",
        },
        imports=the_agent,
    )


def test_each_time_that_the_collector_stops_is_reported_once():
    from loguru import logger
    from opentelemetry.sdk.trace.export import SpanExportResult

    from cuga.backend.observability.otel.export import SafeSpanExporter

    class Exporter:
        def export(self, spans):
            return next(results)

    failed, sent = SpanExportResult.FAILURE, SpanExportResult.SUCCESS
    results, levels = iter([sent, failed, failed, failed, sent, sent, failed, sent]), []
    sink = logger.add(lambda message: levels.append(message.record["level"].name), level="INFO")
    try:
        exporter = SafeSpanExporter(Exporter())
        assert [exporter.export([]) for _ in range(8)].count(failed) == 4  # the result still arrives
    finally:
        logger.remove(sink)
    assert levels == ["ERROR", "INFO", "ERROR", "INFO"]
