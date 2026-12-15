"""The CLI reads its infrastructure settings from settings and hands them to its children.

Covers ``server.host`` (was ``CUGA_HOST``), which ``cuga start --host`` passes to the child
servers as ``DYNACONF_SERVER__HOST``, and ``skills.opensandbox_domain`` (env
``OPEN_SANDBOX_DOMAIN`` through its ``env://`` reference) (config-simplification, rule 5).
Each test reloads the real settings in a clean env, because references and aliases resolve
at load.
"""

from __future__ import annotations

import os

import pytest

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.cli import main as cli_main
from cuga.config_layers import LOCAL_SETTINGS_ENV


def _managed_env_names() -> set[str]:
    names = set(config_aliases.SETTING_ALIASES) | set(config_aliases.ENV_NAME_ALIASES)
    for _kind, ref in config_classes.SETTING_CLASSES.values():
        names.add(ref.split("://", 1)[1])
    return names | {LOCAL_SETTINGS_ENV}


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
    try:
        yield mp
    finally:
        mp.undo()
        config.reload_settings()


# --- server.host: what `cuga start --host X` hands its children ------------------


@pytest.mark.unit
def test_cli_host_reaches_child_settings_as_server_host(real):
    real.setenv("DYNACONF_SERVER__HOST", "unset")  # tracked, so the CLI's write is undone
    cli_main._export_bind_host("10.1.2.3")
    assert os.environ["DYNACONF_SERVER__HOST"] == "10.1.2.3"
    assert "CUGA_HOST" not in os.environ
    config.reload_settings()  # what the child process does when it starts
    assert config.settings.get("server.host") == "10.1.2.3"


@pytest.mark.unit
def test_cli_host_wins_over_a_deprecated_cuga_host(real):
    real.setenv("DYNACONF_SERVER__HOST", "unset")
    real.setenv("CUGA_HOST", "0.0.0.0")
    cli_main._export_bind_host("10.1.2.3")
    config.reload_settings()
    assert config.settings.get("server.host") == "10.1.2.3"


@pytest.mark.unit
def test_server_host_default_unchanged(real):
    config.reload_settings()
    assert config.settings.get("server.host") == "127.0.0.1"


# --- skills.opensandbox_domain -----------------------------------------------------


@pytest.mark.unit
def test_opensandbox_domain_unset_falls_back_to_localhost_8080(real):
    config.reload_settings()
    assert config.settings.get("skills.opensandbox_domain") is None
    assert cli_main._opensandbox_host_port() == ("localhost", 8080)


@pytest.mark.unit
@pytest.mark.parametrize("name", ["OPEN_SANDBOX_DOMAIN", "DYNACONF_SKILLS__OPENSANDBOX_DOMAIN"])
def test_opensandbox_domain_set_is_used(real, name):
    real.setenv(name, "sandbox.example:9000")
    config.reload_settings()
    assert cli_main._opensandbox_host_port() == ("sandbox.example", 9000)
