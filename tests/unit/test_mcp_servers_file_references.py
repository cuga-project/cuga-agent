"""MCP servers files: parsed first, then references resolved value by value."""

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


def _all_allowed_fields(ref):
    fields = {"url": ref, "readiness_url": ref, "auth": {"type": "bearer", "value": ref}, "env": {"A": ref}}
    return fields | {"environment": {"B": ref}, "gateway": {"instance_url": ref}}


@pytest.mark.parametrize(
    ("server", "expected", "warned_fields"),
    [
        (_all_allowed_fields("env://MCP_T_VAL"), _all_allowed_fields(V), []),
        ({"url": "$MCP_T_VAL", "env": {"A": "${MCP_T_VAL}"}}, None, ["'url'", "'env.A'"]),
        ({"url": "http://localhost:${MCP_T_VAL}/sse"}, None, ["'url'"]),
        ({"url": "u", "description": "$MCP_T_VAL"}, None, ["'description'"]),
        ({"url": "http://h/env://MCP_T_VAL", "description": "env://MCP_T_VAL"}, None, ["'url'", "'descr"]),
        ({"auth": {"value": "db://k"}, "env": {"A": "vault://c/a#k", "B": "aws://c/b"}}, None, []),
        ({"url": "u", "description": "db://k"}, None, ["'description'"]),
        ({"env": {"K": "env://MCP_T_UNSET"}}, None, ["'env.K'"]),
        ({"url": "http://x/a%2Fb%2F", "description": "costs $5"}, None, []),
    ],
)
def test_field_references(logged, server, expected, warned_fields):
    before = copy.deepcopy(server)  # resolution changes the data in place
    resolved, _ = references.resolve_references({"mcpServers": {"tool": server}})
    assert resolved["mcpServers"]["tool"] == (before if expected is None else expected)
    assert len(logged) == len(warned_fields)
    assert all(field in message for field, message in zip(warned_fields, logged))
    assert all("env://" in m for m in logged if "$" in m)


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
        tool.env == {"WHOLE": hostile, "OTHER": "kept"} and tool.description == "prefix $MCP_T_HOSTILE suffix"
    )
    assert any("references: env://MCP_T_HOSTILE" in m for m in debug)
    for text in ("services:\n  - crm:\n      url: env://MCP_T_VAL\n", "- crm:\n    url: env://MCP_T_VAL\n"):
        path.write_text(text)
        assert load_service_configs(str(path))["crm"].url == V


def test_yaml_aliases_resolve_once_and_self_references_load(tmp_path, logged, monkeypatch):
    monkeypatch.setenv("MCP_T_OUTER", "env://MCP_T_INNER")
    monkeypatch.setenv("MCP_T_INNER", "actual")
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(
        "x-env: &env {TOKEN: env://MCP_T_OUTER}\nmcpServers:\n"
        "  a: {command: run, env: *env}\n  b: {command: run, env: *env}\n"
        "  c:\n    command: run\n    x-meta: &meta\n      self: *meta\n"
    )
    tools = load_service_configs(str(path))
    assert tools["a"].env == tools["b"].env == {"TOKEN": "env://MCP_T_INNER"}  # not resolved a second time
    assert tools["c"].command == "run"
    assert references.referenced_names(yaml.safe_load(path.read_text())) == ["env://MCP_T_OUTER"]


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
