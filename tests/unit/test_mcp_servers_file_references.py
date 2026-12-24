"""MCP servers files: parsed first, then references resolved value by value."""

import asyncio
import copy
import os

import pytest
import yaml
from loguru import logger

from cuga.backend.tools_env.registry.config import references
from cuga.backend.tools_env.registry.config.config_loader import load_service_configs

pytestmark = pytest.mark.unit


@pytest.fixture
def logged(monkeypatch):
    monkeypatch.setenv("MCP_T_VAL", V)
    monkeypatch.delenv("MCP_T_UNSET", raising=False)
    monkeypatch.setattr("cuga.backend.secrets.resolve_secret", lambda ref: pytest.fail("resolved a secret"))
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    yield messages
    logger.remove(sink)


V = "https://resolved.example"


SKIP = object()  # the entry is removed with an error


def _all_allowed_fields(ref, resolved=None):
    """Every field that reads a reference: addresses resolve at load (to ``resolved``), credentials never."""
    address = ref if resolved is None else resolved
    fields = {"url": address, "readiness_url": address, "auth": {"type": "bearer", "value": ref}}
    fields |= {"env": {"A": ref}, "environment": {"B": ref}, "gateway": {"instance_url": address}}
    return fields | {"cwd": address, "args": ["--dir", address]}


@pytest.mark.parametrize(
    ("server", "expected", "warned_fields"),
    [
        (_all_allowed_fields("env://MCP_T_VAL"), _all_allowed_fields("env://MCP_T_VAL", V), []),
        ({"url": "$MCP_T_VAL", "env": {"A": "${MCP_T_VAL}"}}, SKIP, ["'url'", "'env.A'"]),
        ({"url": "http://localhost:${MCP_T_VAL}/sse"}, None, ["'url'"]),
        ({"url": "u", "description": "$MCP_T_VAL"}, None, ["'description'"]),
        ({"url": "http://h/env://MCP_T_VAL", "description": "env://MCP_T_VAL"}, None, ["'url'", "'descr"]),
        ({"auth": {"value": "db://k"}, "env": {"A": "vault://c/a#k", "B": "aws://c/b"}}, None, []),
        ({"url": "u", "description": "db://k"}, None, ["'description'"]),
        ({"env": {"K": "env://MCP_T_UNSET"}}, SKIP, ["'env.K'"]),
        ({"auth": {"type": "bearer", "value": "env://MCP_T_UNSET"}}, SKIP, ["'auth.value'"]),
        ({"url": "env://MCP_T_UNSET"}, SKIP, ["'url'"]),
        ({"command": "run", "cwd": "env://MCP_T_UNSET"}, None, ["'cwd'"]),  # warns, not skipped
        ({"command": "run", "args": ["$HOME_DIR/x"]}, None, ["'args[0]'"]),
        (
            {"url": "u", "auth": {"type": "basic", "value": "pa$$word"}},
            None,
            ["'auth.value'"],
        ),  # $ inside text
        ({"url": "http://x/a%2Fb%2F", "description": "costs $5"}, None, []),
    ],
)
def test_field_references(logged, server, expected, warned_fields):
    before = copy.deepcopy(server)
    resolved, _ = references.resolve_references({"mcpServers": {"tool": server}})
    assert server == before  # the parsed input is not changed
    if expected is SKIP:
        assert "tool" not in resolved["mcpServers"]
        assert len(logged) == 1 and "Skipping MCP server 'tool'" in logged[0]
        assert all(field in logged[0] for field in warned_fields)
    else:
        assert resolved["mcpServers"]["tool"] == (before if expected is None else expected)
        assert len(logged) == len(warned_fields)
        assert all(field in message for field, message in zip(warned_fields, logged))
    assert all("env://" in m for m in logged if "$" in m and "pa$$word" not in m)


@pytest.mark.parametrize("os_name", ["nt", "posix"])
def test_percent_refs_are_not_expanded_and_warn_only_on_windows(monkeypatch, logged, os_name):
    monkeypatch.setattr(os, "name", os_name)
    data = {"mcpServers": {"s": {"url": "https://h/%MCP_T_VAL%/x"}}}
    _data, refs = references.resolve_references(data)
    assert data["mcpServers"]["s"]["url"] == "https://h/%MCP_T_VAL%/x" and refs == []
    assert any("%MCP_T_VAL% is not expanded" in m and "env://MCP_T_VAL" in m for m in logged) is (
        os_name == "nt"
    )


def test_file_is_parsed_before_values_resolve(tmp_path, logged, monkeypatch):
    hostile = "a: b\n  extra:\n    - c"
    monkeypatch.setenv("MCP_T_HOSTILE", hostile)
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(
        "mcpServers:\n  stdio_tool:\n    command: run\n    env:\n      WHOLE: env://MCP_T_HOSTILE\n      OTHER: kept\n"
        "    description: prefix $MCP_T_HOSTILE suffix\n"
    )
    debug: list[str] = []
    sink = logger.add(lambda m: debug.append(str(m)), level="DEBUG")
    tool = load_service_configs(str(path))["stdio_tool"]
    logger.remove(sink)
    assert (
        tool.env == {"WHOLE": "env://MCP_T_HOSTILE", "OTHER": "kept"}  # resolved when the server starts
        and tool.description == "prefix $MCP_T_HOSTILE suffix"
    )
    assert any("references: env://MCP_T_HOSTILE" in m for m in debug)
    for text in ("services:\n  - crm:\n      url: env://MCP_T_VAL\n", "- crm:\n    url: env://MCP_T_VAL\n"):
        path.write_text(text)
        assert load_service_configs(str(path))["crm"].url == V


def test_yaml_aliases_resolve_from_the_original_value_and_self_references_load(tmp_path, logged, monkeypatch):
    monkeypatch.setenv("MCP_T_OUTER", "env://MCP_T_INNER")
    monkeypatch.setenv("MCP_T_INNER", "actual")
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(  # the anchor is first met outside an address field, then shared by two entries
        "mcpServers:\n  a: {command: run, x-args: &args [env://MCP_T_OUTER]}\n"
        "  b: {command: run, args: *args}\n  c: {command: run, args: *args}\n"
        "  d:\n    command: run\n    x-meta: &meta\n      self: *meta\n"
    )
    tools = load_service_configs(str(path))
    assert tools["b"].args == tools["c"].args == ["env://MCP_T_INNER"]  # resolved once, from the file value
    assert tools["d"].command == "run"
    assert references.referenced_names(yaml.safe_load(path.read_text())) == ["env://MCP_T_OUTER"]


def test_nested_aliases_are_walked_once(logged, monkeypatch):
    # Each level lists the previous one twice: walking every alias visits 2**40 leaves.
    level: list = ["leaf"]
    for _ in range(40):
        level = [level, level]
    calls = []
    real_walk = references._Walker.walk
    monkeypatch.setattr(references._Walker, "walk", lambda self, *a: calls.append(1) or real_walk(self, *a))
    data = {"mcpServers": {"tool": {"url": "env://MCP_T_VAL", "x-meta": level, "args": [level]}}}
    assert references.referenced_names(data) == ["env://MCP_T_VAL"]
    resolved, _ = references.resolve_references(data)
    assert resolved["mcpServers"]["tool"]["url"] == V
    assert len(calls) < 1000


def test_an_aliased_legacy_slot_is_handled_once(tmp_path, logged):
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(
        "services:\n  - &slot {crm: {url: env://MCP_T_UNSET}}\n  - *slot\n  - {ok: {url: env://MCP_T_VAL}}\n"
    )
    tools = load_service_configs(str(path))
    assert "crm" not in tools and tools["ok"].url == V
    assert sum("Skipping MCP server 'crm'" in m for m in logged) == 1


def test_referenced_names_lists_references_without_resolving(logged):
    data = yaml.safe_load(
        "mcpServers:\n  a:\n    url: http://localhost:${PORT_A}/sse\n    auth: {type: bearer, value: db://a-key}\n"
        "  b:\n    command: run\n    env: {X: $X_VAR, Y: env://Y_VAR, Z: '${Z_VAR}', P: plain}\n"
        "    args: ['--home', '$HOME_DIR/x']\nservices:\n  - c:\n      url: vault://c/url#u\n"
    )
    before = yaml.safe_dump(data)
    assert references.referenced_names(data) == ["db://a-key", "env://Y_VAR", "vault://c/url#u"]
    assert yaml.safe_dump(data) == before and logged == []


def test_managed_mcp_file_is_never_expanded(tmp_path, monkeypatch):
    from cuga.backend.server.managed_mcp import read_managed_mcp_servers, write_managed_mcp_yaml

    monkeypatch.setenv("HOME", "/should/not/appear")
    path = str(tmp_path / "managed_mcp_servers.yaml")
    tool = {"name": "typed", "type": "mcp", "url": "http://h/$HOME", "description": "$HOME and ${HOME}"}
    write_managed_mcp_yaml({"tools": [{**tool, "transport": "sse"}]}, path)
    server = read_managed_mcp_servers(path)["typed"]
    assert server["url"] == tool["url"] and server["description"] == tool["description"]


def test_credentials_keep_their_reference_until_used(tmp_path, monkeypatch, logged):
    from cuga.backend.server.demo_setup_utils.registry_tools import custom_registry_tools
    from cuga.backend.tools_env.registry.mcp_manager.adapter import apply_authentication
    from cuga.backend.tools_env.registry.mcp_manager.mcp_manager import MCPManager

    monkeypatch.undo()  # the fixture's resolve_secret guard; this test resolves on purpose
    # The token looks like an env var name once resolved.
    monkeypatch.setenv("T_TOKEN", "ABC123DEF456")  # pragma: allowlist secret
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(
        "mcpServers:\n  crm:\n    url: http://h/sse\n    auth: {type: bearer, value: env://T_TOKEN}\n"
    )
    monkeypatch.setenv("MCP_SERVERS_FILE", str(path))
    saved = custom_registry_tools()
    assert saved[0]["auth"]["value"] == "env://T_TOKEN"  # the demo agent config never holds the token
    auth = load_service_configs(str(path))["crm"].auth
    headers: dict = {}
    apply_authentication(auth, headers, {})
    assert headers == {"Authorization": "Bearer ABC123DEF456"}  # pragma: allowlist secret
    expected = {"bearer": "ABC123DEF456"}  # pragma: allowlist secret
    assert asyncio.run(MCPManager._trm_headers(auth)) == expected


def test_trm_sends_a_literal_credential_as_written(monkeypatch):
    from cuga.backend.tools_env.registry.config.config_loader import Auth
    from cuga.backend.tools_env.registry.mcp_manager.mcp_manager import MCPManager

    monkeypatch.delenv("LITERALKEY123", raising=False)
    monkeypatch.setattr("cuga.backend.secrets.resolve_secret", lambda ref: pytest.fail("resolved a literal"))
    auth = Auth(type="X-API-Key", value="LITERALKEY123")
    expected = {"X-API-Key": "LITERALKEY123"}  # pragma: allowlist secret
    assert asyncio.run(MCPManager._trm_headers(auth)) == expected
    assert asyncio.run(MCPManager._trm_headers(Auth(type="X-API-Key", value=""))) == {}
