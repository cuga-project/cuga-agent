"""Spans of tools and of code runs, through the real code executor."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

EXECUTOR = """
from types import SimpleNamespace
from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import make_tool_awaitable
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.code_executor import CodeExecutor
from cuga.backend.cuga_graph.state.agent_state import VariablesManager

def state():
    return SimpleNamespace(variables_manager=VariablesManager(), service_scope=None, reflection_skills_enabled=False)

async def execute(code, mode="local", **tools):
    return await CodeExecutor.eval_with_tools_async(code, tools, state(), "thread", mode=mode)

def status(name):
    span = one(name)
    return span.status.status_code.name, span.attributes.get("error.type")
"""


@pytest.fixture
def run_executor(run_traced):
    return lambda code, **options: run_traced(EXECUTOR + code, **options)


def test_every_call_is_one_span_under_its_code_run(run_executor):
    run_executor(
        """
async def slow(n):
    with host.start_as_current_span(f"in slow {n}"):
        await asyncio.sleep(0.01)
    return n

def in_a_thread(n: int):
    with host.start_as_current_span("in the thread"):
        return n

code = '''
values = await asyncio.gather(slow(1), slow(n=2), slow(3))
print(values, await in_a_thread(4))
'''
with host.start_as_current_span("caller") as caller:
    output, _ = asyncio.run(execute(code, slow=slow, in_a_thread=make_tool_awaitable(in_a_thread)))
    assert trace.get_current_span() is caller
assert "[1, 2, 3] 4" in output, output

found = tree()
assert found == {
    "execute_tool execute_code": "caller",
    "execute_tool slow": ["execute_tool execute_code"] * 3,
    "in slow 1": "execute_tool slow", "in slow 2": "execute_tool slow", "in slow 3": "execute_tool slow",
    "execute_tool in_a_thread": "execute_tool execute_code",
    "in the thread": "execute_tool in_a_thread",
    "caller": None,
}, found
parents = {s.name: s.parent.span_id for s in recorded() if s.name.startswith("in slow")}
assert len(set(parents.values())) == 3  # each parallel call has its own parent

run, tool = one("execute_tool execute_code"), one("execute_tool in_a_thread")
assert dict(run.attributes) == {
    "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "execute_code",
    "gen_ai.tool.type": "extension", "cuga.sandbox.kind": "local",
}
assert dict(tool.attributes) == {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "in_a_thread"}
assert {s.status.status_code.name for s in recorded()} == {"UNSET"}
assert not dict(one("caller").attributes)

counts = {p.attributes["gen_ai.tool.name"]: p.count for p in points("gen_ai.execute_tool.duration")}
assert counts == {"execute_code": 1, "slow": 3, "in_a_thread": 1}
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_content_and_credentials(run_executor, capture):
    run_executor(
        f"capture = {capture}"
        + """
async def lookup(query, *, api_key=None, **more):
    return {"found": "TEXT-RESULT", "access_token": "SECRET-1"}

async def fail(query):
    raise ValueError("TEXT-ERROR password='SECRET-2'")

code = '''
print(await lookup("TEXT-QUERY", api_key="SECRET-3", page_token="TEXT-PAGE"))
print("TEXT-OUTPUT")
await fail("x")
'''
asyncio.run(execute(code, lookup=lookup, fail=fail))
assert "SECRET" not in text(), text()
if not capture:
    assert "TEXT" not in text(), text()
    (event,) = one("execute_tool fail").events
    assert dict(event.attributes) == {"exception.type": "ValueError"}
else:
    call = one("execute_tool lookup").attributes
    assert call["gen_ai.tool.call.arguments"] == {
        "query": "TEXT-QUERY", "api_key": "***", "page_token": "TEXT-PAGE",
    }
    assert call["gen_ai.tool.call.result"] == {"found": "TEXT-RESULT", "access_token": "***"}
    run = one("execute_tool execute_code").attributes
    assert "TEXT-QUERY" in run["gen_ai.tool.call.arguments"]["code"]
    assert "TEXT-OUTPUT" in run["gen_ai.tool.call.result"]
    failed = one("execute_tool fail")
    assert "TEXT-ERROR" in failed.status.description
    assert "Traceback" in failed.events[0].attributes["exception.stacktrace"]
""",
        capture=capture,
    )


def test_what_is_an_error_and_what_is_not(run_executor):
    run_executor(
        """
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.base_executor import BlockPause
from cuga.backend.cuga_graph.nodes.cuga_supervisor.acp_protocol import ACPPermissionPause

def raising(error):
    async def tool():
        raise error
    return tool

def returning(value):
    async def tool():
        return value
    return tool

class Invented(Exception):
    pass
Invented.__qualname__ = "SECRET"

cases = {
    "raises": (raising(TimeoutError()), ("ERROR", "TimeoutError")),
    "invented": (raising(Invented()), ("ERROR", "_OTHER")),
    "reports": (returning({"error": "no"}), ("ERROR", "tool_error")),
    "exception": (returning({"status": "exception", "message": "no"}), ("ERROR", "tool_error")),
    "no_error": (returning({"error": None, "status": "ok"}), ("UNSET", None)),
    "text": (returning("Error: no"), ("UNSET", None)),
}
for name, (tool, expected) in cases.items():
    asyncio.run(execute(f"await {name}()", **{name: tool}))
    assert status(f"execute_tool {name}") == expected, (name, status(f"execute_tool {name}"))

for pause in (BlockPause(), ACPPermissionPause("id", "agent", None)):
    memory.clear()
    try:
        asyncio.run(execute("await wait()", wait=raising(pause)))
    except type(pause):
        pass
    else:
        raise AssertionError("the pause did not reach the graph")
    for name in ("execute_tool wait", "execute_tool execute_code"):
        assert status(name) == ("UNSET", None) and not one(name).events
        assert one(name).attributes["cuga.tool.paused"] is True

async def cancel():
    async def hang():
        await asyncio.sleep(60)
    task = asyncio.create_task(execute("await hang()", hang=hang))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
memory.clear()
asyncio.run(cancel())
for name in ("execute_tool hang", "execute_tool execute_code"):
    assert status(name) == ("UNSET", None) and one(name).attributes["cuga.cancelled"] is True
"""
    )


def test_a_failed_code_run_is_an_error_although_the_agent_gets_text(run_executor):
    run_executor(
        """
async def tool():
    return 1

cases = {
    "1 / 0": "ZeroDivisionError",
    "x = = 1": "CodeSyntaxError",
    "class SecretName(Exception): pass\\nraise SecretName('x')": "_OTHER",
    "await asyncio.sleep(9)": "timeout",
}
for code, error in cases.items():
    memory.clear()
    output, _ = asyncio.run(execute("await tool()\\n" + code, tool=tool))
    assert "rror" in output, output
    assert status("execute_tool execute_code") == ("ERROR", error), (code, status("execute_tool execute_code"))
assert "SecretName" not in text()
""",
        env={"DYNACONF_ADVANCED_FEATURES__SANDBOX_EXECUTION_TIMEOUT": "1"},
    )


def test_a_failed_block_of_a_sub_agent_does_not_fail_the_block_that_called_it(run_executor):
    run_executor(
        """
async def fail():
    raise ValueError()

async def delegate():
    from cuga.backend.observability.otel import hooks
    hooks.code_failed("timeout")  # a fact without a code run of its own
    return (await execute("await fail()", fail=fail))[0]

asyncio.run(execute("print(await delegate())", delegate=delegate))
runs = [s for s in recorded() if s.name == "execute_tool execute_code"]
assert [s.status.status_code.name for s in runs] == ["ERROR", "UNSET"]
assert status("execute_tool delegate") == ("UNSET", None)
"""
    )


def test_function_calling_gives_only_the_spans_of_the_tools(run_executor):
    run_executor(
        """
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter import fc_actions

async def lookup(q):
    return {"q": q}

tools = {"lookup": lookup, "odd-name": lookup}
calls = [{"id": str(i), "name": name, "args": {"q": "x"}} for i, name in enumerate(tools)]
code, plan = fc_actions.plan_tool_calls(calls, [], tools, one_per_step=False)
overlay, outcomes = fc_actions.fc_context_overlay(tools, plan)
asyncio.run(execute(code, **tools, **overlay))
assert [o["ok"] for o in outcomes.values()] == [True, True], outcomes
assert tree() == {"execute_tool lookup": None, "execute_tool odd-name": None}, tree()

# The marker is only read from a real function-calling block: code that the model writes keeps its span.
memory.clear()
asyncio.run(execute("await lookup(q=1)", lookup=lookup))
assert set(tree()) == {"execute_tool lookup", "execute_tool execute_code"}
"""
    )


EXECD = """
import contextlib, io, threading, types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import block_runner, tool_callback
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd.execd_executor import ExecdExecutor

loop = asyncio.new_event_loop()

class Cuga(BaseHTTPRequestHandler):  # the endpoint /sandbox/tools/call
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        code, payload = asyncio.run_coroutine_threadsafe(tool_callback.handle_call(body), loop).result(30)
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Cuga)
threading.Thread(target=server.serve_forever, daemon=True).start()
tool_callback.callback_url = lambda: f"http://127.0.0.1:{server.server_port}"

async def kernel(code, thread_id):  # another process in production: here a thread with an empty context
    import ast
    def run():
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cell = compile(code, "<cell>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
            asyncio.run(types.FunctionType(cell, {"__name__": "__main__"})())
        return out.getvalue()
    return await loop.run_in_executor(None, run)

ExecdExecutor._run_remote = staticmethod(kernel)
"""


def test_calls_from_an_execd_sandbox(run_executor):
    run_executor(
        EXECD
        + """
async def slow(n):
    await asyncio.sleep(0.05)
    with host.start_as_current_span(f"in slow {n}"):
        return n

code = '''
values = await asyncio.gather(slow(1), slow(2), slow(3))
print(values)
'''
output, _ = loop.run_until_complete(execute(code, "execd", slow=slow))
assert "[1, 2, 3]" in output, output
assert tree() == {
    "execute_tool execute_code": None,
    "execute_tool slow": ["execute_tool execute_code"] * 3,
    **{f"in slow {n}": "execute_tool slow" for n in (1, 2, 3)},
}, tree()
assert len({s.parent.span_id for s in recorded() if s.name.startswith("in slow")}) == 3
assert one("execute_tool execute_code").attributes["cuga.sandbox.kind"] == "execd"

def result(code):
    memory.clear()
    loop.run_until_complete(execute(code, "execd", slow=slow))
    return status("execute_tool execute_code")

assert result("1 / 0") == ("ERROR", "ZeroDivisionError")
assert result("class SecretName(Exception): pass\\nraise SecretName('x')") == ("ERROR", "_OTHER")
assert result("exit()") == ("UNSET", None)

async def silent(code, thread_id):
    return "the kernel died"
ExecdExecutor._run_remote = staticmethod(silent)
assert result("print(1)") == ("ERROR", "unfinished")

async def refused(code, thread_id):
    raise ConnectionError("no")
ExecdExecutor._run_remote = staticmethod(refused)
assert result("print(1)") == ("ERROR", "RuntimeError")
"""
    )


def test_code_in_e2b(run_executor):
    run_executor(
        """
from cuga.backend.tools_env.code_sandbox import e2b_sandbox

class Sandbox:
    outcome = None

    @classmethod
    def create(cls, timeout):
        return cls()

    def run_code(self, code):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return SimpleNamespace(error=self.outcome, logs=SimpleNamespace(stdout=["!!!===!!!", "{}"], stderr=[]))

e2b_sandbox.E2B_AVAILABLE, e2b_sandbox.Sandbox = True, Sandbox
from cuga.config import settings
settings.advanced_features.e2b_sandbox_mode = "per-call"

for outcome, expected in (
    (None, ("UNSET", None)),
    (SimpleNamespace(name="KeyError", value="x"), ("ERROR", "KeyError")),
    (SimpleNamespace(name="SecretName", value="x"), ("ERROR", "_OTHER")),
    (ConnectionError("no"), ("ERROR", "ConnectionError")),
):
    Sandbox.outcome = outcome
    memory.clear()
    asyncio.run(execute("print(1)", "e2b"))
    assert status("execute_tool execute_code") == expected, (outcome, status("execute_tool execute_code"))
    assert one("execute_tool execute_code").attributes["cuga.sandbox.kind"] == "e2b"
"""
    )


def test_a_failure_of_the_tracing_does_not_reach_the_tool(run_executor):
    run_executor(
        """
async def tool():
    return 1

def broken(*args, **kwargs):
    raise RuntimeError("tracing is broken")

for name in ("get_tracer", "_reported_error", "_record_duration"):
    original = getattr(spans, name)
    setattr(spans, name, broken)
    output, _ = asyncio.run(execute("print(await tool())", tool=tool))
    setattr(spans, name, original)
    assert output.strip() == "1", (name, output)
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_odd_values_do_not_lose_a_span(run_traced, capture):
    run_traced(
        """
import pandas

class NoText:
    def __repr__(self):
        raise RuntimeError("no text")
class NoAttributes:
    def __getattr__(self, name):
        raise RuntimeError("no attributes")
class OddError(Exception):
    def __str__(self):
        raise RuntimeError("no text")
    def __getattr__(self, name):
        raise RuntimeError("no attributes")

table = pandas.DataFrame({"a": [1, 2]})
loop = {}
loop["loop"] = loop
values = {
    "NoText": NoText(), "attributes": NoAttributes(), "loop": loop, "nested": {"x": [NoText()]},
    "keys": {NoText(): 1}, "surrogate": "\\ud800", "number": 10**400, "generator": (i for i in "x"),
    "nan": float("nan"), "table": table, "class": NoText, "status": {"status": table},
}
errors = {"table": {"error": table}, "text": {"error": NoText()}, "message": {"status": "exception", "message": NoText()}}

async def call(value, *args):
    async def tool(argument=None):
        return value
    memory.clear()
    assert await hooks.call_tool("tool", tool, args, {}) is value
    return one("execute_tool tool").status.status_code.name

async def main():
    for label, value in values.items():
        assert await call(value) == "UNSET" and await call(1, value) == "UNSET", label
    for label, value in errors.items():
        assert await call(value) == "ERROR", label

    async def fail():
        raise OddError()
    memory.clear()
    try:
        await hooks.call_tool("fails", fail, (), {})
    except OddError:
        pass
    failed = one("execute_tool fails")
    assert failed.status.status_code.name == "ERROR" and failed.attributes["error.type"] == "OddError"

asyncio.run(main())
assert [p.count for p in points("gen_ai.execute_tool.duration") if p.attributes["gen_ai.tool.name"] == "fails"] == [1]
""",
        capture=capture,
    )


def test_a_broken_log_pipeline_of_the_host_does_not_change_the_span(run_executor):
    run_executor(
        """
from opentelemetry._logs import set_logger_provider
from opentelemetry.sdk._logs import LoggerProvider

logger_provider = LoggerProvider()
class Broken:
    def on_emit(self, record):
        raise RuntimeError("the log pipeline is broken")
    def shutdown(self): pass
    def force_flush(self, timeout_millis=0): return True
logger_provider.add_log_record_processor(Broken())
set_logger_provider(logger_provider)

async def fail():
    raise ValueError()
asyncio.run(execute("await fail()", fail=fail))
assert status("execute_tool fail") == ("ERROR", "ValueError")
assert one("execute_tool fail").events[0].name == "exception"
counts = {p.attributes["gen_ai.tool.name"]: p.attributes["error.type"] for p in points("gen_ai.execute_tool.duration")}
assert counts == {"fail": "ValueError", "execute_code": "ValueError"}, counts
"""
    )


@pytest.mark.parametrize("tracing", ["off", "otel"])
def test_the_context_of_tool_calls_from_a_sandbox(run_python, otel_on, tracing):
    run_python(
        f"tracing = {tracing!r}"
        + """
import asyncio, contextvars
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import tool_callback
from cuga.backend.observability.otel.bootstrap import init_otel

assert init_otel() is (tracing == "otel")
variable = contextvars.ContextVar("variable", default="unset")

async def set_it():
    variable.set("set")
async def read_it():
    return variable.get()

async def main():
    async with tool_callback.registered_block({"set_it": set_it, "read_it": read_it}, "thread", 60) as block:
        async def call(name):
            _, payload = await tool_callback.handle_call({"block": block.block_id, "token": block.token, "name": name})
            return payload["result"]
        await call("set_it")
        return await call("read_it")

# Off: one tool sees what another one set, as before tracing existed.
assert asyncio.run(main()) == ("set" if tracing == "off" else "unset")
""",
        {**otel_on, "DYNACONF_OBSERVABILITY__TRACING": tracing},
    )


def test_a_failed_tool_is_also_a_log_record(run_executor):
    run_executor(
        """
from opentelemetry._logs import set_logger_provider
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

logs, logger_provider = InMemoryLogRecordExporter(), LoggerProvider()
logger_provider.add_log_record_processor(SimpleLogRecordProcessor(logs))
set_logger_provider(logger_provider)

async def fail():
    raise ValueError("SECRET")

asyncio.run(execute("await fail()", fail=fail))
record = logs.get_finished_logs()[0].log_record
assert record.event_name == "gen_ai.execute_tool.exception" and record.severity_number.value == 13
assert dict(record.attributes) == {"exception.type": "ValueError"}
assert record.span_id == one("execute_tool fail").context.span_id
"""
    )
