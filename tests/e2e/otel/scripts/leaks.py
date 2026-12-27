"""Record SECRET text in one of the ways in which content reaches CUGA's tracer provider.

Every case checks that the original spans hold the text. So when the collector does not get it, the
export filter removed it. The case ``acp`` is the opposite: its original spans must not hold the text.
"""

import asyncio
import os
import sys
import time
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from probe import emit_probe, flush

from cuga.backend.observability.otel import facade
from cuga.backend.observability.otel.bootstrap import init_otel

assert init_otel() is True
originals = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(originals))


def manual() -> None:
    try:
        with facade.get_tracer().start_as_current_span("manual") as span:
            span.set_attribute("gen_ai.input.messages", "SECRET-VALUE")
            raise ValueError("SECRET-EXCEPTION")
    except ValueError:
        pass


def mcp() -> None:
    from fastmcp import Client, FastMCP

    server = FastMCP("e2e")

    @server.tool
    def fail(question: str) -> str:
        raise ValueError("SECRET-EXCEPTION " + question)

    async def call() -> None:
        async with Client(server) as client:
            await client.call_tool("fail", {"question": "SECRET-QUESTION"})

    try:
        asyncio.run(call())
    except Exception as e:
        assert "SECRET" in str(e), e
    else:
        raise AssertionError("the tool did not fail")


def _files():
    from fastmcp import FastMCP

    server = FastMCP("files")

    @server.resource("static://SECRET-FIXED/file")
    def fixed() -> str:
        return "text"

    @server.resource("users://{name}/file")
    def file(name: str) -> str:
        return "text"

    return server


def _read(server, *addresses: str) -> dict[str, set[str]]:
    """Read the addresses. Return the attributes, on all original spans so far, that hold each address."""
    from fastmcp import Client

    async def read() -> None:
        async with Client(server) as client:
            for address in addresses:
                await client.read_resource(address)

    asyncio.run(read())
    attributes = [item for s in originals.get_finished_spans() for item in s.attributes.items()]
    return {text: {key for key, v in attributes if text in str(v)} for text in ("SECRET-FIXED", "SECRET-ARG")}


def mcp_resource() -> None:
    from fastmcp.server import create_proxy

    addresses = ("static://SECRET-FIXED/file", "users://SECRET-ARG/file")
    both = {"mcp.resource.uri", "fastmcp.component.key"}
    written = _read(_files(), *addresses)
    assert written == {"SECRET-FIXED": both, "SECRET-ARG": both}, written
    written = _read(create_proxy(_files()), *addresses)
    assert written == {"SECRET-FIXED": both | {"fastmcp.proxy.backend_uri"}, "SECRET-ARG": both}, written


def mcp_resource_mounted() -> None:
    from fastmcp import FastMCP

    server = FastMCP("outer")
    server.mount(_files(), namespace="inner")
    both = {"mcp.resource.uri", "fastmcp.component.key"}
    written = _read(server, "static://inner/SECRET-FIXED/file", "users://inner/SECRET-ARG/file")
    assert written == {"SECRET-FIXED": both | {"fastmcp.delegate.original_uri"}, "SECRET-ARG": both}, written


def a2a() -> None:
    import httpx
    from a2a.client.transports.jsonrpc import JsonRpcTransport
    from a2a.types import AgentCard, Message, Part, Role, SendMessageRequest

    def answer(request: httpx.Request) -> httpx.Response:
        assert b"SECRET-PROMPT" in request.content
        error = {"code": -32000, "message": "SECRET-ERROR"}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": "1", "error": error})

    async def send() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            message = Message(message_id="1", role=Role.ROLE_USER, parts=[Part(text="SECRET-PROMPT")])
            transport = JsonRpcTransport(client, AgentCard(), "http://127.0.0.1:9")
            await transport.send_message(SendMessageRequest(message=message))

    try:
        asyncio.run(send())
    except Exception as e:
        assert "SECRET-ERROR" in str(e), e
    else:
        raise AssertionError("the agent did not fail")


def acp() -> None:
    from acp import PROTOCOL_VERSION, spawn_agent_process, text_block

    received = []

    class Client:
        async def session_update(self, session_id, update, **_):
            received.append(update.content.text)

    async def prompt() -> None:
        agent = Path(__file__).resolve().parents[3] / "fixtures" / "acp" / "fake_agent.py"
        async with spawn_agent_process(Client(), sys.executable, str(agent)) as (connection, _):
            await connection.initialize(protocol_version=PROTOCOL_VERSION)
            session = await connection.new_session(cwd=os.getcwd(), mcp_servers=[])
            await connection.prompt(session_id=session.session_id, prompt=[text_block("SECRET-PROMPT")])

    asyncio.run(prompt())
    assert "SECRET-PROMPT" in "".join(received), received


def _ask_litellm() -> None:
    import litellm
    from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig

    litellm.callbacks = [OpenTelemetry(config=OpenTelemetryConfig(exporter="in_memory"))]
    litellm.completion(
        model="gpt-4o",
        messages=[{"role": "user", "content": "SECRET-PROMPT"}],
        mock_response="SECRET-ANSWER",
        user="SECRET-USER",
    )


def litellm_active_span() -> None:
    # Inside an active span, litellm creates no span: it writes on that one.
    with facade.get_tracer().start_as_current_span("active") as span:
        _ask_litellm()
        deadline = time.monotonic() + 20  # litellm writes in the background
        while "gen_ai.output.messages" not in span.attributes and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "hidden_params" in span.attributes, dict(span.attributes)  # holds the response headers


def litellm_own_span() -> None:
    _ask_litellm()


def langsmith() -> None:
    from langsmith import Client, traceable
    from langsmith.run_helpers import tracing_context

    @traceable(run_type="llm")
    def ask(prompt: str) -> str:
        return "SECRET-ANSWER"

    client = Client(api_url="http://127.0.0.1:9", api_key="test", tracing_mode="otel")
    with tracing_context(enabled=True, client=client):
        ask("SECRET-PROMPT")
    client.flush()


def langfuse_after_reload() -> None:
    from langfuse import get_client, propagate_attributes

    from cuga.backend.observability import langfuse_sdk
    from cuga.config import settings

    assert not langfuse_sdk.enabled()
    os.environ["DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING"] = "true"
    settings.reload()
    assert langfuse_sdk.enabled() and init_otel() is True
    with propagate_attributes(user_id="SECRET-USER", trace_name="SECRET-NAME"):
        with get_client().start_as_current_observation(name="turn", input="SECRET-PROMPT"):
            trace.get_tracer("a-library").start_span("library").end()


globals()[sys.argv[1]]()
flush()
if sys.argv[1] == "acp":
    spans = originals.get_finished_spans()
    text = " ".join(s.to_json() for s in spans)
    assert "acp.notification" in {s.name for s in spans} and "SECRET" not in text, text
    emit_probe()
    print("NO CONTENT IN THE ORIGINAL SPANS")
    sys.exit()
deadline = time.monotonic() + 20  # LangSmith creates its spans in the background
while "SECRET" not in (text := " ".join(s.to_json() for s in originals.get_finished_spans())):
    assert time.monotonic() < deadline, text
    time.sleep(0.05)
emit_probe()
print("LEAKED INTO THE ORIGINAL SPANS")
