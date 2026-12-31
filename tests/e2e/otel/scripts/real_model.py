"""An application that uses CUGA with the model of the environment, as a user writes it.

``sdk``: the application has its own OpenTelemetry setup and a span around each call. ``supervisor``: CUGA sends
the spans itself. The tool logs its own calls to ``tools.log``; the last line of the output is what the caller knows.
"""

import asyncio
import json
import sys
from contextlib import aclosing

from langchain_core.tools import tool

from cuga import CugaAgent, CugaSupervisor
from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import STEP_LIMIT_MESSAGE_PREFIX

QUESTION = "Look up the delivery status of order 4711 with your tool and tell me the status."
STATUS = "waiting at the harbour of Rotterdam since Tuesday"


@tool
def get_order_status(order_id: str) -> str:
    """Returns the delivery status of an order."""
    with open("tools.log", "a") as log:
        log.write("get_order_status\n")
    return STATUS


async def turn(name, answer, span=None) -> dict:
    """What the caller knows. ``answer``: a coroutine; it raises when the provider does not answer."""
    trace_id = span and f"{span.get_span_context().trace_id:032x}"
    text, error = "", None
    try:
        text = await answer or ""
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:300]
    step_limit = text.startswith(STEP_LIMIT_MESSAGE_PREFIX)
    return {"name": name, "answer": text, "error": error, "trace_id": trace_id, "step_limit": step_limit}


async def invoke(agent, thread_id) -> str:
    result = await agent.invoke(QUESTION, thread_id=thread_id)
    if result.error:
        raise RuntimeError(result.error)
    return result.answer


async def stream(agent, thread_id) -> str | None:
    answer = None
    async with aclosing(agent.stream(QUESTION, thread_id=thread_id)) as updates:
        async for update in updates:
            answer = _final_answer(update) or answer
    return answer


async def sdk() -> list[dict]:
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider()
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    tracer = trace.get_tracer("the-application")
    agent = CugaAgent(tools=[get_order_status])

    turns = []
    for call in (invoke, stream):
        with tracer.start_as_current_span("handle request") as span:
            turns.append(await turn(call.__name__, call(agent, call.__name__), span))
    return turns


def _final_answer(update) -> str | None:
    """An update is a dict: node -> what it changed; with sub-graphs it comes after a tuple of names."""
    changes = update[-1] if isinstance(update, tuple) else update
    values = [changes, *changes.values()] if isinstance(changes, dict) else []
    return next((v["final_answer"] for v in values if isinstance(v, dict) and v.get("final_answer")), None)


async def supervisor() -> list[dict]:
    orders = CugaAgent(tools=[get_order_status])
    orders.description = "Knows the delivery status of every order"
    return [
        await turn("supervisor", invoke(CugaSupervisor(agents={"orders": orders}, name="desk"), "supervisor"))
    ]


if __name__ == "__main__":
    turns = asyncio.run({"sdk": sdk, "supervisor": supervisor}[sys.argv[1]]())
    agent = "desk" if sys.argv[1] == "supervisor" else "CugaAgent"  # only a supervisor has a name of its own
    # flush: the caller must see it also when the process then hangs at its exit.
    print(json.dumps({"agent": agent, "question": QUESTION, "tool_data": STATUS, "turns": turns}), flush=True)
