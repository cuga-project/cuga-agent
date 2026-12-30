"""Native OTel is on before any entry point opens its trace or does any work."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

# Stop each call at the first trace or work it starts, and note whether native OTel was on there.
PROBE = """
import asyncio
from contextlib import asynccontextmanager

from cuga import CugaAgent
from cuga.sdk import CugaSupervisor
from cuga.backend.observability import langfuse_sdk
from cuga.backend.observability.otel.facade import is_enabled

class Stop(Exception):
    pass

seen = []

@asynccontextmanager
async def run_trace(name, *args, **kwargs):
    seen.append((name, is_enabled()))
    raise Stop
    yield

langfuse_sdk.run_trace = run_trace

async def stop(*args, **kwargs):
    seen.append(("work", is_enabled()))
    raise Stop

def stop_build(*args, **kwargs):
    seen.append(("work", is_enabled()))
    raise Stop

async def read_graph(owner):
    return owner.graph

async def drain(updates):
    async for _ in updates:
        pass

def check(call, name):
    assert not is_enabled()
    try:
        asyncio.run(call)
    except Stop:
        pass
    assert seen == [(name, EXPECTED)], seen

agent = CugaAgent(tools=[])
"""

CALLS = {
    "invoke": 'check(agent.invoke("hi", thread_id="t"), "cuga.invoke")',
    "stream": """
langfuse_sdk.enabled = lambda: True  # the branch that opens a trace
check(drain(agent.stream("hi", thread_id="t")), "cuga.stream")
""",
    # Only with tracing off: native OTel always opens a trace.
    "stream without a trace": """
agent._check_interaction = stop
check(drain(agent.stream("hi", thread_id="t")), "cuga.stream" if EXPECTED else "work")
""",
    "initialize": 'agent._ensure_initialized = stop; check(agent.initialize(), "work")',
    "supervisor": 'check(CugaSupervisor(agents={"a": agent}).invoke("hi", thread_id="t"), "cuga.supervisor")',
    "graph": 'agent._create_graph = stop_build; check(read_graph(agent), "work")',
    "supervisor graph": """
supervisor = CugaSupervisor(agents={"a": agent})
supervisor._create_supervisor_hitl_wrapper_graph = stop_build
check(read_graph(supervisor), "work")
""",
    "server": """
from cuga.backend.server import main

async def start_server():
    async with main.lifespan(main.app):
        pass

main._open_checkpointer = stop
check(start_server(), "work")
""",
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
@pytest.mark.parametrize("tracing", ["otel", "off"])
def test_native_otel_is_on_before_the_trace_opens(run_python, otel_on, the_agent, call, tracing):
    env = {**otel_on, "DYNACONF_OBSERVABILITY__TRACING": tracing}
    run_python(f"EXPECTED = {tracing == 'otel'}\n" + PROBE + call, env, imports=the_agent)


def test_reading_the_graph_with_tracing_off_loads_no_exporter(run_python):
    # opentelemetry.sdk.trace is not checked: langsmith loads it (see test_import_check.py).
    run_python(
        PROBE
        + """
import sys
from opentelemetry import metrics, trace

assert agent.graph and CugaSupervisor(agents={"a": agent}).graph
loaded = [m for m in sys.modules if m.startswith(("opentelemetry.exporter", "opentelemetry.sdk.metrics"))]
assert not loaded, loaded
assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
""",
        fresh=True,
    )
