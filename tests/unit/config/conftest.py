"""Fixtures for the configuration tests (none autouse)."""

from __future__ import annotations

import os
import re
from types import SimpleNamespace

import pytest
from loguru import logger

import cuga.config as config
from cuga import config_aliases, config_classes, config_refs
from cuga.config_layers import LOCAL_SETTINGS_ENV, LOCAL_SETTINGS_FILENAME

# Names code under test writes into os.environ; set first so undo() removes them again.
_WRITTEN = ["CUGA_INTERNAL_POLICIES_FILE", "CUGA_INTERNAL_TOKEN_FILE", "CUGA_INTERNAL_MANAGER_MODE"]
_WRITTEN += ["DYNACONF_SERVER__HOST", "MODEL_TEMPERATURE", "MODEL_PROVIDER"]
_WRITTEN += ["MODEL_MAX_TOKENS", "MODEL_TOP_P"]
_NAMES = {*_WRITTEN, LOCAL_SETTINGS_ENV, "PORT", "SSL_KEYFILE", "SSL_CERTFILE", "OPENAI_SSL_VERIFY"}
_NAMES |= {"SETTINGS_TOML_PATH", *config_aliases.SETTING_ALIASES, *config_aliases.REMOVED_ENV_NAMES}
_NAMES |= {*config_aliases.ENV_NAME_ALIASES, *config_aliases.ENV_NAME_ALIASES.values()}
_NAMES |= {ref.split("://", 1)[1] for _kind, ref in config_classes.SETTING_CLASSES.values()}


def _managed(name: str) -> bool:
    patterns = config_aliases.REMOVED_ENV_PATTERNS
    return name.startswith("DYNACONF_") or name in _NAMES or any(re.fullmatch(p, name) for p in patterns)


@pytest.fixture
def cfg(tmp_path):
    """Clean env and cwd for a real settings load; settings are reloaded from the real env after."""
    mp = pytest.MonkeyPatch()
    work = tmp_path / "work"
    work.mkdir()
    for name in _WRITTEN:
        mp.setenv(name, "unset")
    for name in [name for name in os.environ if _managed(name)]:
        mp.delenv(name)
    mp.chdir(work)
    mp.setattr(config_refs, "_logged", set())

    def load(local: str | None = None, **env: str) -> None:
        if local is not None:
            (work / LOCAL_SETTINGS_FILENAME).write_text(local)
        for name, value in env.items():
            mp.setenv(name, value)
        config.reload_settings()

    try:
        yield SimpleNamespace(mp=mp, work=work, load=load)
    finally:
        mp.undo()
        config.reload_settings()


@pytest.fixture
def logged():
    """WARNING-and-above loguru messages logged during the test."""
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    yield messages
    logger.remove(sink)
