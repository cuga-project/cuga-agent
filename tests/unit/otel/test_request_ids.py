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


USERS = """
from cuga.backend.server import run_routes

def login_as(sub, *roles):
    # The identity provider: any token is good, and belongs to this user.
    user = SimpleNamespace(sub=sub, name="NAME", email="EMAIL", roles=list(roles))
    validator = SimpleNamespace(jwks_uri="x", validate_and_decode=lambda token: {}, to_user_info=lambda payload: user)
    async def found(token):
        return validator
    auth._auth_enabled, auth._get_validator_for_token = lambda: True, found

async def tool():
    sent.append((hooks.trace_headers({}), dict(baggage.get_all())))
@hooks.traced_stream
async def turn(query, **more):  # stands for the event stream: a turn with a tool
    users.append(more.get("user_id"))
    await hooks.server_agent("cuga-default", None, "CONVERSATION")
    await hooks.call_tool("lookup", tool, (), {})
    yield 'event: Answer\\ndata: x\\n\\n'
from opentelemetry import baggage
sent, users = [], []
async def nothing(*args, **kwargs):
    return None
server.event_stream = run_routes._EVENT_STREAM = turn
server._require_continuable_conversation = server._assert_run_thread_access = nothing
server._assert_thread_access = run_routes._ASSERT_THREAD_ACCESS = nothing
server.app_state.agent = SimpleNamespace(graph=None)
if not any(getattr(route, "path", None) == "/extension/agent_query" for route in server.app.routes):
    server.app.add_api_route("/extension/agent_query", server.extension_agent_query, methods=["POST"])

BODY = {"query": "x", "thread_id": "t", "request_id": "t", "user_id": "BODY"}
LOGIN = {"Authorization": "Bearer x", "X-Thread-ID": "t", "X-User-Id": "HEADER"}
def found(path, **headers):
    response = post(path, BODY, **{**LOGIN, **headers})
    assert response.status_code == 200, (path, response.status_code, response.text)
    ids = {s.name: s.attributes.get("user.id") for s in recorded()}
    assert set(ids) == {f"POST {path}", "invoke_agent CugaAgent", "execute_tool lookup"}, ids
    for other in ("BODY", "HEADER", "SECRET", "NAME", "EMAIL"):
        assert other not in text(), (path, other)
    return set(ids.values())
PATHS = ("/stream", "/run", "/extension/agent_query")
"""


@pytest.mark.parametrize("capture", [True, False])
def test_the_user_who_is_logged_in(run_traced, capture):
    run_traced(
        SERVER
        + USERS
        + f"capture = {capture}"
        + """
login_as("USER", "ServiceUser")
for path in PATHS:
    assert found(path) == ({"USER"} if capture else {None}), path
    assert capture or "USER" not in text()
assert users == ["USER"] * 3, users  # the same one that CUGA works with
# What goes to the registry, and the baggage, do not have it. The metrics neither.
for headers, values in sent:
    assert set(headers) == {"traceparent", "x-cuga-tool-span"} and "USER" not in str(headers) and not values
assert "USER" not in reader.get_metrics_data().to_json()

if capture:
    login_as("x" * 256, "ServiceUser")
    assert found("/stream") == {"x" * 256}
    for sub in ("x" * 257, "default_user"):
        login_as(sub, "ServiceUser")
        assert found("/stream") == {None}, sub
""",
        capture=capture,
        env=RUN_API,
    )


def test_no_user_without_a_login(run_traced):
    run_traced(
        SERVER
        + USERS
        + """
# The token of /run belongs to a service. The user in the body is the word of the sender.
login_as("USER", "other")  # may not chat, so it is not the user of the run
assert found("/run", **{"X-Gateway-Token": "x"}) == {None}
assert users == ["BODY"] and "USER" not in text()
for path in PATHS[:1] + PATHS[2:]:
    assert post(path, BODY, **LOGIN).status_code == 403
    (span,) = recorded()
    assert "USER" not in text() and "user.id" not in span.attributes, path

auth._auth_enabled = lambda: False
for path in PATHS:
    assert found(path, **{"X-Gateway-Token": "x"}) == {None}, path

# A supervisor that the server runs gets the same user from /run. It is no login there either.
login_as("USER", "ServiceUser")
class Supervisor:
    async def invoke(self, query, *, user_id, **more):
        with hooks.agent_run("cuga.supervisor", query, "t") as run:
            await run.identify("desk", None, user_id)
        return SimpleNamespace(answer="x")
async def supervisor(retain):
    return Supervisor()
run_routes._get_supervisor, run_routes._release_supervisor = supervisor, nothing
for token, expected in (({}, "USER"), ({"X-Gateway-Token": "x", "Authorization": ""}, None)):
    response = post("/run", BODY, **{**LOGIN, **token})
    assert response.status_code == 200, response.text
    assert one("invoke_agent desk").attributes.get("user.id") == expected, text()
    assert one("POST /run").attributes.get("user.id") == expected and "BODY" not in text()
""",
        capture=True,
        env=RUN_API,
    )


def test_the_user_in_the_baggage_of_a_request_is_never_recorded(run_traced):
    run_traced(
        SERVER
        + USERS
        + """
from fastapi import FastAPI
from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware
from cuga.backend.server.a2a.runner import build_a2a_router_for_settings
from cuga.backend.observability.otel import http

class Supervisor:  # with a sub-agent and a tool. The caller names a user, which counts only outside a server.
    async def invoke(self, query, **more):
        async def crm():
            with hooks.agent_run("cuga.invoke", query, "own") as run:
                await run.identify(None, None)
                await hooks.call_tool("lookup", tool, (), {})
        with hooks.agent_run("cuga.supervisor", query, "t") as run:
            await run.identify("desk", None, "BODY")
            await hooks.call_tool("delegate_to_crm", crm, (), {})
        return SimpleNamespace(answer="x", error=None)

# The turn of the server with an agent of the SDK below it.
plain_turn = turn
async def turn_with_agent(query, **more):
    await Supervisor().invoke(query)
    async for event in plain_turn(query, **more):
        yield event
server.event_stream = run_routes._EVENT_STREAM = hooks.traced_stream(turn_with_agent)

server.app_state.a2a_supervisor = Supervisor()
get_conversation_db().claim_thread = nothing
server.app.include_router(
    build_a2a_router_for_settings(SimpleNamespace(supervisor_config_path="x.yaml"), server.app_state)
)
MESSAGE = {"role": "user", "messageId": "m", "parts": [{"kind": "text", "text": "x"}]}
CALL = {"jsonrpc": "2.0", "id": "1", "method": "message/send", "params": {"message": MESSAGE}}

def check(path, user, body=BODY, **headers):
    sent.clear()
    response = post(path, body, **headers)
    assert response.status_code == 200, (path, response.text)
    # The application took over the baggage: it reaches the tools. That is not CUGA's doing.
    assert sent and all(values == {"session.id": "SESSION", "user.id": "SECRET"} for _, values in sent), sent
    own = {s.name for s in recorded() if s.instrumentation_scope.name == "cuga"}
    assert {"invoke_agent desk", "invoke_agent crm", "execute_tool lookup"} <= own, own
    for private in ("SECRET", "BODY"):
        assert private not in text(), (path, private)
    found = {s.attributes.get("user.id") for s in recorded() if s.instrumentation_scope.name == "cuga"}
    assert found == {user}, (path, found)

plain = server.app
def mounted():
    outer = FastAPI()
    outer.mount("/", plain)
    return outer
for app in (OpenTelemetryMiddleware(plain), OpenTelemetryMiddleware(mounted())):
    client = TestClient(app, raise_server_exceptions=False)
    login_as("USER", "ServiceUser")
    for path in PATHS:
        check(path, "USER", **LOGIN)
    check("/run", None, **{"X-Gateway-Token": "x"})
    auth._auth_enabled = lambda: False
    for path in PATHS:
        check(path, None, **{"X-Gateway-Token": "x"})
    for path in ("/a2a", "/"):
        check(path, None, CALL)

# Also when the span of the request cannot be made.
def fails(*args):
    raise ValueError
http._is_of_this_request = fails
check("/a2a", None, CALL)
""",
        capture=True,
        env=RUN_API,
    )


def test_the_registry_does_not_record_the_user_in_the_baggage(run_traced):
    run_traced(
        SERVER
        + """
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.context import attach
from cuga.backend.tools_env.registry.registry.api_registry_server import app
async def host_app(scope, receive, send):  # took over the baggage, without a span of its own
    attach(W3CBaggagePropagator().extract(IDS))
    await app(scope, receive, send)
TestClient(host_app, raise_server_exceptions=False).post("/functions/call", json={}, headers=IDS)
assert one("POST /functions/call") and "SECRET" not in text(), text()
""",
        capture=True,
    )


def test_a_turn_of_the_server_never_reads_the_user_from_the_baggage(run_traced):
    run_traced(
        SERVER
        + """
from opentelemetry import baggage, context
server.app_state.agent_id = "cuga-default"
server.app_state.agent = SimpleNamespace(graph=None)  # the turn stops right after the checks
context.attach(baggage.set_baggage("user.id", "SECRET"))  # no middleware marked this as a request
async def turn():
    async for _ in server.event_stream("x", thread_id="t", user_id="u"):
        pass
asyncio.run(turn())
assert "user.id" not in one("invoke_agent CugaAgent").attributes and "SECRET" not in text()
""",
        capture=True,
        env={**RUN_API, "CUGA_DBS_DIR": ".", "DYNACONF_POLICY__ENABLED": "false"},
    )
