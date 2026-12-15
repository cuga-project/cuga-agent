"""The knowledge server and the ``cuga knowledge`` CLI read their addresses and limits from settings.

Covers ``knowledge.engine.max_ingest_workers``, ``knowledge.mcp.port``/``transport``,
``service_urls.backend_url`` and ``service_urls.api_base`` (config-simplification, rule 5):
each one comes from settings, the deprecated env names still work through the aliases,
and the effective defaults are unchanged when nothing is set.

Most tests run the readers against stub settings. A few reload the real settings to cover
the deprecated aliases end to end; reloading is slow, so keep those few.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import pytest
from typer.testing import CliRunner

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.backend.knowledge import mcp_server
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.cli import knowledge_cmds
from cuga.config_layers import LOCAL_SETTINGS_ENV

_KEY = "knowledge.engine.max_ingest_workers"


class StubSettings(dict):
    """Nested dict with Dynaconf-style dotted ``get``."""

    def get(self, key: str, default: Any = None) -> Any:
        node: Any = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = dict.get(node, part)
        return node


@pytest.fixture
def stub(monkeypatch):
    """Install stub settings as ``cuga.config.settings`` and clear the platform env."""
    for name in ("PORT", "SSL_KEYFILE", "SSL_CERTFILE"):
        monkeypatch.delenv(name, raising=False)

    def install(data: dict) -> StubSettings:
        settings = StubSettings(data)
        monkeypatch.setattr(config, "settings", settings)
        return settings

    return install


@dataclass
class _Layer:
    name: str
    data: dict
    path: str = ""


# --- knowledge.engine.max_ingest_workers: who set it ---------------------------


_SHIPPED = [_Layer("settings", {}), _Layer("knowledge", {"knowledge": {"engine": {"max_ingest_workers": 2}}})]


@pytest.mark.unit
def test_shipped_value_only_is_not_an_operator_value():
    assert not config_refs.key_set_by_operator(_KEY, _SHIPPED, {}, current=2)


@pytest.mark.unit
@pytest.mark.parametrize(
    "environ",
    [
        {"CUGA_MAX_INGEST_WORKERS": "2"},
        {"DYNACONF_KNOWLEDGE__ENGINE__MAX_INGEST_WORKERS": "2"},
    ],
)
def test_env_value_equal_to_shipped_default_is_an_operator_value(environ):
    assert config_refs.key_set_by_operator(_KEY, _SHIPPED, environ, current=2)


@pytest.mark.unit
def test_local_file_value_is_an_operator_value():
    layers = [*_SHIPPED, _Layer("local", {"knowledge": {"engine": {"max_ingest_workers": 2}}})]
    assert config_refs.key_set_by_operator(_KEY, layers, {}, current=2)


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["", "   ", "lots"])
def test_empty_or_unusable_old_value_is_not_an_operator_value(raw):
    # The load treats an empty old value as unset and ignores one it cannot parse.
    assert not config_refs.key_set_by_operator(_KEY, _SHIPPED, {"CUGA_MAX_INGEST_WORKERS": raw}, current=2)


@pytest.mark.unit
def test_other_keys_env_does_not_count():
    assert not config_refs.key_set_by_operator(_KEY, _SHIPPED, {"CUGA_KNOWLEDGE_PORT": "9100"}, current=2)


@pytest.mark.unit
def test_plain_mapping_uses_the_profile(monkeypatch):
    monkeypatch.setenv("CUGA_MAX_INGEST_WORKERS", "7")  # a dict has no load history
    cfg = KnowledgeConfig.from_settings({"knowledge": {"enabled": True, "engine": {"max_ingest_workers": 9}}})
    assert cfg.max_ingest_workers == 2


# --- mcp_server: backend address and entry point -----------------------------


@pytest.mark.unit
def test_backend_url_from_settings(stub):
    stub({"service_urls": {"backend_url": "https://backend.example:9443/"}})
    assert mcp_server._backend_url() == "https://backend.example:9443"


@pytest.mark.unit
def test_backend_url_default_when_unset(stub):
    stub({"service_urls": {"backend_url": None}, "auth": {"require_https": False}})
    assert mcp_server._backend_url() == "http://localhost:7860"


@pytest.mark.unit
def test_backend_url_default_matches_main_server_port_and_scheme(stub, monkeypatch):
    # server/main.py does not publish CUGA_BACKEND_URL; the in-process HTTP server derives
    # the address from PORT and auth.require_https, as the server's old env write did.
    stub({"service_urls": {"backend_url": None}, "auth": {"require_https": True}})
    monkeypatch.setenv("PORT", "8080")
    assert mcp_server._backend_url() == "https://localhost:8080"


@pytest.mark.unit
def test_backend_url_unresolved_env_name_falls_back_to_default(stub):
    # The registry passes CUGA_BACKEND_URL=CUGA_BACKEND_URL when it cannot resolve the mapping.
    stub({"service_urls": {"backend_url": "CUGA_BACKEND_URL"}})
    assert mcp_server._backend_url() == "http://localhost:7860"


@pytest.mark.unit
def test_entry_point_defaults_to_stdio_even_when_settings_say_http(stub):
    # The registry launches ``python -m`` over stdio; the shipped "http" must not change that.
    stub({"knowledge": {"mcp": {"transport": "http", "port": 9300}}})
    args = mcp_server._parse_args([])
    assert (args.transport, args.port) == ("stdio", 9300)
    assert mcp_server._parse_args(["--transport", "http"]).transport == "http"


@pytest.mark.unit
def test_entry_point_port_default(stub):
    stub({})
    assert mcp_server._parse_args([]).port == 8113


@pytest.mark.unit
def test_entry_point_runs_the_chosen_transport(stub, monkeypatch):
    stub({"knowledge": {"mcp": {"port": 8113}}})
    calls: list[tuple] = []
    monkeypatch.setattr(mcp_server, "run_http", lambda host, port: calls.append(("http", host, port)))
    monkeypatch.setattr(mcp_server.mcp, "run", lambda transport: calls.append((transport,)))
    mcp_server.main([])
    mcp_server.main(["--transport", "http"])
    mcp_server.main(["--transport", "http", "--port", "9001"])
    assert calls == [("stdio",), ("http", "127.0.0.1", 8113), ("http", "127.0.0.1", 9001)]


# --- cuga knowledge CLI: server address --------------------------------------


@pytest.mark.unit
def test_cli_default_address_is_the_main_server(stub):
    stub(
        {"service_urls": {"api_base": None}, "server": {"host": "127.0.0.1"}, "server_ports": {"demo": 7860}}
    )
    assert knowledge_cmds._cuga_server_base_url() == "http://127.0.0.1:7860"


@pytest.mark.unit
def test_cli_uses_api_base_when_set(stub):
    stub(
        {
            "service_urls": {"api_base": "https://cuga.example:8443/"},
            "server": {"host": "10.0.0.5"},
            "server_ports": {"demo": 9999},
        }
    )
    assert knowledge_cmds._cuga_server_base_url() == "https://cuga.example:8443"


@pytest.mark.unit
def test_cli_builds_address_from_server_settings(stub):
    stub({"service_urls": {"api_base": None}, "server": {"host": "10.0.0.5"}, "server_ports": {"demo": 7999}})
    assert knowledge_cmds._cuga_server_base_url() == "http://10.0.0.5:7999"


@pytest.mark.unit
@pytest.mark.parametrize("bind_host", ["0.0.0.0", "::", "[::]", "", None])
def test_cli_connects_to_loopback_for_a_wildcard_bind_host(stub, bind_host):
    stub({"service_urls": {"api_base": None}, "server": {"host": bind_host}, "server_ports": {"demo": 7860}})
    assert knowledge_cmds._cuga_server_base_url() == "http://127.0.0.1:7860"


@pytest.mark.unit
@pytest.mark.parametrize("command", [["config-get"], ["adaptation-get"]])
def test_cli_commands_share_one_address(stub, monkeypatch, command):
    stub({"service_urls": {"api_base": "http://one.example:1234"}})
    seen: list[str] = []

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"knowledge": {}}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"knowledge": {}}

    def fake_urlopen(url, timeout):
        seen.append(url if isinstance(url, str) else url.full_url)
        return _Resp()

    def fake_get(url, timeout):
        seen.append(url)
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(knowledge_cmds.httpx, "get", fake_get)
    result = CliRunner().invoke(knowledge_cmds.knowledge_app, command)
    assert result.exit_code == 0, result.output
    assert seen == ["http://one.example:1234/api/knowledge/settings"]


# --- real settings: deprecated aliases end to end ----------------------------


def _managed_env_names() -> set[str]:
    names = set(config_aliases.SETTING_ALIASES) | set(config_aliases.ENV_NAME_ALIASES)
    for _kind, ref in config_classes.SETTING_CLASSES.values():
        names.add(ref.split("://", 1)[1])
    return names | {LOCAL_SETTINGS_ENV, "PORT", "SSL_KEYFILE", "SSL_CERTFILE"}


@pytest.fixture
def real(tmp_path):
    """Clean cwd and env for a real ``reload_settings()``; settings are restored afterwards."""
    mp = pytest.MonkeyPatch()
    work = tmp_path / "work"
    work.mkdir()
    managed = _managed_env_names()
    for name in list(os.environ):
        if name.startswith("DYNACONF_") or name in managed:
            mp.delenv(name)
    mp.chdir(work)
    mp.setattr(config_refs, "_logged", set())
    mp.setenv("DYNACONF_KNOWLEDGE__SEARCH__RAG_PROFILE", "max_quality")  # profile value 4
    try:
        yield mp
    finally:
        mp.undo()
        config.reload_settings()


@pytest.mark.unit
def test_real_defaults_unchanged_and_profile_wins_without_override(real):
    config.reload_settings()
    cfg = KnowledgeConfig.from_settings(config.settings)
    assert cfg.max_ingest_workers == 4
    assert (cfg.mcp_transport, cfg.mcp_port) == ("http", 8113)
    assert (mcp_server._parse_args([]).transport, mcp_server._parse_args([]).port) == ("stdio", 8113)
    assert mcp_server._backend_url() == "http://localhost:7860"
    assert knowledge_cmds._cuga_server_base_url() == "http://127.0.0.1:7860"


@pytest.mark.unit
@pytest.mark.parametrize(
    "name", ["CUGA_MAX_INGEST_WORKERS", "DYNACONF_KNOWLEDGE__ENGINE__MAX_INGEST_WORKERS"]
)
def test_real_env_equal_to_shipped_default_wins_over_profile(real, name):
    real.setenv(name, "2")  # the shipped knowledge_settings.toml value
    config.reload_settings()
    assert KnowledgeConfig.from_settings(config.settings).max_ingest_workers == 2


@pytest.mark.unit
def test_real_deprecated_env_names_reach_every_reader(real):
    real.setenv("CUGA_KNOWLEDGE_TRANSPORT", "stdio")
    real.setenv("CUGA_KNOWLEDGE_PORT", "9100")
    real.setenv("CUGA_HOST", "0.0.0.0")
    real.setenv("CUGA_PORT", "8000")
    real.setenv("CUGA_BACKEND_URL", "http://backend.example:1/")
    config.reload_settings()
    cfg = KnowledgeConfig.from_settings(config.settings)
    assert (cfg.mcp_transport, cfg.mcp_port) == ("stdio", 9100)
    assert mcp_server._parse_args([]).port == 9100
    assert mcp_server._backend_url() == "http://backend.example:1"
    assert knowledge_cmds._cuga_server_base_url() == "http://127.0.0.1:8000"
