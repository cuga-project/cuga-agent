"""Agent content and pointers leave env; CUGA's own plumbing uses the CUGA_INTERNAL_ prefix.

Config simplification, rules 2 and 4:

* the workspace policies ``cuga start`` builds reach the server through a file whose path is in
  ``CUGA_INTERNAL_POLICIES_FILE``; ``CUGA_POLICIES_CONTENT`` and ``CUGA_LOAD_POLICIES`` are removed
  and ignored;
* the supervisor roster is ``supervisor.config_path``, and only when the operator set it (the
  shipped default is the CRM demo's file, not a roster);
* manager mode and the thread workspace seed use ``CUGA_INTERNAL_*`` names.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import AbstractAsyncContextManager, contextmanager
from types import SimpleNamespace

import pytest
from langchain_core.prompts import PromptTemplate
from loguru import logger

import cuga.config as config
from cuga import config_refs
from cuga.configurations import run_policies

pytestmark = pytest.mark.unit

_REMOVED = ("CUGA_POLICIES_CONTENT", "CUGA_LOAD_POLICIES")
_ROSTER_KEY = "supervisor.config_path"


@contextmanager
def _warnings():
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        yield messages
    finally:
        logger.remove(sink)


@pytest.fixture
def clean_env(monkeypatch):
    for name in (
        *_REMOVED,
        run_policies.POLICIES_FILE_ENV,
        "CUGA_MANAGER_MODE",
        "CUGA_INTERNAL_MANAGER_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(run_policies, "_cache", {})
    return monkeypatch


# --- workspace policies: a file, not env content ---------------------------------


def test_cli_writes_policies_to_a_file_and_passes_only_its_path(clean_env, tmp_path):
    from cuga.cli import main as cli_main

    clean_env.setattr(config, "DBS_DIR", str(tmp_path / "dbs"))
    workspace = str(tmp_path / "cuga_workspace")

    path = cli_main._write_workspace_policies(workspace, include_email=True)

    assert os.environ[run_policies.POLICIES_FILE_ENV] == path
    assert path.startswith(str(tmp_path / "dbs"))
    content = open(path, encoding="utf-8").read()
    assert content == cli_main._build_workspace_policies(workspace, include_email=True)
    assert "local SMTP sink" in content
    for name in _REMOVED:
        assert name not in os.environ
    # No env value carries the policy text.
    assert not any("## Plan" in value for value in os.environ.values())


def test_server_loads_the_run_policies_file_into_instructions_manager(clean_env, tmp_path):
    from cuga.backend.server import main as server_main
    from cuga.configurations.instructions_manager import InstructionsManager

    run_policies.write_run_policies("## Plan\nUse the workspace only", str(tmp_path))
    received: list[str] = []
    clean_env.setattr(
        InstructionsManager, "set_instructions_from_one_file", lambda self, text=None: received.append(text)
    )

    server_main._load_run_policies()

    assert received == ["## Plan\nUse the workspace only"]


class _StopStartup(BaseException):
    """Ends the lifespan right after the policies load; BaseException so no ``except Exception`` eats it."""


def test_app_lifespan_is_an_async_context_manager():
    from fastapi import FastAPI

    from cuga.backend.server import main as server_main

    # Not started, so nothing runs; a bare async generator here fails `async with` at server start.
    for lifespan in (server_main._app_lifespan, server_main.lifespan):
        assert isinstance(lifespan(FastAPI()), AbstractAsyncContextManager), lifespan


def test_server_startup_loads_the_run_policies_file(clean_env, tmp_path):
    """Startup itself (``async with _app_lifespan(app)``) loads the run's policies file."""
    from fastapi import FastAPI

    from cuga.backend.secrets import seed
    from cuga.backend.server import main as server_main
    from cuga.configurations.instructions_manager import InstructionsManager

    run_policies.write_run_policies("## Plan\nfrom the run file", str(tmp_path))
    received: list[str] = []

    def record_and_stop(self, text=None):
        received.append(text)
        raise _StopStartup

    async def no_secrets():
        return None

    clean_env.setattr(InstructionsManager, "set_instructions_from_one_file", record_and_stop)
    clean_env.setattr(seed, "seed_secrets_from_env", no_secrets)
    clean_env.setenv("CUGA_EVENTS_ENABLED", "")

    async def start():
        async with server_main._app_lifespan(FastAPI()):
            pass

    with pytest.raises(_StopStartup):
        asyncio.run(start())
    assert received == ["## Plan\nfrom the run file"]


def test_each_run_gets_its_own_policies_file(clean_env, tmp_path):
    first = run_policies.write_run_policies("first run", str(tmp_path))
    second = run_policies.write_run_policies("second run", str(tmp_path))
    assert first != second
    assert os.path.basename(first).startswith(f"run_policies_{os.getpid()}_")
    assert open(first, encoding="utf-8").read() == "first run"
    clean_env.setenv(run_policies.POLICIES_FILE_ENV, first)
    assert run_policies.read_run_policies() == "first run"


def test_prompt_uses_the_run_policies_file_when_the_agent_has_no_instructions(clean_env, tmp_path):
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt

    template = PromptTemplate.from_template("[{{ special_instructions }}]", template_format="jinja2")
    run_policies.write_run_policies("Write files only in /ws", str(tmp_path))

    assert (
        create_mcp_prompt([], prompt_template=template, special_instructions="")
        == "[Write files only in /ws]"
    )
    # The agent's own instructions still win.
    assert create_mcp_prompt([], prompt_template=template, special_instructions="mine") == "[mine]"


def test_removed_policy_env_vars_are_ignored(clean_env):
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import create_mcp_prompt
    from cuga.backend.server import main as server_main
    from cuga.configurations.instructions_manager import InstructionsManager

    clean_env.setenv("CUGA_POLICIES_CONTENT", "## Plan\nfrom env")
    clean_env.setenv("CUGA_LOAD_POLICIES", "true")
    received: list[str] = []
    clean_env.setattr(
        InstructionsManager, "set_instructions_from_one_file", lambda self, text=None: received.append(text)
    )
    template = PromptTemplate.from_template("[{{ special_instructions }}]", template_format="jinja2")

    server_main._load_run_policies()

    assert received == []
    assert run_policies.read_run_policies() == ""
    assert create_mcp_prompt([], prompt_template=template, special_instructions="") == "[]"


def test_removed_policy_env_vars_warn_with_the_replacement(clean_env):
    clean_env.setattr(config_refs, "_logged", set())
    clean_env.setenv("CUGA_POLICIES_CONTENT", "## Plan\nfrom env")
    with _warnings() as messages:
        config_refs.warn_removed_env_names()
        config_refs.warn_removed_env_names()
    hits = [m for m in messages if "CUGA_POLICIES_CONTENT is removed and ignored" in m]
    assert len(hits) == 1
    assert "policies folder" in hits[0]


def test_missing_policies_file_gives_no_policies(clean_env, tmp_path):
    clean_env.setenv(run_policies.POLICIES_FILE_ENV, str(tmp_path / "gone.md"))
    assert run_policies.read_run_policies() == ""


# --- supervisor roster: supervisor.config_path, operator-set only ----------------


@pytest.fixture
def roster_env(monkeypatch):
    """No operator value for the roster; the shipped default stays in settings."""
    for name in ("CUGA_SUPERVISOR_ROSTER", "DYNACONF_SUPERVISOR__CONFIG_PATH", "MCP_SERVERS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config_refs, "_logged", set())
    monkeypatch.setattr(config, "settings_layers", lambda: [_shipped_layer()])
    return monkeypatch


def _shipped_layer():
    from cuga.config_layers import LoadedLayer

    path = os.path.join(config.PACKAGE_ROOT, "settings.toml")
    return LoadedLayer(name="settings", path=path, data={"supervisor": {"config_path": "demo_crm.yaml"}})


def _readers() -> dict[str, object]:
    from cuga.backend.server import run_routes
    from cuga.backend.server.demo_setup_utils.registry_tools import custom_registry_tools
    from cuga.supervisor_utils.roster_seed import roster_path

    return {
        "roster_seed": roster_path(),
        "run_routes": run_routes._supervisor_roster_path(),
        "registry_tools": custom_registry_tools(),
    }


def test_shipped_default_config_path_is_not_a_roster(roster_env):
    assert config.settings.get(_ROSTER_KEY)  # the shipped default is not empty
    assert _readers() == {"roster_seed": "", "run_routes": "", "registry_tools": None}


async def test_seed_roster_does_nothing_with_the_shipped_default(roster_env):
    from cuga.supervisor_utils.roster_seed import seed_roster

    assert await seed_roster() == (0, {})


def _set_live_roster(monkeypatch, path: str) -> None:
    monkeypatch.setattr(config.settings.supervisor, "config_path", path)


@pytest.mark.parametrize("how", ["dynaconf", "local_file", "deprecated_env"])
def test_operator_set_config_path_is_the_roster(roster_env, how):
    path = "/rosters/default.yaml"
    _set_live_roster(roster_env, path)
    if how == "dynaconf":
        roster_env.setenv("DYNACONF_SUPERVISOR__CONFIG_PATH", path)
    elif how == "local_file":
        from cuga.config_layers import LoadedLayer

        local = LoadedLayer(
            name="local", path="/work/settings.local.toml", data={"supervisor": {"config_path": path}}
        )
        roster_env.setattr(config, "settings_layers", lambda: [_shipped_layer(), local])
    else:
        roster_env.setenv("CUGA_SUPERVISOR_ROSTER", path)

    assert _readers() == {"roster_seed": path, "run_routes": path, "registry_tools": []}


def _user_settings_layer(value: str):
    from cuga.config_layers import LoadedLayer

    return LoadedLayer(
        name="settings", path="/work/settings.toml", data={"supervisor": {"config_path": value}}
    )


def test_user_file_repeating_the_packaged_default_is_not_a_roster(roster_env):
    # A cwd settings.toml that copies the packaged file repeats the demo default; `cuga start demo`
    # must keep its demo tools (custom_registry_tools() stays None).
    from cuga.config_refs import packaged_default

    default = packaged_default(_ROSTER_KEY)
    assert default
    roster_env.setattr(config, "_is_user_layer", lambda layer: layer.path == "/work/settings.toml")
    roster_env.setattr(config, "settings_layers", lambda: [_user_settings_layer(default)])
    assert _readers() == {"roster_seed": "", "run_routes": "", "registry_tools": None}

    # Env values count even when they equal the default.
    roster_env.setenv("DYNACONF_SUPERVISOR__CONFIG_PATH", default)
    _set_live_roster(roster_env, default)
    assert _readers()["roster_seed"] == default


def test_user_file_with_another_path_is_a_roster(roster_env):
    roster_env.setattr(config, "_is_user_layer", lambda layer: layer.path == "/work/settings.toml")
    roster_env.setattr(config, "settings_layers", lambda: [_user_settings_layer("/rosters/mine.yaml")])
    _set_live_roster(roster_env, "/rosters/mine.yaml")
    assert _readers() == {
        "roster_seed": "/rosters/mine.yaml",
        "run_routes": "/rosters/mine.yaml",
        "registry_tools": [],
    }


def test_deprecated_roster_env_reaches_config_path_on_reload(monkeypatch):
    for name in list(os.environ):
        if name.startswith("DYNACONF_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CUGA_SUPERVISOR_ROSTER", "/rosters/old.yaml # comment")
    try:
        config.reload_settings()
        from cuga.supervisor_utils.roster_seed import roster_path

        assert roster_path() == "/rosters/old.yaml"
    finally:
        monkeypatch.undo()
        config.reload_settings()


# --- internal names ----------------------------------------------------------------


def test_manager_mode_from_cli_writer_reaches_the_server_reader(clean_env, monkeypatch):
    """`cuga start` sets the internal name; the server's manager-mode branch reads it."""
    import asyncio

    import httpx

    from cuga.backend.server.manage_routes import apply

    calls: list[str] = []

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, timeout):
            calls.append(url)
            return httpx.Response(200, request=httpx.Request("POST", url))

    # Swap the module's own ``httpx`` name for a stub namespace, so the real
    # ``httpx.AsyncClient`` stays untouched for anything else in this process.
    monkeypatch.setattr(apply, "httpx", SimpleNamespace(AsyncClient=_Client))
    monkeypatch.setattr(
        "cuga.backend.tools_env.registry.utils.api_utils.get_registry_base_url", lambda: "http://reg.test"
    )

    # The old public-looking name no longer switches manager mode on.
    monkeypatch.setenv("CUGA_MANAGER_MODE", "true")
    asyncio.run(apply.reload_manager_registry())
    assert calls == []

    from cuga.cli import main as cli_main

    source = open(cli_main.__file__, encoding="utf-8").read()
    assert 'os.environ["CUGA_INTERNAL_MANAGER_MODE"] = "true"' in source
    assert '"CUGA_MANAGER_MODE"' not in source
    monkeypatch.setenv("CUGA_INTERNAL_MANAGER_MODE", "true")
    asyncio.run(apply.reload_manager_registry())
    assert calls == ["http://reg.test/reload"]


def test_thread_workspace_seed_reads_the_internal_name(monkeypatch):
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import paths

    monkeypatch.delenv("CUGA_THREAD_WORKSPACE_SEED", raising=False)
    monkeypatch.setenv("CUGA_INTERNAL_THREAD_WORKSPACE_SEED", "crm, ci")
    assert paths._seed_modes() == frozenset({"crm", "ci"})


def test_thread_workspace_seed_old_name_still_works_with_a_warning(monkeypatch):
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import paths

    monkeypatch.setattr(config_refs, "_logged", set())
    monkeypatch.delenv("CUGA_INTERNAL_THREAD_WORKSPACE_SEED", raising=False)
    monkeypatch.setenv("CUGA_THREAD_WORKSPACE_SEED", "crm")
    with _warnings() as messages:
        assert paths._seed_modes() == frozenset({"crm"})
    assert any(
        "CUGA_THREAD_WORKSPACE_SEED is deprecated" in m and "CUGA_INTERNAL_THREAD_WORKSPACE_SEED" in m
        for m in messages
    )


def test_cli_no_longer_writes_the_unused_agent_name(monkeypatch):
    from cuga.cli import main as cli_main

    source = open(cli_main.__file__, encoding="utf-8").read()
    assert "CUGA_AGENT_NAME" not in source
    assert "CUGA_POLICIES_CONTENT" not in source
    assert "CUGA_LOAD_POLICIES" not in source
