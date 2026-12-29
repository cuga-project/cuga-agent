"""What CUGA sends to the registry, and the spans that the registry records."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

REGISTRY = """
from types import SimpleNamespace
from mcp.types import TextContent
from cuga.backend.tools_env.registry.registry.api_registry import ApiRegistry
from cuga.backend.tools_env.registry.registry import api_registry_server
from cuga.backend.tools_env.registry.utils import api_utils

class Tools:
    server_by_tool, trm_tools = {"app_lookup": "app"}, {}
    result = [TextContent(type="text", text='{"found": 1}')]

    async def call_tool(self, *args, **kwargs):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

registry = ApiRegistry(client=Tools())

def call(**more):
    arguments = {"q": "TEXT-ARGUMENT", "password": "SECRET"}
    return registry.call_function(app_name="app", function_name="app_lookup", arguments=arguments, **more)
"""


def test_the_trace_headers_of_a_registry_call(run_traced):
    run_traced(
        REGISTRY
        + """
sent = []

class Response:
    status = 200
    async def text(self):
        return "{}"
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass

class Session:
    def post(self, url, json, headers, timeout):
        sent.append(headers)
        return Response()

async def post():
    await api_utils.post_registry_call(Session(), "http://registry", {}, 5)

async def main():
    await post()  # no span is open
    await hooks.call_tool("lookup", post, (), {})
    with hooks.agent_run("cuga.invoke", "x", "t"):
        await post()  # code that calls the registry without a tool of CUGA

asyncio.run(main())
ids = [f"{one(n).context.span_id:016x}" for n in ("execute_tool lookup", "invoke_agent CugaAgent")]
assert "traceparent" not in sent[0] and "x-cuga-tool-span" not in sent[0]
assert sent[1]["traceparent"].split("-")[2] == ids[0] and sent[1]["x-cuga-tool-span"] == "lookup"
assert sent[2]["traceparent"].split("-")[2] == ids[1] and "x-cuga-tool-span" not in sent[2]
assert api_utils._CALL_HEADERS == {"accept": "application/json", "Content-Type": "application/json"}
"""
    )


@pytest.mark.parametrize("tracing", ["off", "otel"])
def test_the_code_for_a_sandbox(run_python, otel_on, tracing):
    run_python(
        f"tracing = {tracing!r}"
        + """
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.call_api_helper import CallApiHelper
from cuga.backend.observability.otel import hooks
from cuga.backend.observability.otel.bootstrap import init_otel

assert init_otel() is (tracing == "otel")
plain = CallApiHelper.create_remote_call_api_code("http://registry")
headers = '            headers={"Content-Type": "application/json", "accept": "application/json"'
assert headers + "},\\n" in plain  # as before tracing existed
with hooks.agent_run("cuga.invoke", "x", "t"):
    code = CallApiHelper.create_remote_call_api_code("http://registry")
compile(code, "sandbox", "exec")
if tracing == "off":
    assert code == plain
else:
    before, after = code.split(headers)
    header, rest = after.split("}", 1)
    assert before + headers + "}" + rest == plain
    assert header.startswith(', "traceparent": "00-') and len(header) == len(', "traceparent": ""') + 55
""",
        {**otel_on, "DYNACONF_OBSERVABILITY__TRACING": tracing},
    )


@pytest.mark.parametrize("capture", [False, True])
def test_a_call_in_the_registry(run_traced, capture):
    run_traced(
        REGISTRY
        + f"capture = {capture}"
        + """
asyncio.run(call(auth_config=None, knowledge_run_token="SECRET-TOKEN"))
span = one("execute_tool app_lookup")
assert span.attributes["gen_ai.tool.type"] == "extension" and span.status.status_code.name == "UNSET"
assert "SECRET" not in text() and ("TEXT-ARGUMENT" in text()) == capture
if capture:
    assert span.attributes["gen_ai.tool.call.arguments"] == {"q": "TEXT-ARGUMENT", "password": "***"}
""",
        capture=capture,
    )


def test_errors_of_a_call_in_the_registry(run_traced):
    run_traced(
        REGISTRY
        + """
failures = [
    Exception("SECRET"),  # call_function returns it as {"status": "exception"}
    [TextContent(type="text", text='{"status": "exception", "message": "SECRET"}')],
    [TextContent(type="text", text='{"error": "SECRET"}')],
]
for Tools.result in failures:
    memory.clear()
    try:
        asyncio.run(call())
    except Exception:
        pass
    assert one("execute_tool app_lookup").status.status_code.name == "ERROR", Tools.result
    assert "SECRET" not in text()

for Tools.result in ([], [TextContent(type="text", text='{"error": broken')], [TextContent(type="text", text="[1]")]):
    memory.clear()
    asyncio.run(call())
    assert one("execute_tool app_lookup").status.status_code.name == "UNSET", Tools.result
"""
    )


def test_a_tool_that_the_caller_recorded_is_not_recorded_again(run_traced):
    run_traced(
        REGISTRY
        + """
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

async def endpoint(request):
    await call()
    return PlainTextResponse("ok")

(middleware,) = [m for m in api_registry_server.app.user_middleware if m.cls is hooks.RequestSpans]
app = Starlette(routes=[Route("/functions/call", endpoint, methods=["POST"])], middleware=[middleware])
client = TestClient(app)
state = {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01", "tracestate": "a=SECRET"}
client.post("/functions/call", headers={"x-cuga-tool-span": "app_lookup", **state})
request = one("POST /functions/call")
assert set(tree()) == {"POST /functions/call"} and request.parent.trace_id == request.context.trace_id
assert not request.context.trace_state  # code in a sandbox can write any text there
# An unusual name survives the header.
async def odd():
    return dict(hooks.trace_headers({}))
odd_name = "tool a/\\u00fc"
Tools.server_by_tool = {**Tools.server_by_tool, odd_name: "app"}
headers = asyncio.run(hooks.call_tool(odd_name, odd, (), {}))
async def odd_endpoint(request):
    await registry.call_function("app", odd_name, {})
    return PlainTextResponse("ok")
memory.clear()
TestClient(Starlette(routes=[Route("/functions/call", odd_endpoint, methods=["POST"])], middleware=[middleware])).post("/functions/call", headers=headers)
assert set(tree()) == {"POST /functions/call"}, tree()
# A tool of CUGA that calls another tool of the registry: that is a second tool call.
for other in ("some_tool", ""):
    memory.clear()
    client.post("/functions/call", headers={"x-cuga-tool-span": other})
    assert tree() == {"execute_tool app_lookup": "POST /functions/call", "POST /functions/call": None}, tree()
# The same in an application that already records the request.
from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware
client = TestClient(OpenTelemetryMiddleware(app, exclude_spans=["receive", "send"]))
for header, expected in (("app_lookup", {}), ("some_tool", {"execute_tool app_lookup": "POST /functions/call"})):
    memory.clear()
    client.post("/functions/call", headers={"x-cuga-tool-span": header})
    assert tree() == {**expected, "POST /functions/call": None}, tree()
    assert one("POST /functions/call").instrumentation_scope.name != "cuga"
"""
    )


@pytest.mark.parametrize("capture", [False, True])
def test_a_name_that_the_registry_does_not_have_is_not_recorded(run_traced, capture):
    run_traced(
        REGISTRY
        + """
Tools.result = Exception("not found")
for call_result in (
    registry.call_function("SECRET", "SECRET text", {}), registry.call_function("SECRET", function_name="SECRET", arguments={})
):
    try:
        asyncio.run(call_result)
    except Exception:
        pass
Tools.server_by_tool = None  # a registry that is not ready
try:
    asyncio.run(call())
except Exception:
    pass
unknown = [s for s in recorded() if s.name == "execute_tool unknown_tool"]
assert len(unknown) == 3 and unknown[0].attributes["gen_ai.tool.name"] == "unknown_tool"
assert {p.attributes["gen_ai.tool.name"] for p in points("gen_ai.execute_tool.duration")} == {"unknown_tool"}
names = [(s.name, s.attributes.get("gen_ai.tool.name")) for s in recorded()]
assert "SECRET" not in str(names)
""",
        capture=capture,
    )
