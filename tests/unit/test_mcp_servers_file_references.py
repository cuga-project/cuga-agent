"""MCP servers files: parsed first, then references resolved value by value."""

import pytest
import yaml
from loguru import logger

from cuga.backend.tools_env.registry.config import references
from cuga.backend.tools_env.registry.config.config_loader import load_service_configs
from cuga.backend.tools_env.registry.config.references import referenced_names


@pytest.fixture
def warnings_logged():
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="WARNING")
    yield logged
    logger.remove(sink)


def _load(tmp_path, text: str):
    path = tmp_path / "mcp_servers.yaml"
    path.write_text(text)
    return load_service_configs(str(path))


WHOLE_FORMS = ["env://MCP_T04_VAL", "$MCP_T04_VAL", "${MCP_T04_VAL}"]


@pytest.mark.unit
@pytest.mark.parametrize("ref", WHOLE_FORMS)
def test_whole_value_reference_resolves_in_each_allowed_field(tmp_path, monkeypatch, warnings_logged, ref):
    monkeypatch.setenv("MCP_T04_VAL", "https://resolved.example.com/mcp")
    services = _load(
        tmp_path,
        "mcpServers:\n"
        "  http_tool:\n"
        f"    url: '{ref}'\n"
        f"    readiness_url: '{ref}'\n"
        "    transport: sse\n"
        "    auth:\n"
        "      type: bearer\n"
        f"      value: '{ref}'\n"
        "  stdio_tool:\n"
        "    command: run-tool\n"
        "    env:\n"
        f"      A: '{ref}'\n"
        "  legacy_env_key:\n"
        "    command: run-tool\n"
        "    environment:\n"
        f"      B: '{ref}'\n",
    )
    http_tool = services["http_tool"]
    assert http_tool.url == "https://resolved.example.com/mcp"
    assert http_tool.readiness_url == "https://resolved.example.com/mcp"
    assert http_tool.auth.value == "https://resolved.example.com/mcp"
    assert services["stdio_tool"].env == {"A": "https://resolved.example.com/mcp"}
    assert services["legacy_env_key"].env == {"B": "https://resolved.example.com/mcp"}
    assert warnings_logged == []


@pytest.mark.unit
@pytest.mark.parametrize("ref", WHOLE_FORMS)
def test_whole_value_reference_resolves_in_gateway_instance_url(monkeypatch, warnings_logged, ref):
    monkeypatch.setenv("MCP_T04_VAL", "https://gw.example.com/instance/abc")
    data = {"mcpServers": {"gw": {"gateway": {"instance_url": ref, "run_as": "service"}}}}
    resolved, refs = references.resolve_references(data)
    assert resolved["mcpServers"]["gw"]["gateway"]["instance_url"] == "https://gw.example.com/instance/abc"
    assert refs == ["env://MCP_T04_VAL"]
    assert warnings_logged == []


@pytest.mark.unit
def test_legacy_services_list_forms_resolve(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_T04_URL", "http://localhost:9999/openapi.json")
    services = _load(tmp_path, "services:\n  - crm:\n      url: ${MCP_T04_URL}\n")
    assert services["crm"].url == "http://localhost:9999/openapi.json"
    services = _load(tmp_path, "- crm:\n    url: env://MCP_T04_URL\n")
    assert services["crm"].url == "http://localhost:9999/openapi.json"


@pytest.mark.unit
def test_embedded_reference_in_url_still_expands_with_deprecation_warning(
    tmp_path, monkeypatch, warnings_logged
):
    monkeypatch.setenv("MCP_T04_PORT", "8123")
    services = _load(
        tmp_path,
        "mcpServers:\n  crm:\n    url: http://localhost:${MCP_T04_PORT}/sse\n    transport: sse\n",
    )
    assert services["crm"].url == "http://localhost:8123/sse"
    assert len(warnings_logged) == 1
    message = warnings_logged[0]
    assert "'crm'" in message and "'url'" in message and "MCP_T04_PORT" in message
    assert "deprecated" in message and "error" in message


@pytest.mark.unit
def test_reference_in_field_outside_the_allowed_list_expands_with_warning(
    tmp_path, monkeypatch, warnings_logged
):
    monkeypatch.setenv("MCP_T04_DESC", "expanded text")
    services = _load(
        tmp_path, "mcpServers:\n  tool:\n    url: http://x/sse\n    description: $MCP_T04_DESC\n"
    )
    assert services["tool"].description == "expanded text"
    assert len(warnings_logged) == 1
    message = warnings_logged[0]
    assert "'tool'" in message and "'description'" in message and "MCP_T04_DESC" in message
    assert "deprecated" in message


@pytest.mark.unit
@pytest.mark.parametrize("hostile", ["line one\nline two", "key: value", "a: b\n  extra:\n    - c"])
def test_env_value_never_changes_yaml_structure(tmp_path, monkeypatch, hostile):
    monkeypatch.setenv("MCP_T04_HOSTILE", hostile)
    services = _load(
        tmp_path,
        "mcpServers:\n"
        "  stdio_tool:\n"
        "    command: run-tool\n"
        "    env:\n"
        "      WHOLE: ${MCP_T04_HOSTILE}\n"
        "      OTHER: kept\n"
        "    description: prefix $MCP_T04_HOSTILE suffix\n",
    )
    assert set(services) == {"stdio_tool"}
    tool = services["stdio_tool"]
    assert tool.env == {"WHOLE": hostile, "OTHER": "kept"}
    assert tool.description == f"prefix {hostile} suffix"


@pytest.mark.unit
def test_secret_store_references_are_left_for_the_consumer(tmp_path, monkeypatch, warnings_logged):
    monkeypatch.setattr(
        "cuga.backend.secrets.resolve_secret", lambda ref: pytest.fail("secrets must not resolve at load")
    )
    text = (
        "mcpServers:\n"
        "  tool:\n"
        "    url: http://x/sse\n"
        "    auth:\n"
        "      type: bearer\n"
        "      value: db://tool-key\n"
        "  stdio_tool:\n"
        "    command: run\n"
        "    env:\n"
        "      A: vault://cuga/a#key\n"
        "      B: aws://cuga/b\n"
    )
    services = _load(tmp_path, text)
    assert services["tool"].auth.value == "db://tool-key"
    assert services["stdio_tool"].env == {"A": "vault://cuga/a#key", "B": "aws://cuga/b"}
    assert warnings_logged == []
    assert referenced_names(yaml.safe_load(text)) == ["db://tool-key", "vault://cuga/a#key", "aws://cuga/b"]


@pytest.mark.unit
def test_secret_store_reference_outside_allowed_fields_is_left_with_warning(
    tmp_path, monkeypatch, warnings_logged
):
    monkeypatch.setattr(
        "cuga.backend.secrets.resolve_secret", lambda ref: pytest.fail("secrets must not resolve at load")
    )
    services = _load(tmp_path, "mcpServers:\n  tool:\n    url: http://x/sse\n    description: db://k\n")
    assert services["tool"].description == "db://k"
    assert len(warnings_logged) == 1 and "'description'" in warnings_logged[0]


@pytest.mark.unit
@pytest.mark.parametrize("ref", WHOLE_FORMS)
def test_unset_var_in_allowed_field_stays_literal_with_warning(tmp_path, monkeypatch, warnings_logged, ref):
    monkeypatch.delenv("MCP_T04_UNSET", raising=False)
    ref = ref.replace("MCP_T04_VAL", "MCP_T04_UNSET")
    services = _load(tmp_path, f"mcpServers:\n  tool:\n    command: run\n    env:\n      K: '{ref}'\n")
    assert services["tool"].env == {"K": ref}
    assert len(warnings_logged) == 1
    assert "MCP_T04_UNSET" in warnings_logged[0] and "'env.K'" in warnings_logged[0]


@pytest.mark.unit
def test_unset_embedded_var_stays_literal(tmp_path, monkeypatch, warnings_logged):
    monkeypatch.delenv("MCP_T04_UNSET", raising=False)
    services = _load(tmp_path, "mcpServers:\n  tool:\n    url: http://h:${MCP_T04_UNSET}/sse\n")
    assert services["tool"].url == "http://h:${MCP_T04_UNSET}/sse"
    assert len(warnings_logged) == 1 and "not set" in warnings_logged[0]


@pytest.mark.unit
def test_env_scheme_outside_a_whole_allowed_value_is_left_as_is_with_warning(
    tmp_path, monkeypatch, warnings_logged
):
    monkeypatch.setenv("MCP_T04_VAL", "value")
    services = _load(
        tmp_path,
        "mcpServers:\n  tool:\n    url: http://h/env://MCP_T04_VAL\n    description: env://MCP_T04_VAL\n",
    )
    assert services["tool"].url == "http://h/env://MCP_T04_VAL"
    assert services["tool"].description == "env://MCP_T04_VAL"
    assert len(warnings_logged) == 2


@pytest.mark.unit
def test_auth_key_is_not_an_allowed_field(monkeypatch, warnings_logged):
    monkeypatch.setenv("MCP_T04_HEADER", "X-Api-Key")
    data = {"mcpServers": {"t": {"auth": {"type": "header", "key": "$MCP_T04_HEADER", "value": "v"}}}}
    resolved, _ = references.resolve_references(data)
    assert resolved["mcpServers"]["t"]["auth"]["key"] == "X-Api-Key"
    assert len(warnings_logged) == 1 and "'auth.key'" in warnings_logged[0]


@pytest.mark.unit
def test_referenced_names_lists_every_reference_without_resolving(monkeypatch, warnings_logged):
    monkeypatch.setattr(
        "cuga.backend.secrets.resolve_secret", lambda ref: pytest.fail("referenced_names must not resolve")
    )
    data = yaml.safe_load(
        "mcpServers:\n"
        "  a:\n"
        "    url: http://localhost:${PORT_A}/sse\n"
        "    auth: {type: bearer, value: db://a-key}\n"
        "  b:\n"
        "    command: run\n"
        "    env: {X: $X_VAR, Y: env://Y_VAR, Z: '${Z_VAR}', P: plain}\n"
        "    args: ['--home', '$HOME_DIR/x']\n"
        "services:\n"
        "  - c:\n"
        "      url: vault://c/url#u\n"
    )
    before = yaml.safe_dump(data)
    assert referenced_names(data) == [
        "env://PORT_A",
        "db://a-key",
        "env://X_VAR",
        "env://Y_VAR",
        "env://Z_VAR",
        "env://HOME_DIR",
        "vault://c/url#u",
    ]
    assert yaml.safe_dump(data) == before
    assert warnings_logged == []


@pytest.mark.unit
def test_load_logs_referenced_names_at_debug(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_T04_VAL", "http://x/sse")
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")
    try:
        _load(tmp_path, "mcpServers:\n  tool:\n    url: env://MCP_T04_VAL\n")
    finally:
        logger.remove(sink)
    assert any("references: env://MCP_T04_VAL" in m for m in logged)


@pytest.mark.unit
def test_plain_dollar_free_file_loads_unchanged(tmp_path, warnings_logged):
    services = _load(tmp_path, "mcpServers:\n  tool:\n    url: http://x/sse\n    description: costs 5 USD\n")
    assert services["tool"].url == "http://x/sse"
    assert warnings_logged == []


@pytest.mark.unit
def test_managed_mcp_file_is_never_expanded(tmp_path, monkeypatch):
    from cuga.backend.server.managed_mcp import read_managed_mcp_servers, write_managed_mcp_yaml

    monkeypatch.setenv("HOME", "/should/not/appear")
    path = str(tmp_path / "managed_mcp_servers.yaml")
    tool = {
        "name": "typed",
        "type": "mcp",
        "url": "http://h/$HOME",
        "description": "$HOME and ${HOME}",
        "transport": "sse",
    }
    write_managed_mcp_yaml({"tools": [tool]}, path)
    servers = read_managed_mcp_servers(path)
    assert servers["typed"]["url"] == "http://h/$HOME"
    assert servers["typed"]["description"] == "$HOME and ${HOME}"
