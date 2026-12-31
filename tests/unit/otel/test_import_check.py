"""With tracing off, CUGA loads no OpenTelemetry module of its own and does nothing. Nothing sets a provider at import."""

from __future__ import annotations

import json

import pytest

from .test_hook_spans import HOST
from .test_policy_spans import PASSES_THROUGH as CHECK
from .test_review_spans import PASSES_THROUGH as REVIEW

pytestmark = pytest.mark.unit

NO_EXPORTER = """
from opentelemetry import metrics, trace

# langsmith (through langchain_core) loads opentelemetry.sdk.trace itself, so that is not checked.
found = [m for m in sys.modules if m.startswith(("opentelemetry.exporter", "opentelemetry.sdk.metrics"))]
assert not found, found
assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
"""
# In this order, in one fresh process: a new one takes seconds, and each step only loads more modules.
STEPS = {
    "the functions for tools and code": """
import asyncio
from cuga.backend.observability.otel import hooks
assert not loaded("opentelemetry", "cuga.config")

async def tool(a, b=2):
    return a + b

@hooks.traced_code
async def run(code, _locals):
    hooks.code_runs_in("local")
    hooks.code_failed("timeout")
    hooks.code_outcome({"status": "error"})
    return code, _locals

assert asyncio.run(hooks.call_tool("t", tool, (1,), {"b": 3})) == 4
assert asyncio.run(run("x", {})) == ("x", {})
assert hooks.keep_trace(tool) is tool
assert not loaded("opentelemetry")
""",
    "the setup": """
from cuga.backend.observability.otel import facade
assert not loaded("cuga.config")
from cuga.backend.observability.otel.bootstrap import init_otel

assert init_otel() is False
assert facade.get_tracer() is None and facade.get_meter() is None
assert not loaded("opentelemetry")
""",
    "a policy check": CHECK
    + """
asyncio.run(main())
assert not loaded("opentelemetry")
""",
    "a review": REVIEW
    + """
waiting = judge(1)
assert hooks.review("reflection", waiting) is waiting
waiting.close()
asyncio.run(main())
assert not loaded("opentelemetry")
""",
    "a lifecycle hook": HOST
    + """
calls()
assert hooks.run_hook("after_plan", "Host", {}) is None
assert not loaded("cuga.backend.observability.otel.spans")
""",
    "the import of the SDK": """
from cuga import CugaAgent
from cuga.sdk import init_otel
assert init_otel() is False
"""
    + NO_EXPORTER,
    "the graph of an agent and of a supervisor": """
from cuga import CugaAgent
from cuga.sdk import CugaSupervisor
agent = CugaAgent(tools=[])
assert agent.graph and CugaSupervisor(agents={"a": agent}).graph
"""
    + NO_EXPORTER,
}


@pytest.fixture(scope="module")
def errors(python_in, tmp_path_factory) -> dict[str, str]:
    """Step -> its traceback, empty when it passed."""
    code = f"""
import json, sys, traceback

def loaded(*names):
    return [m for m in sys.modules if any(m == name or m.startswith(name + ".") for name in names)]

errors = {{}}
for step, code in {STEPS!r}.items():
    try:
        exec(compile(code, step, "exec"), {{"loaded": loaded, "sys": sys}})
        errors[step] = ""
    except BaseException:
        errors[step] = traceback.format_exc()
print("ERRORS", json.dumps(errors))
"""
    result = python_in(tmp_path_factory.mktemp("off"))(code, fresh=True)
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("ERRORS ")]
    return json.loads(line.removeprefix("ERRORS "))


@pytest.mark.parametrize("step", STEPS)
def test_with_tracing_off(errors, step):
    assert not errors[step], errors[step]


def test_importing_the_server_sets_no_provider_before_init_otel(run_python, otel_on):
    # init_otel() would take a provider that an import set for the host application's, and native data
    # would go to that library's exporter. Langfuse (keys are set here) and Evolve can both set one.
    run_python(
        """
        import cuga.backend.evolve.integration
        import cuga.backend.server.main
        import cuga.backend.server.memory_routes
        from opentelemetry import metrics, trace

        assert type(trace.get_tracer_provider()).__name__ == "ProxyTracerProvider"
        assert type(metrics.get_meter_provider()).__name__ == "_ProxyMeterProvider"
        """,
        {
            **otel_on,
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "LANGFUSE_SECRET_KEY": "sk-lf-test",  # pragma: allowlist secret
            "LANGFUSE_HOST": "http://127.0.0.1:9",
        },
        fresh=True,
    )
