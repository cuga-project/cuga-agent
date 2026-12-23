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
    "stream without a trace": """
agent._check_interaction = stop
check(drain(agent.stream("hi", thread_id="t")), "work")
""",
    "initialize": 'agent._ensure_initialized = stop; check(agent.initialize(), "work")',
    "supervisor": 'check(CugaSupervisor(agents={"a": agent}).invoke("hi", thread_id="t"), "cuga.supervisor")',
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
def test_native_otel_is_on_before_the_trace_opens(run_python, otel_on, call, tracing):
    env = {**otel_on, "DYNACONF_OBSERVABILITY__TRACING": tracing}
    run_python(f"EXPECTED = {tracing == 'otel'}\n" + PROBE + call, env)
