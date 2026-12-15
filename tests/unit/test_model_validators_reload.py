"""reload_settings() registers the per-model enable_format validators once, and they still apply."""

from __future__ import annotations

import os
import textwrap
from collections import Counter

import pytest

import cuga.config as config
from cuga.config_layers import LOCAL_SETTINGS_ENV


def _enable_format_names() -> Counter:
    return Counter(
        name for v in config.settings.validators for name in v.names if name.endswith(".enable_format")
    )


def _expected_default(platform: str) -> bool:
    return "watsonx" in platform or "rits" in platform or "groq" in platform


@pytest.fixture
def isolated(tmp_path):
    """Isolate cwd and env from the developer's machine; restore global settings after."""
    mp = pytest.MonkeyPatch()
    for name in list(os.environ):
        if name.startswith("DYNACONF_") or name == LOCAL_SETTINGS_ENV:
            mp.delenv(name)
    mp.chdir(tmp_path)
    try:
        yield tmp_path
    finally:
        mp.undo()
        config.reload_settings()


@pytest.mark.unit
def test_validator_count_is_stable_across_reloads(isolated):
    config.reload_settings()
    count = len(config.settings.validators)
    names = _enable_format_names()
    assert names, "expected an enable_format validator for each model"
    assert set(names.values()) == {1}

    for _ in range(3):
        config.reload_settings()
        assert len(config.settings.validators) == count
        assert _enable_format_names() == names


@pytest.mark.unit
def test_enable_format_default_still_applies_after_reload(isolated):
    for _ in range(2):
        config.reload_settings()
        model = config.settings.agent.planner.model
        assert model.enable_format is _expected_default(model.platform)


@pytest.mark.unit
def test_platform_change_on_reload_replaces_the_default(isolated):
    config.reload_settings()
    before = config.settings.agent.planner.model
    # Pick a platform whose enable_format default differs from the current one.
    new_platform = "openai" if _expected_default(before.platform) else "groq"
    count = len(config.settings.validators)

    (isolated / "settings.local.toml").write_text(
        textwrap.dedent(
            f"""
            [agent.planner.model]
            platform = "{new_platform}"
            """
        )
    )
    config.reload_settings()

    model = config.settings.agent.planner.model
    assert model.platform == new_platform
    assert model.enable_format is _expected_default(new_platform)
    assert len(config.settings.validators) == count
    assert _enable_format_names()["agent.planner.model.enable_format"] == 1


@pytest.mark.unit
def test_explicit_enable_format_wins_over_the_default_after_reload(isolated):
    (isolated / "settings.local.toml").write_text(
        textwrap.dedent(
            """
            [agent.planner.model]
            platform = "groq"
            enable_format = false
            """
        )
    )
    config.reload_settings()
    config.reload_settings()
    assert config.settings.agent.planner.model.enable_format is False
