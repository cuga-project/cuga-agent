"""Server-side duplicates read settings, not env (config-simplification, duplicates table).

Covers ``policy.cuga_folder`` (was ``CUGA_FOLDER``), the policy embedder's
``[storage.embedding]`` (was ``STORAGE_/POLICY_EMBEDDING_*``) and the backend address the
knowledge MCP server uses now that ``server/main.py`` no longer writes ``CUGA_BACKEND_URL``
into its own environment. Each value comes from settings; the deprecated env names still
work through the aliases applied at load.

These tests reload the real settings, which is slow, so keep them few.
"""

from __future__ import annotations

import os
import stat
from types import SimpleNamespace

import pytest

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.config_layers import LOCAL_SETTINGS_ENV, LOCAL_SETTINGS_FILENAME

pytestmark = pytest.mark.unit


def _managed_env_names() -> set[str]:
    names = set(config_aliases.SETTING_ALIASES) | set(config_aliases.ENV_NAME_ALIASES)
    names |= set(config_aliases.ENV_NAME_ALIASES.values())
    for _kind, ref in config_classes.SETTING_CLASSES.values():
        names.add(ref.split("://", 1)[1])
    return names | {LOCAL_SETTINGS_ENV, "PORT", "SSL_KEYFILE", "SSL_CERTFILE", "CUGA_INTERNAL_TOKEN_FILE"}


@pytest.fixture
def reloaded(tmp_path):
    """Clean cwd and env, hand back ``load(local_toml=None, **env)``; settings are restored after."""
    mp = pytest.MonkeyPatch()
    work = tmp_path / "work"
    work.mkdir()
    managed = _managed_env_names()
    for name in list(os.environ):
        if name.startswith("DYNACONF_") or name in managed:
            mp.delenv(name)
    # _mint_internal_token writes os.environ directly. delenv(raising=False) records nothing
    # when the name is absent, so setenv first: undo() then restores the original state
    # (removes the name if it was unset) whatever the test wrote.
    mp.setenv("CUGA_INTERNAL_TOKEN_FILE", "unset-by-fixture")
    mp.delenv("CUGA_INTERNAL_TOKEN_FILE")
    mp.chdir(work)
    mp.setattr(config_refs, "_logged", set())

    def load(local_toml: str | None = None, **env: str) -> None:
        if local_toml is not None:
            (work / LOCAL_SETTINGS_FILENAME).write_text(local_toml)
        for name, value in env.items():
            mp.setenv(name, value)
        config.reload_settings()

    try:
        yield SimpleNamespace(load=load, mp=mp, work=work)
    finally:
        mp.undo()
        config.reload_settings()


# --- policy.cuga_folder --------------------------------------------------------------------

_FOLDER = "/tmp/t12-cuga-folder"
_FOLDER_SOURCES = {
    "dynaconf": {"env": {"DYNACONF_POLICY__CUGA_FOLDER": _FOLDER}},
    "local_file": {"local_toml": f'[policy]\ncuga_folder = "{_FOLDER}"\n'},
    "deprecated_env": {"env": {"CUGA_FOLDER": _FOLDER}},
}


def _record_discover(mp, target: str) -> list:
    seen: list = []

    def fake_discover(folder=None):
        seen.append(folder)
        return []

    mp.setattr(target, fake_discover)
    return seen


@pytest.mark.parametrize("source", list(_FOLDER_SOURCES))
def test_cuga_folder_source_reaches_server_and_executor(reloaded, source):
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.local.local_sandbox_executor import (
        LocalSandboxExecutor,
    )
    from cuga.backend.server import main as main_mod

    spec = _FOLDER_SOURCES[source]
    reloaded.load(spec.get("local_toml"), **spec.get("env", {}))
    assert config.settings.policy.cuga_folder == _FOLDER

    # Server: slash-command skill registry.
    server_seen = _record_discover(reloaded.mp, "cuga.backend.skills.discover_skills")
    reloaded.mp.setattr(main_mod, "_skills_effective_enabled", lambda: True)
    main_mod._build_slash_skill_registry()
    assert server_seen == [_FOLDER]

    # Executor: local sandbox copies skills from the same folder.
    executor_seen = _record_discover(reloaded.mp, "cuga.backend.skills.loader.discover_skills")
    LocalSandboxExecutor.__new__(LocalSandboxExecutor)._copy_skills_to_workspace("t12", skills_enabled=True)
    assert executor_seen == [_FOLDER]


def test_cuga_folder_dynaconf_beats_deprecated_env_at_call_sites(reloaded):
    # Before T12 the call sites read CUGA_FOLDER directly, so it won over every settings layer.
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.local.local_sandbox_executor import (
        LocalSandboxExecutor,
    )
    from cuga.backend.server import main as main_mod

    reloaded.load(DYNACONF_POLICY__CUGA_FOLDER=_FOLDER, CUGA_FOLDER="/tmp/t12-deprecated-folder")

    server_seen = _record_discover(reloaded.mp, "cuga.backend.skills.discover_skills")
    reloaded.mp.setattr(main_mod, "_skills_effective_enabled", lambda: True)
    main_mod._build_slash_skill_registry()
    assert server_seen == [_FOLDER]

    executor_seen = _record_discover(reloaded.mp, "cuga.backend.skills.loader.discover_skills")
    LocalSandboxExecutor.__new__(LocalSandboxExecutor)._copy_skills_to_workspace("t12", skills_enabled=True)
    assert executor_seen == [_FOLDER]


def test_cuga_folder_default_and_explicit_executor_folder_wins(reloaded):
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.local.local_sandbox_executor import (
        LocalSandboxExecutor,
    )

    reloaded.load()
    assert config.settings.policy.cuga_folder == ".cuga"
    seen = _record_discover(reloaded.mp, "cuga.backend.skills.loader.discover_skills")
    executor = LocalSandboxExecutor.__new__(LocalSandboxExecutor)
    executor._copy_skills_to_workspace("t12", skills_enabled=True)
    executor._copy_skills_to_workspace("t12", cuga_folder="/explicit", skills_enabled=True)
    assert seen == [".cuga", "/explicit"]


# --- [storage.embedding] for the policy embedder --------------------------------------------


class _Stop(Exception):
    pass


def _capture_policy_storage(mp, target: str) -> dict:
    captured: dict = {}

    def fake_storage(**kwargs):
        captured.update(kwargs)
        raise _Stop

    mp.setattr(target, fake_storage)
    return captured


@pytest.mark.parametrize(
    "env",
    [
        {"DYNACONF_STORAGE__EMBEDDING__MODEL": "m-t12", "DYNACONF_STORAGE__EMBEDDING__PROVIDER": "openai"},
        {"POLICY_EMBEDDING_MODEL": "m-t12", "POLICY_EMBEDDING_PROVIDER": "openai"},
        {"STORAGE_EMBEDDING_MODEL": "m-t12", "STORAGE_EMBEDDING_PROVIDER": "openai"},
    ],
    ids=["dynaconf", "deprecated_policy", "deprecated_storage"],
)
async def test_embedding_settings_reach_policy_storage(reloaded, env):
    from cuga.backend.cuga_graph.policy import configurable
    from cuga.backend.server import main as main_mod

    reloaded.load(**env, POLICY_EMBEDDING_API_KEY="key-t12", POLICY_EMBEDDING_BASE_URL="https://emb.example")
    expected = {
        "embedding_provider": "openai",
        "embedding_model": "m-t12",
        "embedding_api_key": "key-t12",
        "embedding_base_url": "https://emb.example",
    }

    agent_kwargs = _capture_policy_storage(
        reloaded.mp, "cuga.backend.cuga_graph.policy.configurable.PolicyStorage"
    )
    with pytest.raises(_Stop):
        await configurable.create_agent_policy_system("agent-t12")
    assert {k: agent_kwargs[k] for k in expected} == expected

    server_kwargs = _capture_policy_storage(
        reloaded.mp, "cuga.backend.cuga_graph.policy.storage.PolicyStorage"
    )
    with pytest.raises(_Stop):
        await main_mod._initialize_default_draft_policy_system()
    assert {k: server_kwargs[k] for k in expected} == expected


async def test_embedding_dynaconf_beats_deprecated_env_at_call_sites(reloaded):
    # Before T12 the call sites read POLICY_EMBEDDING_MODEL directly, so it won over settings.
    from cuga.backend.cuga_graph.policy import configurable
    from cuga.backend.server import main as main_mod

    reloaded.load(DYNACONF_STORAGE__EMBEDDING__MODEL="m-new", POLICY_EMBEDDING_MODEL="m-deprecated")

    agent_kwargs = _capture_policy_storage(
        reloaded.mp, "cuga.backend.cuga_graph.policy.configurable.PolicyStorage"
    )
    with pytest.raises(_Stop):
        await configurable.create_agent_policy_system("agent-t12")
    assert agent_kwargs["embedding_model"] == "m-new"

    server_kwargs = _capture_policy_storage(
        reloaded.mp, "cuga.backend.cuga_graph.policy.storage.PolicyStorage"
    )
    with pytest.raises(_Stop):
        await main_mod._initialize_default_draft_policy_system()
    assert server_kwargs["embedding_model"] == "m-new"


async def test_embedding_defaults_when_nothing_set(reloaded):
    from cuga.backend.cuga_graph.policy import configurable

    reloaded.load()
    kwargs = _capture_policy_storage(reloaded.mp, "cuga.backend.cuga_graph.policy.configurable.PolicyStorage")
    with pytest.raises(_Stop):
        await configurable.create_agent_policy_system("agent-t12")
    assert kwargs["embedding_provider"] == "local"
    assert kwargs["embedding_model"] == "BAAI/bge-small-en-v1.5"
    assert kwargs["embedding_api_key"] is None
    assert kwargs["embedding_base_url"] is None


# --- backend address: no env write, the knowledge MCP still finds the server ----------------


def test_internal_token_does_not_publish_backend_url(reloaded):
    from cuga.backend.knowledge import mcp_server
    from cuga.backend.server import main as main_mod

    reloaded.load(PORT="8123", DYNACONF_AUTH__REQUIRE_HTTPS="true")
    # The reloaded fixture restores CUGA_INTERNAL_TOKEN_FILE, which the next call writes.
    assert "CUGA_INTERNAL_TOKEN_FILE" not in os.environ
    app_state = SimpleNamespace(internal_token=None)
    main_mod._mint_internal_token(app_state)

    assert "CUGA_BACKEND_URL" not in os.environ
    token_file = os.environ["CUGA_INTERNAL_TOKEN_FILE"]
    assert open(token_file).read() == app_state.internal_token
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    # The in-process knowledge MCP server reaches the same address the old write published.
    assert mcp_server._backend_url() == "https://localhost:8123"


def test_operator_backend_url_still_reaches_knowledge_mcp(reloaded):
    from cuga.backend.knowledge import mcp_server

    reloaded.load(CUGA_BACKEND_URL="http://backend.example:9/")
    assert mcp_server._backend_url() == "http://backend.example:9"
