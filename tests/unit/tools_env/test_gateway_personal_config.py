"""Gateway config fields for personal API keys: per-server credential mode and tool server."""

import pytest
from loguru import logger

from cuga.backend.tools_env.registry import mcp_gateway
from cuga.backend.tools_env.registry.config.config_loader import ServiceConfig, _gateway_block

INSTANCE = "7f3c9a10-5d2e-4b8a-9c61-0e4f2a7b8d93"
URL = f"https://gw.example.com/?instance={INSTANCE}"


@pytest.fixture(autouse=True)
def allowed_gateway_hosts(monkeypatch):
    monkeypatch.setattr(mcp_gateway, "allowed_hosts", lambda: ["gw.example.com"])


def _entry(**gateway):
    return {"url": URL, "gateway": {"instance_url": URL, "run_as": "user", **gateway}}


@pytest.mark.unit
def test_gateway_block_keeps_server_fields():
    block = _gateway_block(
        "gw",
        _entry(
            tools=[{"name": "github-create_issue", "server": "github"}],
            servers=[
                {"name": "github", "credential": "personal", "header_format": "raw"},
                {"name": "jira", "credential": "personal_or_shared", "shared_ref": "jira-shared"},
                {"name": "plain", "credential": "gateway", "shared_ref": "ignored"},
            ],
        ),
    )
    assert block["tools"][0]["server"] == "github"
    assert block["servers"] == [
        {"name": "github", "credential": "personal", "shared_ref": None, "header_format": "raw"},
        {
            "name": "jira",
            "credential": "personal_or_shared",
            "shared_ref": "jira-shared",
            "header_format": "bearer",
        },
        {"name": "plain", "credential": "gateway", "shared_ref": None, "header_format": "bearer"},
    ]


@pytest.mark.unit
def test_gateway_block_defaults_unknown_values():
    block = _gateway_block(
        "gw",
        _entry(servers=[{"name": "a", "credential": "weird", "header_format": "odd", "shared_ref": "x"}]),
    )
    assert block["servers"] == [
        {"name": "a", "credential": "gateway", "shared_ref": None, "header_format": "bearer"}
    ]


@pytest.mark.unit
def test_unknown_credential_and_header_format_log_a_warning():
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="WARNING")
    try:
        servers = mcp_gateway.normalize_servers(
            [
                {"name": "github", "credential": "personl", "header_format": "Raw"},
                {"name": "ok", "credential": "personal", "header_format": "raw"},
                {"name": "unset"},
            ]
        )
    finally:
        logger.remove(sink)
    assert [s["credential"] for s in servers] == ["gateway", "personal", "gateway"]
    text = "\n".join(logged)
    assert "'github'" in text and "'personl'" in text and "'Raw'" in text
    assert "'ok'" not in text and "'unset'" not in text


@pytest.mark.unit
def test_gateway_block_without_servers_is_unchanged():
    block = _gateway_block("gw", _entry())
    assert "servers" not in block


@pytest.mark.unit
def test_stored_tools_keep_server():
    config = ServiceConfig(
        gateway={"run_as": "user", "tools": [{"name": "github-x", "server": "github"}, {"name": "other"}]}
    )
    tools = mcp_gateway.stored_tools(config)
    assert tools[0]["server"] == "github"
    assert "server" not in tools[1]
    assert tools[0]["name"] == "github-x"


@pytest.mark.unit
def test_forge_server_longest_prefix():
    gateway = {"servers": [{"name": "git"}, {"name": "github"}]}
    assert mcp_gateway.forge_server_for_tool(gateway, "github-create_issue") == "github"
    assert mcp_gateway.forge_server_for_tool(gateway, "git_status") == "git"
    assert mcp_gateway.forge_server_for_tool(gateway, "gitlab-x") is None
    assert mcp_gateway.forge_server_for_tool(None, "github-x") is None


@pytest.mark.unit
def test_forge_server_prefers_stored_field():
    gateway = {
        "servers": [{"name": "git"}],
        "tools": [{"name": "git-status", "server": "scm"}],
    }
    assert mcp_gateway.forge_server_for_tool(gateway, "git-status") == "scm"


@pytest.mark.unit
def test_personal_key_need_none_for_gateway_credential():
    gateway = {
        "instance_id": INSTANCE,
        "servers": [{"name": "github", "credential": "gateway", "header_format": "bearer"}],
    }
    assert mcp_gateway.personal_key_need(ServiceConfig(gateway=gateway), "github-x") is None
    assert mcp_gateway.personal_key_need(None, "github-x") is None
    assert mcp_gateway.personal_key_need(ServiceConfig(), "github-x") is None


@pytest.mark.unit
def test_personal_key_need_for_personal_server():
    gateway = {
        "instance_id": INSTANCE,
        "servers": [
            {
                "name": "github",
                "credential": "personal_or_shared",
                "shared_ref": "gh-shared",
                "header_format": "raw",
            }
        ],
    }
    assert mcp_gateway.personal_key_need(ServiceConfig(gateway=gateway), "github-create_issue") == {
        "gateway_instance_id": INSTANCE,
        "server": "github",
        "credential": "personal_or_shared",
        "shared_ref": "gh-shared",
        "header_format": "raw",
    }


@pytest.mark.unit
def test_upstream_auth_value_formats():
    assert mcp_gateway.upstream_auth_value("bearer", "abc") == "Bearer abc"
    assert mcp_gateway.upstream_auth_value("raw", "abc") == "abc"


@pytest.mark.unit
def test_call_upstream_auth_default_is_none():
    assert mcp_gateway.CALL_UPSTREAM_AUTH.get() is None
