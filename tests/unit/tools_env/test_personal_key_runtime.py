"""Personal API keys at call time: registry decision, per-call transport header, agent retry."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from loguru import logger
from mcp.types import TextContent

from cuga.backend.secrets import personal_keys
from cuga.backend.server.auth import gateway_tokens
from cuga.backend.tools_env.registry import mcp_gateway
from cuga.backend.tools_env.registry.config.config_loader import _create_service_config
from cuga.backend.tools_env.registry.mcp_manager.mcp_manager import MCPManager, StreamableHttpTransport
from cuga.backend.tools_env.registry.utils.api_utils import post_registry_call

INSTANCE = "7f3c9a10-5d2e-4b8a-9c61-0e4f2a7b8d93"
OTHER_INSTANCE = "8a1b2c3d-0000-4b8a-9c61-0e4f2a7b8d93"
URL = f"https://gw.example.com/?instance={INSTANCE}"
KEY = "secret-val"  # pragma: allowlist secret
GITHUB_FN = "team_tools_github_create_issue"
JIRA_FN = "team_tools_jira_search"
PLAIN_FN = "team_tools_plain_ping"
GITHUB_TARGET = {"gateway_instance_id": INSTANCE, "server": "github"}


@pytest.fixture(autouse=True)
def allowed_gateway_hosts(monkeypatch):
    monkeypatch.setattr(mcp_gateway, "allowed_hosts", lambda: ["gw.example.com"])


_ABSENT = object()  # header_name left out of the saved server


def _config(
    run_as="service",
    github="personal",
    jira="personal_or_shared",
    header_format="bearer",
    header_name=_ABSENT,
):
    config = _create_service_config(
        "team_tools",
        {
            "url": URL,
            "gateway": {
                "run_as": run_as,
                "tools": [
                    {"name": "github-create_issue", "server": "github"},
                    {"name": "jira-search", "server": "jira"},
                    {"name": "plain-ping", "server": "plain"},
                ],
                "servers": [
                    {
                        "name": "github",
                        "credential": github,
                        "header_format": header_format,
                        **({} if header_name is _ABSENT else {"header_name": header_name}),
                    },
                    {"name": "jira", "credential": jira, "shared_ref": "jira-shared"},
                    {"name": "plain", "credential": "gateway"},
                ],
            },
            "auth": {"type": "account_iam_apikey", "value": "db://k"},
        },
        is_mcp_server=True,
    )
    config.gateway["secret_agent_id"] = "agent-1"
    return config


# --- registry ----------------------------------------------------------------------------


class Registry:
    """The registry's view of one gateway entry; records what a call saw."""

    def __init__(self, monkeypatch, config, enabled=True):
        from cuga.backend.tools_env.registry.registry import api_registry_server as server

        monkeypatch.setattr(personal_keys, "enabled", lambda: enabled)
        self.server = server
        self.seen: list = []
        mgr = SimpleNamespace(
            schema_urls={"team_tools": config},
            server_by_tool={GITHUB_FN: "team_tools", JIRA_FN: "team_tools", PLAIN_FN: "team_tools"},
            original_tool_name_by_sanitized={
                GITHUB_FN: "github-create_issue",
                JIRA_FN: "jira-search",
                PLAIN_FN: "plain-ping",
            },
            auth_config={},
        )

        async def call_function(**kwargs):
            self.seen.append(mcp_gateway.CALL_UPSTREAM_AUTH.get())
            return [TextContent(type="text", text='{"ok": true}')]

        self.reg = SimpleNamespace(
            show_apis_for_app=AsyncMock(return_value={}), call_function=AsyncMock(side_effect=call_function)
        )
        monkeypatch.setattr(server, "mcp_manager", mgr, raising=False)
        monkeypatch.setattr(server, "registry", self.reg, raising=False)
        monkeypatch.setattr(server, "database_mode", False)
        monkeypatch.setattr(server.rejected_call_guard, "check", lambda *a, **kw: None)

    async def call(self, function_name, headers=None, **fields):
        request = self.server.FunctionCallRequest(
            app_name="team_tools", function_name=function_name, args={}, **fields
        )
        return await self.server.call_mcp_function(
            request, http_request=SimpleNamespace(headers=headers or {})
        )


@pytest.mark.unit
async def test_registry_asks_for_personal_key(monkeypatch):
    registry = Registry(monkeypatch, _config())
    response = await registry.call(GITHUB_FN)
    assert response.status_code == 401
    assert json.loads(response.body) == {
        "error": "personal_key_required",
        "gateway_instance_id": INSTANCE,
        "server": "github",
        "message": "This tool needs your personal key for github.",
    }
    registry.reg.call_function.assert_not_awaited()


@pytest.mark.unit
async def test_personal_required_without_key_returns_key_required(monkeypatch):
    registry = Registry(monkeypatch, _config())
    response = await registry.call(GITHUB_FN, personal_key_absent=True)
    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["status"] == "exception"
    assert body["message"] == "This tool needs your personal key for github. Add it in My keys and try again."
    assert body["gateway_instance_id"] == INSTANCE and body["server"] == "github"
    registry.reg.call_function.assert_not_awaited()


@pytest.mark.unit
async def test_sandbox_key_required_text_says_keys_are_not_available(monkeypatch):
    registry = Registry(monkeypatch, _config())
    response = await registry.call(GITHUB_FN, personal_key_absent=True, personal_key_sandbox=True)
    body = json.loads(response.body)
    assert body["message"] == (
        "This tool needs your personal key for github, but personal keys are not available in "
        "sandboxed code runs, so this tool cannot be used here."
    )
    assert body["error_type"] == "PersonalKeyRequired"
    registry.reg.call_function.assert_not_awaited()
    # Without personal_key_absent the sandbox flag changes nothing: the registry asks for the key.
    response = await registry.call(GITHUB_FN, personal_key_sandbox=True)
    assert response.status_code == 401
    assert json.loads(response.body) == mcp_gateway.personal_key_required_body(INSTANCE, "github")


@pytest.mark.unit
async def test_sandbox_flag_does_not_block_the_shared_key(monkeypatch):
    import cuga.backend.secrets as secrets

    monkeypatch.setattr(secrets, "resolve_secret", lambda ref, *, agent_id=None: "shared")
    registry = Registry(monkeypatch, _config())
    response = await registry.call(JIRA_FN, personal_key_absent=True, personal_key_sandbox=True)
    assert response == {"ok": True}
    assert registry.seen == [(INSTANCE, "jira", "X-Upstream-Authorization", "Bearer shared")]


@pytest.mark.unit
async def test_personal_or_shared_uses_shared_ref(monkeypatch):
    import cuga.backend.secrets as secrets

    calls = []

    def fake_resolve(ref, *, agent_id=None):
        calls.append((ref, agent_id))
        return "shared"

    monkeypatch.setattr(secrets, "resolve_secret", fake_resolve)
    registry = Registry(monkeypatch, _config())
    response = await registry.call(JIRA_FN, personal_key_absent=True)
    assert response == {"ok": True}
    assert calls == [("jira-shared", "agent-1")]
    assert registry.seen == [(INSTANCE, "jira", "X-Upstream-Authorization", "Bearer shared")]
    assert mcp_gateway.CALL_UPSTREAM_AUTH.get() is None


@pytest.mark.unit
async def test_personal_or_shared_without_a_shared_value_returns_key_required(monkeypatch):
    import cuga.backend.secrets as secrets

    monkeypatch.setattr(secrets, "resolve_secret", lambda ref, *, agent_id=None: None)
    registry = Registry(monkeypatch, _config())
    response = await registry.call(JIRA_FN, personal_key_absent=True)
    assert response.status_code == 200
    assert json.loads(response.body)["message"] == (
        "This tool needs your personal key for jira. Add it in My keys and try again."
    )
    registry.reg.call_function.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize(
    "header_format,header_name,wire,expected",
    [
        ("bearer", _ABSENT, "X-Upstream-Authorization", f"Bearer {KEY}"),
        ("raw", _ABSENT, "X-Upstream-Authorization", KEY),
        ("raw", "X-API-Key", "X-API-Key", KEY),
        ("bearer", "X-Custom-Token", "X-Custom-Token", f"Bearer {KEY}"),
    ],
)
async def test_registry_sets_the_key_for_the_call_only(
    monkeypatch, header_format, header_name, wire, expected
):
    registry = Registry(monkeypatch, _config(header_format=header_format, header_name=header_name))
    response = await registry.call(GITHUB_FN, personal_key=KEY, personal_key_target=GITHUB_TARGET)
    assert response == {"ok": True}
    assert registry.seen == [(INSTANCE, "github", wire, expected)]
    assert mcp_gateway.CALL_UPSTREAM_AUTH.get() is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad",
    [
        "Cookie",
        "X-Upstream-Authorization",
        "X-Context-Forge-Gateway-Id",
        "Bad Header",
        "X_Key",
        "a.b",
        "",
        None,
        7,
    ],
)
async def test_invalid_header_name_sends_no_key_after_config_load(monkeypatch, bad):
    # The config goes through the real loader, which normalizes the servers once; the call
    # normalizes them again and must still find the name invalid.
    config = _config(header_name=bad)
    assert config.gateway["servers"][0]["header_name"] is None
    assert mcp_gateway.personal_key_need(config, "github-create_issue") is None
    registry = Registry(monkeypatch, config)
    response = await registry.call(GITHUB_FN, personal_key=KEY, personal_key_target=GITHUB_TARGET)
    assert response == {"ok": True}
    assert registry.seen == [None]


@pytest.mark.unit
def test_normalizing_twice_changes_nothing():
    servers = [
        {"name": "a", "credential": "personal"},
        {"name": "b", "credential": "personal", "header_name": "x-api-key"},
        {"name": "c", "credential": "personal", "header_name": "Cookie"},
        {"name": "d", "credential": "personal", "header_name": None},
    ]
    once = mcp_gateway.normalize_servers(servers)
    assert [s["header_name"] for s in once] == ["Authorization", "x-api-key", None, None]
    assert mcp_gateway.normalize_servers(once) == once


@pytest.mark.unit
def test_stored_header_of_another_spelling_is_replaced():
    mgr, stored = _manager()
    stored.headers["x-api-key"] = "old"  # pragma: allowlist secret
    bound = (INSTANCE, "github", "X-API-Key", "k")
    github = _with(
        mcp_gateway.CALL_UPSTREAM_AUTH,
        bound,
        lambda: mgr._call_transport("team_tools", "github-create_issue"),
    )
    assert {k: v for k, v in github.headers.items() if k.lower() == "x-api-key"} == {"X-API-Key": "k"}
    assert stored.headers["x-api-key"] == "old"


@pytest.mark.unit
async def test_registry_ignores_a_key_for_a_tool_without_a_personal_credential(monkeypatch):
    registry = Registry(monkeypatch, _config())
    response = await registry.call(PLAIN_FN)
    assert response == {"ok": True}
    response = await registry.call(PLAIN_FN, personal_key=KEY, personal_key_target=GITHUB_TARGET)
    assert response == {"ok": True}
    assert registry.seen == [None, None]


def _log_sink(level="DEBUG"):
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level=level)
    return logged, sink


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["sec\nret", "sec\rret", "nul\x00", "tök€n", "   ", "x\u00a0y"])
async def test_an_invalid_personal_key_is_never_sent_or_shown(monkeypatch, bad):
    registry = Registry(monkeypatch, _config())
    logged, sink = _log_sink()
    try:
        response = await registry.call(GITHUB_FN, personal_key=bad, personal_key_target=GITHUB_TARGET)
    finally:
        logger.remove(sink)
    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["message"] == "This tool needs your personal key for github. Add it in My keys and try again."
    registry.reg.call_function.assert_not_awaited()
    text = "\n".join(logged)
    assert INSTANCE in text and "github" in text
    if bad.strip():
        assert bad.strip() not in text and bad.strip() not in response.body.decode()


@pytest.mark.unit
async def test_a_personal_key_is_stripped(monkeypatch):
    registry = Registry(monkeypatch, _config())
    response = await registry.call(GITHUB_FN, personal_key=f"  {KEY}\n", personal_key_target=GITHUB_TARGET)
    assert response == {"ok": True}
    assert registry.seen == [(INSTANCE, "github", "X-Upstream-Authorization", f"Bearer {KEY}")]


@pytest.mark.unit
async def test_an_invalid_shared_value_is_never_sent_or_shown(monkeypatch):
    import cuga.backend.secrets as secrets

    shared = "shared-secret\x00x"  # pragma: allowlist secret
    monkeypatch.setattr(secrets, "resolve_secret", lambda ref, *, agent_id=None: shared)
    registry = Registry(monkeypatch, _config())
    logged, sink = _log_sink()
    try:
        response = await registry.call(JIRA_FN, personal_key_absent=True)
    finally:
        logger.remove(sink)
    assert response.status_code == 200
    assert json.loads(response.body)["message"].startswith("This tool needs your personal key for jira.")
    registry.reg.call_function.assert_not_awaited()
    text = "\n".join(logged)
    assert INSTANCE in text and "jira" in text
    assert "shared-secret" not in text and "shared-secret" not in response.body.decode()


@pytest.mark.unit
async def test_a_shared_value_is_stripped(monkeypatch):
    import cuga.backend.secrets as secrets

    monkeypatch.setattr(secrets, "resolve_secret", lambda ref, *, agent_id=None: "shared-secret\n")
    registry = Registry(monkeypatch, _config())
    assert await registry.call(JIRA_FN, personal_key_absent=True) == {"ok": True}
    assert registry.seen == [(INSTANCE, "jira", "X-Upstream-Authorization", "Bearer shared-secret")]


@pytest.mark.unit
@pytest.mark.parametrize(
    "target",
    [
        None,
        {"gateway_instance_id": INSTANCE, "server": "jira"},
        {"gateway_instance_id": OTHER_INSTANCE, "server": "github"},
        {"server": "github"},
    ],
)
async def test_a_key_read_for_another_target_is_not_used(monkeypatch, target):
    registry = Registry(monkeypatch, _config())
    response = await registry.call(GITHUB_FN, personal_key=KEY, personal_key_target=target)
    assert response.status_code == 401
    assert json.loads(response.body) == mcp_gateway.personal_key_required_body(INSTANCE, "github")
    registry.reg.call_function.assert_not_awaited()


@pytest.mark.unit
async def test_feature_off_keeps_todays_behavior(monkeypatch):
    import cuga.backend.secrets as secrets

    monkeypatch.setattr(secrets, "resolve_secret", lambda ref, *, agent_id=None: "shared")
    registry = Registry(monkeypatch, _config(), enabled=False)
    assert await registry.call(GITHUB_FN) == {"ok": True}
    assert await registry.call(GITHUB_FN, personal_key_absent=True) == {"ok": True}
    assert await registry.call(JIRA_FN, personal_key_absent=True) == {"ok": True}
    assert await registry.call(GITHUB_FN, personal_key=KEY, personal_key_target=GITHUB_TARGET) == {"ok": True}
    assert registry.seen == [None, None, None, None]


@pytest.mark.unit
def test_valid_header_value():
    assert mcp_gateway.valid_header_value("  abc def\n") == "abc def"
    assert mcp_gateway.valid_header_value("~!@#$%^&*()") == "~!@#$%^&*()"
    for bad in ["", "   ", "a\nb", "a\tb", "a\x7fb", "tök", "a\u2028b", None, 5]:
        assert mcp_gateway.valid_header_value(bad) is None


@pytest.mark.unit
async def test_user_mode_asks_for_the_token_before_the_key(monkeypatch):
    registry = Registry(monkeypatch, _config(run_as="user"))
    response = await registry.call(GITHUB_FN)
    assert response.status_code == 401
    assert json.loads(response.body)["error"] == mcp_gateway.ERROR_USER_TOKEN_REQUIRED
    response = await registry.call(GITHUB_FN, headers={mcp_gateway.USER_TOKEN_HEADER: "tok"})
    assert response.status_code == 401
    assert json.loads(response.body)["error"] == "personal_key_required"


@pytest.mark.unit
def test_request_repr_hides_personal_key():
    from cuga.backend.tools_env.registry.registry.api_registry_server import FunctionCallRequest

    req = FunctionCallRequest(
        app_name="a", function_name="f", args={}, personal_key=KEY, personal_key_target=GITHUB_TARGET
    )
    assert req.personal_key == KEY and req.personal_key_target == GITHUB_TARGET
    assert KEY not in repr(req) and "personal_key_target" not in repr(req)
    assert KEY not in str(req.model_dump())
    assert KEY not in req.model_dump_json()
    assert "personal_key_target" not in req.model_dump()
    assert FunctionCallRequest(app_name="a", function_name="f", args={}).personal_key_absent is False
    assert FunctionCallRequest(app_name="a", function_name="f", args={}).personal_key_sandbox is False
    flagged = FunctionCallRequest(
        app_name="a", function_name="f", args={}, personal_key_absent=True, personal_key_sandbox=True
    )
    assert "personal_key_sandbox" not in flagged.model_dump()


# --- transport ---------------------------------------------------------------------------


def _manager(run_as="service"):
    config = _config(run_as=run_as)
    mgr = MCPManager({"team_tools": config})
    stored = StreamableHttpTransport(url=config.url, auth=mcp_gateway._Bearer("svc"), verify=True)
    mgr.mcp_transports["team_tools"] = stored
    return mgr, stored


def _with(var, value, fn):
    reset = var.set(value)
    try:
        return fn()
    finally:
        var.reset(reset)


@pytest.mark.unit
def test_header_only_for_bound_server():
    mgr, stored = _manager()
    bound = (INSTANCE, "github", "X-Upstream-Authorization", "Bearer k")
    jira = _with(
        mcp_gateway.CALL_UPSTREAM_AUTH, bound, lambda: mgr._call_transport("team_tools", "jira-search")
    )
    assert jira is stored
    assert "X-Upstream-Authorization" not in jira.headers
    github = _with(
        mcp_gateway.CALL_UPSTREAM_AUTH,
        bound,
        lambda: mgr._call_transport("team_tools", "github-create_issue"),
    )
    assert github is not stored
    assert github.headers["X-Upstream-Authorization"] == "Bearer k"
    assert github.auth is stored.auth  # the service ID's token, as for every call
    assert github.url == stored.url
    assert "X-Upstream-Authorization" not in stored.headers


@pytest.mark.unit
def test_user_mode_header_only_for_bound_server():
    mgr, _stored = _manager(run_as="user")
    bound = (INSTANCE, "github", "X-Upstream-Authorization", "Bearer k")

    def call(tool):
        return _with(mcp_gateway.CALL_UPSTREAM_AUTH, bound, lambda: mgr._call_transport("team_tools", tool))

    github = _with(mcp_gateway.CALL_USER_TOKEN, (INSTANCE, "tok"), lambda: call("github-create_issue"))
    assert github.headers == {"Authorization": "Bearer tok", "X-Upstream-Authorization": "Bearer k"}
    jira = _with(mcp_gateway.CALL_USER_TOKEN, (INSTANCE, "tok"), lambda: call("jira-search"))
    assert jira.headers == {"Authorization": "Bearer tok"}


@pytest.mark.unit
@pytest.mark.parametrize("run_as", ["service", "user"])
def test_custom_header_only_for_bound_server(run_as):
    mgr, stored = _manager(run_as=run_as)
    bound = (INSTANCE, "github", "X-API-Key", "k")

    def call(tool):
        def run():
            return _with(
                mcp_gateway.CALL_UPSTREAM_AUTH, bound, lambda: mgr._call_transport("team_tools", tool)
            )

        return _with(mcp_gateway.CALL_USER_TOKEN, (INSTANCE, "tok"), run)

    jira = call("jira-search")
    assert "X-API-Key" not in jira.headers
    github = call("github-create_issue")
    assert github.headers["X-API-Key"] == "k"
    assert "X-Upstream-Authorization" not in github.headers
    if run_as == "service":
        assert jira is stored
        assert "X-API-Key" not in stored.headers
        assert github.auth is stored.auth
    else:
        assert github.headers == {"Authorization": "Bearer tok", "X-API-Key": "k"}


ENTERPRISE_FN = "team_tools_github_enterprise_create_issue"


def _github_and_enterprise_config(tools):
    """Forge slugs ``github`` (personal) and ``github-enterprise`` (gateway, not in ``servers``)."""
    config = _create_service_config(
        "team_tools",
        {
            "url": URL,
            "gateway": {
                "run_as": "service",
                "tools": tools,
                "servers": [{"name": "github", "credential": "personal"}],
            },
            "auth": {"type": "account_iam_apikey", "value": "db://k"},
        },
        is_mcp_server=True,
    )
    config.gateway["secret_agent_id"] = "agent-1"
    return config


@pytest.mark.unit
@pytest.mark.parametrize(
    "tools",
    [
        # Saved tool -> server map (service mode saves it from discovery).
        [
            {"name": "github-create_issue", "server": "github"},
            {"name": "github-enterprise-create-issue", "server": "github-enterprise"},
        ],
        # No saved server for the enterprise tool: never guessed from the "github-" prefix.
        [{"name": "github-create_issue", "server": "github"}],
        [],
    ],
)
async def test_key_is_not_sent_to_another_server_with_the_same_name_prefix(monkeypatch, tools):
    config = _github_and_enterprise_config(tools)
    registry = Registry(monkeypatch, config)
    registry.server.mcp_manager.server_by_tool[ENTERPRISE_FN] = "team_tools"
    registry.server.mcp_manager.original_tool_name_by_sanitized[ENTERPRISE_FN] = (
        "github-enterprise-create-issue"
    )
    # The registry neither asks for the key nor uses one sent for github.
    assert await registry.call(ENTERPRISE_FN) == {"ok": True}
    response = await registry.call(ENTERPRISE_FN, personal_key=KEY, personal_key_target=GITHUB_TARGET)
    assert response == {"ok": True}
    assert registry.seen == [None, None]
    # The transport adds no header for the enterprise tool, even with the github key bound.
    mgr = MCPManager({"team_tools": config})
    stored = StreamableHttpTransport(url=config.url, auth=mcp_gateway._Bearer("svc"), verify=True)
    mgr.mcp_transports["team_tools"] = stored
    bound = (INSTANCE, "github", "X-Upstream-Authorization", "Bearer k")
    transport = _with(
        mcp_gateway.CALL_UPSTREAM_AUTH,
        bound,
        lambda: mgr._call_transport("team_tools", "github-enterprise-create-issue"),
    )
    assert transport is stored
    assert "X-Upstream-Authorization" not in transport.headers


@pytest.mark.unit
def test_transport_unchanged_without_binding():
    mgr, stored = _manager()
    assert mgr._call_transport("team_tools", "github-create_issue") is stored
    other = (OTHER_INSTANCE, "github", "X-Upstream-Authorization", "Bearer k")
    assert (
        _with(
            mcp_gateway.CALL_UPSTREAM_AUTH,
            other,
            lambda: mgr._call_transport("team_tools", "github-create_issue"),
        )
        is stored
    )
    user_mgr, _ = _manager(run_as="user")
    transport = _with(
        mcp_gateway.CALL_USER_TOKEN,
        (INSTANCE, "tok"),
        lambda: user_mgr._call_transport("team_tools", "github-create_issue"),
    )
    assert transport.headers == {"Authorization": "Bearer tok"}


# --- agent -> registry -------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def text(self):
        return json.dumps(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.posts: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append({"json": copy.deepcopy(json), "headers": dict(headers or {})})
        return FakeResponse(*self.responses.pop(0))


KEY_ASK = (401, mcp_gateway.personal_key_required_body(INSTANCE, "github"))
TOKEN_ASK = (401, mcp_gateway.user_token_required_body(INSTANCE))
OK = (200, {"ok": True})


@pytest.fixture
def resolver(monkeypatch):
    calls: list[tuple[str, str]] = []
    state = {"value": KEY}

    async def resolve_for_call(gateway_instance_id, server):
        calls.append((gateway_instance_id, server))
        return state["value"]

    monkeypatch.setattr(personal_keys, "resolve_for_call", resolve_for_call)
    return SimpleNamespace(calls=calls, state=state)


@pytest.mark.unit
async def test_post_registry_call_retries_with_key(resolver):
    session = FakeSession(KEY_ASK, OK)
    payload = {"app_name": "team_tools", "function_name": GITHUB_FN, "args": {}}
    status, text = await post_registry_call(session, "http://registry/functions/call", payload, 10)
    assert (status, json.loads(text)) == (200, {"ok": True})
    assert len(session.posts) == 2
    assert "personal_key" not in session.posts[0]["json"]
    assert session.posts[1]["json"]["personal_key"] == KEY
    assert session.posts[1]["json"]["personal_key_target"] == GITHUB_TARGET
    assert "personal_key_absent" not in session.posts[1]["json"]
    assert resolver.calls == [(INSTANCE, "github")]
    assert "personal_key" not in payload  # the caller's payload is not changed


@pytest.mark.unit
async def test_post_registry_call_handles_token_then_key(resolver):
    class Provider:
        async def token(self, instance_id):
            assert instance_id == INSTANCE
            return "instance-token"

    reset = gateway_tokens._provider.set(Provider())
    try:
        session = FakeSession(TOKEN_ASK, KEY_ASK, OK)
        status, _text = await post_registry_call(session, "http://registry/functions/call", {"args": {}}, 10)
    finally:
        gateway_tokens._provider.reset(reset)
    assert status == 200
    assert len(session.posts) == 3
    assert mcp_gateway.USER_TOKEN_HEADER not in session.posts[0]["headers"]
    assert session.posts[1]["headers"][mcp_gateway.USER_TOKEN_HEADER] == "instance-token"
    assert "personal_key" not in session.posts[1]["json"]
    assert session.posts[2]["headers"][mcp_gateway.USER_TOKEN_HEADER] == "instance-token"
    assert session.posts[2]["json"]["personal_key"] == KEY
    assert session.posts[2]["json"]["personal_key_target"] == GITHUB_TARGET


@pytest.mark.unit
async def test_post_registry_call_sends_absent_when_no_binding(resolver):
    resolver.state["value"] = None
    session = FakeSession(KEY_ASK, OK)
    status, _text = await post_registry_call(session, "http://registry/functions/call", {"args": {}}, 10)
    assert status == 200
    assert session.posts[1]["json"]["personal_key_absent"] is True
    assert "personal_key" not in session.posts[1]["json"]
    # The "no key" answer names the target it was looked up for.
    assert session.posts[1]["json"]["personal_key_target"] == GITHUB_TARGET
    # The agent path keeps the spec text: it never marks the call as a sandbox call.
    assert "personal_key_sandbox" not in session.posts[1]["json"]


@pytest.mark.unit
async def test_post_registry_call_stops_when_asked_the_same_again(resolver):
    session = FakeSession(KEY_ASK, KEY_ASK, OK)
    status, text = await post_registry_call(session, "http://registry/functions/call", {"args": {}}, 10)
    assert status == 401 and json.loads(text)["error"] == "personal_key_required"
    assert len(session.posts) == 2


@pytest.mark.unit
async def test_post_registry_call_does_not_retry_an_invalid_instance(resolver):
    body = {"error": "personal_key_required", "gateway_instance_id": "../x", "server": "github"}
    session = FakeSession((401, body), OK)
    status, _text = await post_registry_call(session, "http://registry/functions/call", {"args": {}}, 10)
    assert status == 401
    assert len(session.posts) == 1
    assert resolver.calls == []


@pytest.mark.unit
async def test_post_registry_call_reports_a_failed_key_read(monkeypatch):
    async def broken(gateway_instance_id, server):
        raise RuntimeError("vault is down")

    monkeypatch.setattr(personal_keys, "resolve_for_call", broken)
    session = FakeSession(KEY_ASK, OK)
    status, text = await post_registry_call(session, "http://registry/functions/call", {"args": {}}, 10)
    assert status == 502
    assert "github" in text
    assert len(session.posts) == 1


# --- agent: resolve_for_call -------------------------------------------------------------


class FakeVault:
    reads: list[tuple[str, str]] = []

    def read(self, owner_id, key_id):
        FakeVault.reads.append((owner_id, key_id))
        return {"alice": KEY}.get(owner_id)


@pytest.fixture
def key_lookup(monkeypatch):
    from cuga.backend.storage import personal_keys_store as store

    bound: dict[tuple[str, str, str, str], str] = {("t1", "alice", INSTANCE, "github"): "key-1"}

    async def get_bound_key_id(tenant_id, owner, gateway_instance_id, server):
        return bound.get((tenant_id, owner, gateway_instance_id, server))

    monkeypatch.setenv("DYNACONF_SERVICE__TENANT_ID", "t1")
    monkeypatch.setattr(store, "get_bound_key_id", get_bound_key_id)
    monkeypatch.setattr(personal_keys, "PersonalKeyVault", FakeVault)
    monkeypatch.setattr(personal_keys, "enabled", lambda: True)
    FakeVault.reads = []
    return bound


def _as_owner(owner, coro_fn):
    async def run():
        reset = personal_keys.set_current_owner(owner)
        try:
            return await coro_fn()
        finally:
            personal_keys.CURRENT_OWNER.reset(reset)

    return run()


@pytest.mark.unit
async def test_resolve_for_call_reads_the_bound_key_and_logs_no_value(key_lookup):
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="INFO")
    try:
        value = await _as_owner("alice", lambda: personal_keys.resolve_for_call(INSTANCE, "github"))
    finally:
        logger.remove(sink)
    assert value == KEY
    assert FakeVault.reads == [("alice", "key-1")]
    text = "\n".join(logged)
    assert "key-1" in text and INSTANCE in text and "github" in text
    assert KEY not in text


@pytest.mark.unit
async def test_resolve_for_call_returns_none_without_owner_binding_or_feature(key_lookup, monkeypatch):
    assert await personal_keys.resolve_for_call(INSTANCE, "github") is None  # no owner
    assert await _as_owner("alice", lambda: personal_keys.resolve_for_call(INSTANCE, "jira")) is None
    key_lookup[("t1", "bob", INSTANCE, "github")] = "key-2"
    assert (
        await _as_owner("bob", lambda: personal_keys.resolve_for_call(INSTANCE, "github")) is None
    )  # no value
    monkeypatch.setattr(personal_keys, "enabled", lambda: False)
    assert await _as_owner("alice", lambda: personal_keys.resolve_for_call(INSTANCE, "github")) is None
    assert FakeVault.reads == [("bob", "key-2")]


# --- agent: the run's key owner ----------------------------------------------------------


@pytest.mark.unit
async def test_the_extension_endpoint_passes_the_key_owner(monkeypatch):
    from cuga.backend.server import main

    seen = {}

    async def fake_event_stream(*args, **kwargs):
        seen.update(kwargs)
        yield 'data: {"data": "done"}'

    monkeypatch.setattr(main, "event_stream", fake_event_stream)
    monkeypatch.setattr(main, "_assert_thread_access", AsyncMock())
    monkeypatch.setattr(gateway_tokens, "provider_from_request", lambda request, user: None)
    request = SimpleNamespace(json=AsyncMock(return_value={"query": "what time is it?"}))
    response = await main.extension_agent_query(request, current_user=SimpleNamespace(sub="alice"))
    async for _ in response.body_iterator:
        pass
    assert seen["personal_key_owner"] == "alice"


@pytest.mark.unit
@pytest.mark.parametrize("user,owner", [(SimpleNamespace(sub="alice"), "alice"), (None, None)])
async def test_the_stream_endpoint_passes_the_key_owner(monkeypatch, user, owner):
    from cuga.backend.server import main

    seen = {}

    async def fake_event_stream(*args, **kwargs):
        seen.update(kwargs)
        yield 'data: {"data": "done"}'

    db = SimpleNamespace(create_conversation=AsyncMock())
    monkeypatch.setattr(main, "event_stream", fake_event_stream)
    monkeypatch.setattr(main, "get_query", AsyncMock(return_value="what time is it?"))
    monkeypatch.setattr(main, "get_attachment_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_assert_run_thread_access", AsyncMock())
    monkeypatch.setattr(main, "get_conversation_db", lambda: db)
    monkeypatch.setattr(main.events_bridge, "forwards_to_events", lambda *args: False)
    monkeypatch.setattr(main.agent_registry, "is_agent_registry_enabled", lambda: True)
    # An agent without a graph: /stream streams event_stream directly, without the thread lease.
    monkeypatch.setattr(main, "_resolve_stream_agent", AsyncMock(return_value=SimpleNamespace(graph=None)))
    monkeypatch.setattr(gateway_tokens, "provider_from_request", lambda request, user: None)
    request = SimpleNamespace(headers={"X-Agent-ID": "agent-1"})
    response = await main.stream(request, current_user=user)
    async for _ in response.body_iterator:
        pass
    assert "personal_key_owner" in seen
    assert seen["personal_key_owner"] == owner


@pytest.mark.unit
async def test_event_stream_sets_the_key_owner_for_the_run(monkeypatch):
    from cuga.backend.server import main

    class StopRun(Exception):
        """Ends the run right after the owner is set; the rest of event_stream is not needed."""

    owners = []
    real = personal_keys.set_current_owner

    def spy(owner):
        reset = real(owner)
        owners.append(personal_keys.CURRENT_OWNER.get())
        personal_keys.CURRENT_OWNER.reset(reset)
        raise StopRun

    monkeypatch.setattr(personal_keys, "set_current_owner", spy)
    with pytest.raises(StopRun):
        async for _ in main.event_stream("hi", personal_key_owner="alice"):
            pass
    assert owners == ["alice"]


@pytest.mark.unit
def test_set_current_owner_is_task_local_and_resettable():
    assert personal_keys.CURRENT_OWNER.get() is None
    reset = personal_keys.set_current_owner("alice")
    assert personal_keys.CURRENT_OWNER.get() == "alice"
    personal_keys.CURRENT_OWNER.reset(reset)
    assert personal_keys.CURRENT_OWNER.get() is None


# --- Docker / E2B sandboxes: generated call_api ------------------------------------------


@pytest.fixture
def sandbox_call_api(monkeypatch):
    """The generated sandbox call_api, with urlopen answering from a list of (status, body)."""
    import io
    import urllib.error
    import urllib.request

    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common import CallApiHelper

    sent: list[dict] = []
    answers: list[tuple[int, dict]] = []

    def urlopen(req, **kwargs):
        sent.append(json.loads(req.data))
        status, body = answers.pop(0)
        data = json.dumps(body).encode()
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "error", {}, io.BytesIO(data))
        return io.BytesIO(data)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    source = CallApiHelper.create_remote_call_api_code("http://registry")
    namespace: dict = {}
    exec(compile(source, "<sandbox>", "exec"), namespace)
    return SimpleNamespace(call_api=namespace["call_api"], sent=sent, answers=answers)


KEY_REQUIRED_RESULT = {
    "status": "exception",
    "message": "This tool needs your personal key for github, but personal keys are not available in "
    "sandboxed code runs, so this tool cannot be used here.",
}


@pytest.mark.unit
async def test_sandbox_call_api_retries_once_with_personal_key_absent(sandbox_call_api):
    sandbox_call_api.answers.extend([KEY_ASK, (200, KEY_REQUIRED_RESULT)])
    result = await sandbox_call_api.call_api("team_tools", GITHUB_FN, {"q": 1})
    assert result == KEY_REQUIRED_RESULT
    first, second = sandbox_call_api.sent
    assert "personal_key_absent" not in first and "personal_key" not in first
    assert "personal_key_sandbox" not in first
    assert second == {**first, "personal_key_absent": True, "personal_key_sandbox": True}


@pytest.mark.unit
async def test_sandbox_call_api_does_not_retry_twice(sandbox_call_api):
    sandbox_call_api.answers.extend([KEY_ASK, KEY_ASK, OK])
    with pytest.raises(Exception, match="HTTP 401"):
        await sandbox_call_api.call_api("team_tools", GITHUB_FN, {})
    assert len(sandbox_call_api.sent) == 2


@pytest.mark.unit
async def test_sandbox_call_api_other_401_is_not_retried(sandbox_call_api):
    sandbox_call_api.answers.extend([TOKEN_ASK, OK])
    with pytest.raises(Exception, match="HTTP 401"):
        await sandbox_call_api.call_api("team_tools", GITHUB_FN, {})
    assert len(sandbox_call_api.sent) == 1
    assert "personal_key_absent" not in sandbox_call_api.sent[0]
    assert "personal_key_sandbox" not in sandbox_call_api.sent[0]


@pytest.mark.unit
async def test_sandbox_call_api_success_is_one_post(sandbox_call_api):
    sandbox_call_api.answers.append(OK)
    assert await sandbox_call_api.call_api("team_tools", PLAIN_FN, {}) == {"ok": True}
    assert len(sandbox_call_api.sent) == 1


@pytest.mark.unit
async def test_absent_for_another_target_asks_again(monkeypatch):
    registry = Registry(monkeypatch, _config())
    other = {"gateway_instance_id": INSTANCE, "server": "jira"}
    response = await registry.call(GITHUB_FN, personal_key_absent=True, personal_key_target=other)
    assert response.status_code == 401
    assert json.loads(response.body) == mcp_gateway.personal_key_required_body(INSTANCE, "github")
    registry.reg.call_function.assert_not_awaited()
    # The same target: the user has no key for it, so the tool reports that.
    response = await registry.call(GITHUB_FN, personal_key_absent=True, personal_key_target=GITHUB_TARGET)
    assert json.loads(response.body)["error_type"] == "PersonalKeyRequired"


@pytest.mark.unit
async def test_post_registry_call_uses_one_timeout_for_the_whole_exchange(resolver, monkeypatch):
    import asyncio as _asyncio

    from cuga.backend.tools_env.registry.utils import api_utils

    now = {"t": 100.0}
    monkeypatch.setattr(api_utils.time, "monotonic", lambda: now["t"])

    async def slow_lookup(gateway_instance_id, server):
        now["t"] += 11  # the key lookup uses up the 10-second budget
        return KEY

    monkeypatch.setattr(personal_keys, "resolve_for_call", slow_lookup)
    session = FakeSession(KEY_ASK, OK)
    with pytest.raises(_asyncio.TimeoutError):
        await post_registry_call(session, "http://registry/functions/call", {"args": {}}, 10)
    assert len(session.posts) == 1
