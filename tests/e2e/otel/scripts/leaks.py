"""Record SECRET text in one of the ways in which content reaches CUGA's tracer provider.

Every case checks that the original spans hold the text. So when the collector does not get it, the
export filter removed it.
"""

import asyncio
import os
import sys
import time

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
deadline = time.monotonic() + 20  # LangSmith creates its spans in the background
while "SECRET" not in (text := " ".join(s.to_json() for s in originals.get_finished_spans())):
    assert time.monotonic() < deadline, text
    time.sleep(0.05)
emit_probe()
print("LEAKED INTO THE ORIGINAL SPANS")
