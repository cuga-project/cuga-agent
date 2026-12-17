"""MCP gateway tools that run as the signed-in user.

A local HTTP server plays the platform IAM (user token exchange) and the registry.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aiohttp
import pytest
from starlette.requests import Request
from cryptography.fernet import Fernet

from cuga.backend.server.auth import gateway_tokens
from cuga.backend.tools_env.registry import mcp_gateway
from cuga.backend.tools_env.registry.config.config_loader import _create_service_config
from cuga.backend.tools_env.registry.mcp_manager.mcp_manager import MCPManager
from cuga.backend.tools_env.registry.utils.api_utils import post_registry_call
from cuga.config import settings

pytestmark = pytest.mark.unit

INSTANCE = "7f3c9a10-5d2e-4b8a-9c61-0e4f2a7b8d93"
URL = f"https://gw.example.com/?instance={INSTANCE}"


class FakeServer:
    def __init__(self):
        self.exchanges = 0
        self.iam_status, self.iam_message = 200, ""
        self.registry_headers: list[str | None] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path.startswith(f"/api/2.0/services/{INSTANCE}/token"):
                    if server.iam_status != 200:
                        return self._send(server.iam_status, {"message": server.iam_message})
                    server.exchanges += 1
                    return self._send(200, {"token": f"instance-token-{server.exchanges}"})
                if self.path.startswith("/functions/call"):
                    token = self.headers.get(mcp_gateway.USER_TOKEN_HEADER)
                    server.registry_headers.append(token)
                    if not token:
                        return self._send(401, mcp_gateway.user_token_required_body(INSTANCE))
                    return self._send(200, {"ok": True, "token_seen": token})
                return self._send(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture(autouse=True)
def allowed_gateway_hosts(monkeypatch):
    monkeypatch.setattr(mcp_gateway, "allowed_hosts", lambda: ["gw.example.com", "127.0.0.1"])


@pytest.fixture
def fake(monkeypatch):
    f = FakeServer()
    monkeypatch.setattr(
        mcp_gateway,
        "gateway_settings",
        lambda: {"iam_url": f.url, "iam_verify": True, "gateway_verify": True},
    )
    # The key is read through settings (secrets.db_encryption_key = "env://CUGA_SECRET_KEY").
    monkeypatch.setattr(settings.secrets, "db_encryption_key", Fernet.generate_key().decode())
    gateway_tokens._cache.clear()
    gateway_tokens._locks.clear()
    yield f
    f.server.shutdown()


@pytest.fixture
def no_provider():
    """Run the test in a context without a provider."""
    token = gateway_tokens._provider.set(None)
    yield
    gateway_tokens._provider.reset(token)


# --- cookie ------------------------------------------------------------------------------


def test_idp_cookie_round_trip_is_bound_to_the_session(fake):
    cookie = gateway_tokens.encode_idp_cookie("idp-token", "session-a")
    assert cookie and "idp-token" not in cookie
    assert gateway_tokens.decode_idp_cookie(cookie, "session-a") == "idp-token"
    assert gateway_tokens.decode_idp_cookie(cookie, "session-b") is None
    assert gateway_tokens.decode_idp_cookie("not-a-cookie", "session-a") is None


def test_idp_cookie_expires(fake):
    cookie = gateway_tokens.encode_idp_cookie("idp-token", "session-a")
    time.sleep(2.1)  # Fernet counts age in whole seconds
    assert gateway_tokens.decode_idp_cookie(cookie, "session-a", max_age=1) is None


def test_no_cookie_without_an_encryption_key(monkeypatch):
    monkeypatch.setattr(settings.secrets, "db_encryption_key", None)
    assert gateway_tokens.encode_idp_cookie("idp-token", "session-a") is None
    assert not gateway_tokens.user_tokens_available()


async def test_provider_uses_only_the_credential_selected_by_authentication(fake, monkeypatch):
    from cuga.backend.server.auth import dependencies
    from cuga.backend.server.auth.models import UserInfo

    class Validator:
        jwks_uri = "test"

        def validate_and_decode(self, token):
            return {"sub": {"session-a": "alice", "session-b": "bob"}[token]}

        def to_user_info(self, payload):
            return UserInfo(sub=payload["sub"])

    async def validator_for_token(token):
        return Validator()

    monkeypatch.setattr(dependencies, "_auth_enabled", lambda: True)
    monkeypatch.setattr(dependencies, "_get_validator_for_token", validator_for_token)
    cookie = gateway_tokens.encode_idp_cookie("idp-a", "session-a")

    def request(bearer=None, session=None, idp=None):
        headers = []
        if bearer:
            headers.append((b"authorization", f"Bearer {bearer}".encode()))
        cookies = []
        if session:
            cookies.append(f"cuga_session={session}")
        if idp:
            cookies.append(f"{gateway_tokens.IDP_COOKIE_NAME}={idp}")
        if cookies:
            headers.append((b"cookie", "; ".join(cookies).encode()))
        return Request({"type": "http", "headers": headers, "method": "POST", "path": "/"})

    # Warm Alice's cache before testing the mixed-credential request.
    cookie_request = request(session="session-a", idp=cookie)
    alice = await dependencies.get_current_user(cookie_request)
    provider = gateway_tokens.provider_from_request(cookie_request, alice)
    assert await provider.token(INSTANCE) == "instance-token-1"
    assert "idp-a" not in repr(provider)

    matching = request(bearer="session-a", session="session-a", idp=cookie)
    matching_user = await dependencies.get_current_user(matching)
    assert (
        await gateway_tokens.provider_from_request(matching, matching_user).token(INSTANCE)
        == "instance-token-1"
    )

    mixed = request(bearer="session-b", session="session-a", idp=cookie)
    bob = await dependencies.get_current_user(mixed)
    assert bob.sub == "bob"
    assert gateway_tokens.provider_from_request(mixed, bob) is None
    assert fake.exchanges == 1

    bearer_only = request(bearer="session-b")
    assert (
        gateway_tokens.provider_from_request(bearer_only, await dependencies.get_current_user(bearer_only))
        is None
    )
    stolen = request(session="session-b", idp=cookie)
    assert gateway_tokens.provider_from_request(stolen, await dependencies.get_current_user(stolen)) is None
    assert gateway_tokens.provider_from_request(cookie_request, None) is None
    # A user object without proof of the selected credential is insufficient.
    assert gateway_tokens.provider_from_request(request(session="session-a", idp=cookie), alice) is None


# --- exchange ----------------------------------------------------------------------------


async def test_exchange_is_cached_per_user_and_instance(fake):
    alice = gateway_tokens.GatewayTokenProvider("alice", "idp-a")
    assert await alice.token(INSTANCE) == "instance-token-1"
    assert await alice.token(INSTANCE) == "instance-token-1"
    bob = gateway_tokens.GatewayTokenProvider("bob", "idp-b")
    assert await bob.token(INSTANCE) == "instance-token-2"
    other_credential = gateway_tokens.GatewayTokenProvider("alice", "idp-other")
    assert await other_credential.token(INSTANCE) == "instance-token-3"
    assert fake.exchanges == 3


@pytest.mark.parametrize(
    "status,message,expected",
    [
        (400, "No role assigned to the user for the scope", "no role on MCP gateway instance"),
        (400, "Invalid JWT [8] Audience is invalid", "same workspace"),
        (401, "jwt expired", "Sign in again"),
        (500, "boom", "answered 500"),
    ],
)
async def test_exchange_errors_are_messages_for_the_user(fake, status, message, expected):
    fake.iam_status, fake.iam_message = status, message
    with pytest.raises(gateway_tokens.GatewayAccessError, match=expected):
        await gateway_tokens.GatewayTokenProvider("alice", "idp-a").token(INSTANCE)


# --- agent -> registry -------------------------------------------------------------------


async def test_a_user_mode_call_is_retried_with_the_instance_token(fake):
    gateway_tokens.set_provider(gateway_tokens.GatewayTokenProvider("alice", "idp-a"))
    async with aiohttp.ClientSession() as session:
        status, text = await post_registry_call(session, f"{fake.url}/functions/call", {"app_name": "x"}, 10)
    assert status == 200
    assert json.loads(text)["token_seen"] == "instance-token-1"
    assert fake.registry_headers == [None, "instance-token-1"]


async def test_a_user_mode_call_without_a_user_is_refused(fake, no_provider):
    async with aiohttp.ClientSession() as session:
        status, text = await post_registry_call(session, f"{fake.url}/functions/call", {"app_name": "x"}, 10)
    assert status == 403
    assert "no signed-in user" in text
    assert fake.exchanges == 0


async def test_a_user_without_a_role_gets_the_message(fake):
    fake.iam_status, fake.iam_message = 400, "No role assigned"
    gateway_tokens.set_provider(gateway_tokens.GatewayTokenProvider("carol", "idp-c"))
    async with aiohttp.ClientSession() as session:
        status, text = await post_registry_call(session, f"{fake.url}/functions/call", {"app_name": "x"}, 10)
    assert status == 403 and "no role on MCP gateway instance" in text
    assert fake.registry_headers == [None]


async def test_other_errors_are_not_retried(fake):
    assert await gateway_tokens.retry_headers(500, "{}") is None
    assert await gateway_tokens.retry_headers(401, '{"detail": "Invalid token"}') is None
    assert await gateway_tokens.retry_headers(401, "not json") is None


# --- registry ----------------------------------------------------------------------------


def _config(run_as):
    return _create_service_config(
        "team_tools",
        {
            "url": URL,
            "gateway": {"run_as": run_as},
            "auth": {"type": "account_iam_apikey", "value": "db://k"},
        },
        is_mcp_server=True,
    )


def test_run_as_is_normalized():
    assert _config("user").gateway["run_as"] == "user"
    assert _config("service").gateway["run_as"] == "service"
    assert _config("anything").gateway["run_as"] == "service"
    assert mcp_gateway.user_mode_instance(_config("user")) == INSTANCE
    assert mcp_gateway.user_mode_instance(_config("service")) is None


def test_user_mode_call_transport_uses_the_call_token():
    mgr = MCPManager({"team_tools": _config("user")})
    with pytest.raises(Exception, match="runs as the signed-in user"):
        mgr._call_transport("team_tools", "get_time")
    reset = mcp_gateway.CALL_USER_TOKEN.set((INSTANCE, "instance-token-9"))
    try:
        transport = mgr._call_transport("team_tools", "get_time")
    finally:
        mcp_gateway.CALL_USER_TOKEN.reset(reset)
    assert transport.url == "https://gw.example.com/mcp/"
    assert transport.headers["Authorization"] == "Bearer instance-token-9"


def test_service_mode_call_transport_is_the_stored_one():
    mgr = MCPManager({"team_tools": _config("service")})
    mgr.mcp_transports["team_tools"] = stored = object()
    assert mgr._call_transport("team_tools", "get_time") is stored


# --- user mode without an API key --------------------------------------------------------


async def test_user_mode_entry_serves_saved_tool_definitions_without_a_credential():
    """No auth, no listing: the registry registers the saved tools and calls carry the user's token."""
    config = _create_service_config(
        "team_tools",
        {
            "url": URL,
            "gateway": {
                "run_as": "user",
                "tools": [
                    {
                        "name": "demo-time-add",
                        "description": "Add two numbers.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                        },
                    }
                ],
            },
            "include": ["demo-time-add"],
        },
        is_mcp_server=True,
    )
    assert config.auth is None
    mgr = MCPManager({"team_tools": config})
    assert await mgr._initialize_single_fastmcp_server("team_tools", config)
    assert mgr.server_by_tool == {"team_tools_demo_time_add": "team_tools"}
    assert mgr.original_tool_name_by_sanitized["team_tools_demo_time_add"] == "demo-time-add"
    params = mgr.tools_by_server["team_tools"][0]["function"]["parameters"]
    assert set(params.get("properties", {})) == {"a", "b"}
    schema = mgr.schemas["team_tools"]["tools"][0]
    assert schema["inputSchema"] == config.gateway["tools"][0]["inputSchema"]
    assert schema["outputSchema"] == {}
    assert mgr.mcp_transports["team_tools"] is None  # never used: each call builds its own


def test_saved_tools_are_ignored_in_service_mode():
    assert mcp_gateway.stored_tools(_config("service")) is None


async def test_discover_with_the_callers_own_token(fake, monkeypatch):
    seen = {}

    import httpx as _httpx

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        return _httpx.Response(
            200,
            json=[{"name": "demo-time-add", "gatewaySlug": "demo-time", "inputSchema": {"type": "object"}}],
        )

    real = _httpx.AsyncClient

    class Client(real):
        def __init__(self, *a, **kw):
            kw["transport"] = _httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(mcp_gateway.httpx, "AsyncClient", Client)
    result = await mcp_gateway.discover(URL, bearer_token="admin-instance-token")
    assert seen["auth"] == "Bearer admin-instance-token"
    assert result["servers"][0]["tools"][0] == {
        "name": "demo-time-add",
        "description": "",
        "inputSchema": {"type": "object"},
    }
    assert fake.exchanges == 0  # no API key exchange


async def test_discover_route_in_user_mode_needs_a_sign_in():
    from fastapi import HTTPException

    from cuga.backend.server.manage_routes.gateway_routes import GatewayDiscoverRequest, discover_gateway

    class Req:
        cookies = {}

    with pytest.raises(HTTPException) as e:
        await discover_gateway(GatewayDiscoverRequest(url=URL, run_as="user"), request=Req(), user=None)
    assert e.value.status_code == 400 and "Sign in" in e.value.detail


# --- review fixes ------------------------------------------------------------------------


def test_a_token_of_another_instance_is_never_sent_to_this_server():
    mgr = MCPManager({"team_tools": _config("user")})
    reset = mcp_gateway.CALL_USER_TOKEN.set(("8a1b2c3d-0000-4b8a-9c61-0e4f2a7b8d93", "token-of-b"))
    try:
        with pytest.raises(Exception, match="runs as the signed-in user"):
            mgr._call_transport("team_tools", "get_time")
    finally:
        mcp_gateway.CALL_USER_TOKEN.reset(reset)


def test_an_idp_cookie_over_the_browser_limit_is_not_set(fake):
    assert gateway_tokens.encode_idp_cookie("x" * 3200, "session-a") is None
    assert gateway_tokens.encode_idp_cookie("x" * 1500, "session-a")


async def test_an_invalid_instance_id_from_the_registry_is_not_exchanged(fake):
    gateway_tokens.set_provider(gateway_tokens.GatewayTokenProvider("alice", "idp-a"))
    body = json.dumps({"error": mcp_gateway.ERROR_USER_TOKEN_REQUIRED, "instance_id": "../../other/endpoint"})
    assert await gateway_tokens.retry_headers(401, body) is None
    with pytest.raises(gateway_tokens.GatewayAccessError, match="not valid"):
        await gateway_tokens.GatewayTokenProvider("alice", "idp-a").token("../../other/endpoint")
    assert fake.exchanges == 0


async def test_an_unreachable_iam_is_a_gateway_error(fake, monkeypatch):
    monkeypatch.setattr(
        mcp_gateway,
        "gateway_settings",
        lambda: {"iam_url": "http://127.0.0.1:1", "iam_verify": True, "gateway_verify": True},
    )
    with pytest.raises(mcp_gateway.GatewayError, match="IAM cannot be reached"):
        await gateway_tokens.GatewayTokenProvider("alice", "idp-a").token(INSTANCE)
    gateway_tokens.set_provider(gateway_tokens.GatewayTokenProvider("alice", "idp-a"))
    async with aiohttp.ClientSession() as session:
        status, text = await post_registry_call(session, f"{fake.url}/functions/call", {"app_name": "x"}, 10)
    assert status == 502 and "IAM cannot be reached" in text


async def test_discover_route_maps_an_unreachable_iam_to_502(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from cuga.backend.server.manage_routes.gateway_routes import GatewayDiscoverRequest, discover_gateway

    provider = SimpleNamespace(token=AsyncMock(side_effect=mcp_gateway.GatewayError("IAM cannot be reached")))
    monkeypatch.setattr(gateway_tokens, "provider_from_request", lambda request, user: provider)
    with pytest.raises(HTTPException) as raised:
        await discover_gateway(
            GatewayDiscoverRequest(url=URL, run_as="user"), request=SimpleNamespace(), user=SimpleNamespace()
        )
    assert raised.value.status_code == 502


async def test_unused_token_locks_are_pruned(fake):
    stale = ("old-user", "old-credential", INSTANCE)
    gateway_tokens._locks[stale] = __import__("asyncio").Lock()
    await gateway_tokens.GatewayTokenProvider("alice", "idp-a").token(INSTANCE)
    assert stale not in gateway_tokens._locks
    assert ("alice", gateway_tokens.GatewayTokenProvider("alice", "idp-a")._credential_hash, INSTANCE) in (
        gateway_tokens._cache
    )


def test_user_and_service_tokens_renew_at_the_same_margin():
    assert gateway_tokens.RENEW_BEFORE_SECONDS == mcp_gateway.RENEW_BEFORE_SECONDS == 300


async def test_the_extension_endpoint_passes_the_users_gateway_tokens(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from cuga.backend.server import main

    seen = {}

    async def fake_event_stream(*args, **kwargs):
        seen.update(kwargs)
        yield 'data: {"data": "done"}'

    provider = gateway_tokens.GatewayTokenProvider("alice", "idp-a")
    monkeypatch.setattr(main, "event_stream", fake_event_stream)
    monkeypatch.setattr(main, "_assert_thread_access", AsyncMock())
    monkeypatch.setattr(gateway_tokens, "provider_from_request", lambda request, user: provider)
    request = SimpleNamespace(json=AsyncMock(return_value={"query": "what time is it?"}))
    response = await main.extension_agent_query(request, current_user=SimpleNamespace(sub="alice"))
    async for _ in response.body_iterator:
        pass
    assert seen["gateway_tokens"] is provider
