"""Which IDs of a caller CUGA records: the trace, the session and the conversation."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

RUN_API = {"CUGA_EVENTS_ENABLED": "true", "CUGA_RUN_TOKEN": "x"}  # the server has /run only with these
TRACE_ID, SPAN_ID = "0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331"
SERVER = (
    f"""
from types import SimpleNamespace
from fastapi.testclient import TestClient
from cuga.backend.server import main as server
from cuga.backend.server.auth import dependencies as auth
from cuga.backend.server.conversation_history import get_conversation_db

TRACE_ID, SPAN_ID = "{TRACE_ID}", "{SPAN_ID}"
"""
    + """
IDS = {"traceparent": f"00-{TRACE_ID}-{SPAN_ID}-01", "baggage": "session.id=SESSION,user.id=SECRET"}
client = TestClient(server.app, raise_server_exceptions=False)  # the real application, without its startup

def post(path, body=None, **headers):
    memory.clear()
    return client.post(path, json=body or {"query": "x"}, headers={**IDS, **headers})
"""
)


def test_a_refused_request_is_a_trace_of_its_own(run_traced):
    run_traced(
        SERVER
        + """
auth._auth_enabled = lambda: True
from opentelemetry.sdk.trace import SpanProcessor
started = []
class Host(SpanProcessor):  # a host application sees each span when it starts, also one that never ends
    def on_start(self, span, parent_context=None):
        started.append(span.to_json())
provider.add_span_processor(Host())

def refused(path, status, **headers):
    response = post(path, **{"X-Thread-ID": "CONVERSATION", **headers})
    assert response.status_code == status, response.text
    (span,) = recorded()
    assert dict(span.attributes) == {
        "http.request.method": "POST", "http.route": path, "http.response.status_code": status,
    }
    assert (span.name, span.kind.name, span.status.status_code.name) == (f"POST {path}", "SERVER", "UNSET")
    assert span.parent is None and not span.links and span.start_time < span.end_time
    assert f"{span.context.trace_id:032x}" != TRACE_ID and not span.context.trace_state
    for private in (TRACE_ID, SPAN_ID, "SESSION", "CONVERSATION", "SECRET"):
        assert private not in text(), private
    for private in ("SESSION", "CONVERSATION"):
        assert started and private not in "".join(started), private

for path in ("/stream", "/run"):
    refused(path, 401)
    # What the sender asks for has no effect: not to record the request, or a broken header.
    refused(path, 401, traceparent=f"00-{TRACE_ID}-{SPAN_ID}-00", tracestate="x=SECRET")
    refused(path, 401, traceparent="SECRET", baggage="=;,SECRET")

# A host application that already took over the trace of the caller.
from opentelemetry.context import attach
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
async def host_app(scope, receive, send):
    attach(TraceContextTextMapPropagator().extract(IDS))
    await server.app(scope, receive, send)
direct, client = client, TestClient(host_app)
refused("/stream", 401)
client = direct

# Logged in, but without the role to chat.
async def user(request):
    return SimpleNamespace(sub="u", roles=["other"])
auth.get_current_user, auth._authorization_enabled = user, lambda: True
refused("/stream", 403)
""",
        env=RUN_API,
    )


def test_a_request_that_fails_before_its_login_has_passed(run_traced):
    run_traced(
        SERVER
        + """
from fastapi import HTTPException
from cuga.backend.server import run_routes
from cuga.backend.server.auth import oidc_client

def sent(path, status, own_trace, **headers):
    response = post(path, **{"X-Thread-ID": "CONVERSATION", **headers})
    assert response.status_code == status, (path, response.status_code, response.text)
    span = one(f"POST {path}")
    assert span.attributes["http.response.status_code"] == status
    assert (span.status.status_code.name, span.attributes.get("error.type")) == (
        ("ERROR", span.attributes["error.type"]) if status >= 500 else ("UNSET", None)
    )
    if own_trace:
        assert span.parent is None and f"{span.context.trace_id:032x}" != TRACE_ID
        for private in (TRACE_ID, SPAN_ID, "SESSION", "CONVERSATION", "SECRET"):
            assert private not in text(), (path, status, private)
    else:
        assert f"{span.context.trace_id:032x}" == TRACE_ID and span.attributes["session.id"] == "SESSION"

login = {"Authorization": "Bearer SECRET"}
auth._auth_enabled = lambda: True
# No client for the identity provider, and one that does not answer.
oidc_client.get_oidc_client = lambda: None
sent("/stream", 503, True, **login)
async def unreachable():
    raise ConnectionError("SECRET")
oidc_client.get_oidc_client = lambda: SimpleNamespace(get_discovery=unreachable)
sent("/stream", 500, True, **login)

# The login passes, and the request fails later.
def validator(sub):
    user = SimpleNamespace(sub=sub, roles=["ServiceUser"])
    return SimpleNamespace(jwks_uri="x", validate_and_decode=lambda token: {}, to_user_info=lambda payload: user)
async def found(token):
    return validator("u")
auth._get_validator_for_token = found
async def fails(*args, **kwargs):
    raise HTTPException(status_code=500, detail="x")
server._require_continuable_conversation = fails
sent("/stream", 500, False, **login)
async def breaks(*args, **kwargs):  # nobody catches this one
    raise ValueError("SECRET")
server._require_continuable_conversation = breaks
sent("/stream", 500, False, **login)
server._require_continuable_conversation = fails

# /run has a token of its own.
run_routes._ASSERT_THREAD_ACCESS = fails
sent("/run", 500, False, **{"X-Gateway-Token": "x"})
sent("/run", 401, True, **{"X-Gateway-Token": "wrong"})

# Login switched off.
auth._auth_enabled = lambda: False
sent("/stream", 500, False)
""",
        env=RUN_API,
    )


def test_the_registry_keeps_the_trace_of_a_refused_call(run_traced):
    run_traced(
        SERVER
        + """
from cuga.backend.tools_env.registry.registry.api_registry_server import app
from cuga.backend.observability.otel.hooks import RequestSpans
from starlette.responses import PlainTextResponse
(middleware,) = [m for m in app.user_middleware if m.cls is RequestSpans]
async def refuses(scope, receive, send):  # the registry answers with the 401 of the service behind a tool
    await PlainTextResponse("no", 401)(scope, receive, send)
TestClient(RequestSpans(refuses, **middleware.kwargs)).post("/functions/call", headers=IDS)
(span,) = recorded()
assert f"{span.context.trace_id:032x}" == TRACE_ID and span.attributes["http.response.status_code"] == 401
assert "SESSION" not in text() and "SECRET" not in text()
"""
    )


def test_the_conversation_of_another_user_is_not_recorded(run_traced):
    run_traced(
        SERVER
        + """
logged_in = "a"
async def user(request):
    return SimpleNamespace(sub=logged_in, roles=[])
for module in (auth, server):
    module.get_current_user = user
auth._authorization_enabled = lambda: False
server.app.dependency_overrides[server.require_chat_access] = lambda: SimpleNamespace(sub=logged_in, roles=[])
if not any(getattr(route, "path", None) == "/extension/agent_query" for route in server.app.routes):
    server.app.add_api_route("/extension/agent_query", server.extension_agent_query, methods=["POST"])
from cuga.backend.server import run_routes
async def no_failure(request):
    return None
async def same_user(request):
    return logged_in
run_routes._run_auth_failure, run_routes._authenticated_user_id = no_failure, same_user
server.app_state.agent_id = "cuga-default"
server.app_state.agent = SimpleNamespace(graph=None)  # the turn stops right after the checks
asyncio.run(get_conversation_db().create_conversation("OWNED", "a", "cuga-default"))

requests = {
    "/stream": lambda: post("/stream", **{"X-Thread-ID": "OWNED"}),
    "/run": lambda: post("/run", {"query": "x", "thread_id": "OWNED"}),
    "/extension/agent_query": lambda: post("/extension/agent_query", {"query": "x", "request_id": "OWNED"}),
}
logged_in = "b"
for path, send in requests.items():
    response = send()
    assert response.status_code == 404, (path, response.status_code, response.text)
    span = one(f"POST {path}")  # not a failed login: the trace and the session of the caller stay
    assert f"{span.context.trace_id:032x}" == TRACE_ID and span.attributes["session.id"] == "SESSION"
    assert "OWNED" not in text() and "SECRET" not in text(), path

# The event stream has the same check, for every other way in.
async def turn(user_id):
    memory.clear()
    async for _ in server.event_stream("x", thread_id="OWNED", user_id=user_id, claim_owner=False):
        pass
    return one("invoke_agent CugaAgent").attributes
found = asyncio.run(turn("b"))
assert found["cuga.outcome"] == "failed" and "OWNED" not in text(), found
found = asyncio.run(turn("a"))
assert found["gen_ai.conversation.id"] == "OWNED", found
""",
        env={**RUN_API, "CUGA_DBS_DIR": ".", "DYNACONF_POLICY__ENABLED": "false"},
    )


def test_the_session_of_the_caller(run_traced):
    run_traced(
        SERVER
        + """
from opentelemetry import baggage, context
from cuga.backend.observability.otel.hooks import RequestSpans
from starlette.responses import PlainTextResponse

sent = []
@hooks.traced_stream
async def turn(query):
    async def tool():
        sent.append((hooks.trace_headers({}), dict(baggage.get_all())))
    await hooks.call_tool("lookup", tool, (), {})
    yield "x"
async def work(scope, receive, send):
    async for _ in turn("x"):
        pass
    await PlainTextResponse("ok")(scope, receive, send)
app = TestClient(RequestSpans(work, frozenset({"/stream"}), from_users=True))

def sessions(value):
    memory.clear()
    app.post("/stream", headers=value if isinstance(value, list) else {"baggage": value})
    return {s.name: s.attributes.get("session.id") for s in recorded()}

# On the request and on the agent run. No other value of the baggage is recorded, and none goes further.
found = sessions("user.id=SECRET,session.id=a%20%3Bb;property=1")
assert found == {"POST /stream": "a ;b", "invoke_agent CugaAgent": "a ;b", "execute_tool lookup": None}, found
((headers, values),) = sent
assert set(headers) == {"traceparent", "x-cuga-tool-span"} and not values, (headers, values)
assert "SECRET" not in text()
# Nothing that anybody sends reaches the log.
import logging
logged = []
class Keep(logging.Handler):
    def emit(self, record):
        logged.append(record.getMessage())
logging.getLogger().addHandler(Keep())
assert sessions([("baggage", "session.id=a+b%20c")])["POST /stream"] == "a+b c"  # percent-encoding only
for noise in ("SECRET", "SECRET=" + "x" * 9000, "session.id=" + "SECRET" * 2000, "a b=SECRET"):
    found = sessions([("baggage", noise), ("baggage", "session.id=a")])
    assert found["POST /stream"] == "a", (noise[:20], found)
assert "SECRET" not in "".join(logged), logged
assert set(sessions("session.id=" + "x" * 256).values()) == {"x" * 256, None}
for bad in ("", "x", "session.id", "session.id=", "session.id=" + "x" * 257, "=,=;%%%", "session.id=\\u00ff%ff".encode("latin-1")):
    found = sessions(bad)
    assert set(found) == {"POST /stream", "invoke_agent CugaAgent", "execute_tool lookup"}, (bad, found)
    assert isinstance(bad, bytes) or set(found.values()) == {None}, (bad, found)

# Several headers are one list.
found = sessions([("baggage", "session.id=a;x=1"), ("Baggage", "user.id=SECRET")])
assert found["POST /stream"] == found["invoke_agent CugaAgent"] == "a" and "SECRET" not in text(), found

# The SDK: the baggage in the context of the host application.
memory.clear()
context.attach(baggage.set_baggage("session.id", "HOST"))
with hooks.agent_run("cuga.invoke", "x", "t"):
    pass
assert one("invoke_agent CugaAgent").attributes["session.id"] == "HOST"
"""
    )
