"""Settings read at runtime: disable_ssl override, embedding refs, model route, CLI host."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace as NS

import pytest
from typer.testing import CliRunner

import cuga.backend.secrets as secrets
from cuga.backend.llm.models import llm_override_for_config
from cuga.backend.server import main
from cuga.backend.storage.embedding import embedding_service
from cuga.cli import main as cli
from cuga.config import settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "off"),
    [("false", False), ("0", False), (False, False)] + [("true", True), ("1", True), (True, True)],
)
def test_run_override_parses_disable_ssl(cfg, value, off):
    cfg.load(DYNACONF_SECRETS__FORCE_ENV="false")
    override = llm_override_for_config({"model": "m", "disable_ssl": value})
    assert override.get("disable_ssl", False) is off


def test_embedding_config_resolves_secret_references_at_use(monkeypatch):
    emb = NS(provider="openai", model="m", dim=8, api_key=" vault://emb#key ", base_url="env://EMB_URL")
    monkeypatch.setattr(embedding_service, "settings", NS(storage=NS(embedding=emb)))
    monkeypatch.setattr(
        secrets, "resolve_secret", lambda ref: {"vault://emb#key": "sk-1"}.get(ref, "https://e")
    )
    cfg = embedding_service.get_embedding_config()
    assert (cfg["api_key"], cfg["base_url"]) == ("sk-1", "https://e")
    emb.api_key, emb.base_url = "sk-plain", " "
    cfg = embedding_service.get_embedding_config()
    assert (cfg["api_key"], cfg["base_url"]) == ("sk-plain", None)


def test_model_route_sets_settings_llm_and_leaves_env_alone(cfg):
    cfg.load()

    class Request:
        async def json(self):
            return {"provider": "openai", "model": "gpt-x", "maxTokens": 10, "topP": 0.5}

    asyncio.run(main.save_model_config(Request(), current_user=None))
    assert settings.llm.model_name == "gpt-x"
    assert not {"MODEL_PROVIDER", "MODEL_MAX_TOKENS", "MODEL_TOP_P"} & set(os.environ)


@pytest.mark.parametrize(
    ("args", "local", "env", "expected"),
    [
        ([], None, {}, "127.0.0.1"),
        ([], "[server]\nhost = '0.0.0.0'\n", {}, "0.0.0.0"),
        ([], None, {"DYNACONF_SERVER__HOST": "10.0.0.5"}, "10.0.0.5"),
        (["--host", "192.168.1.9"], "[server]\nhost = '0.0.0.0'\n", {}, "192.168.1.9"),
    ],
)
def test_cuga_start_binds_settings_host_unless_given(cfg, monkeypatch, args, local, env, expected):
    cfg.load(local, **env)
    hosts: list[str] = []
    manager = NS(registry_port=1, start_registry=hosts.append)
    monkeypatch.setattr(cli, "_make_app_manager", lambda: manager)
    monkeypatch.setattr(cli, "kill_processes_by_port", lambda ports: None)
    result = CliRunner().invoke(cli.app, ["start", "registry", *args])
    assert result.exit_code == 0, result.output
    assert hosts == [expected]
