"""InstructionsManager reads the answer instruction set from [final_answer] settings."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from loguru import logger

import cuga.config as config
from cuga.backend.cuga_graph.utils.nodes_names import NodeNames
from cuga.configurations import instructions_manager as im
from cuga.configurations.instructions_manager import InstructionsManager

pytestmark = pytest.mark.unit

_PACKAGE_ROOT = Path(im.__file__).parent.parent
_ENV_NAMES = (
    "DYNACONF_FINAL_ANSWER__INSTRUCTION_SET",
    "DYNACONF_FINAL_ANSWER__INSTRUCTIONS_BASE_PATH",
    "INSTRUCTIONS_INSTRUCTION_SET",
    "INSTRUCTIONS_BASE_PATH",
)


@contextmanager
def _warnings():
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        yield messages
    finally:
        logger.remove(sink)


@pytest.fixture
def manager():
    m = InstructionsManager()
    original_cache = dict(m._in_memory_cache)
    m._in_memory_cache.clear()
    m._load_configuration()
    try:
        yield m
    finally:
        m._in_memory_cache.clear()
        m._in_memory_cache.update(original_cache)
        m._load_configuration()


@pytest.fixture
def env():
    """Clean instruction env vars; reload settings afterwards so other tests see the defaults."""
    mp = pytest.MonkeyPatch()
    for name in _ENV_NAMES:
        mp.delenv(name, raising=False)
    try:
        yield mp
    finally:
        mp.undo()
        config.reload_settings()


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A fake package root with two instruction sets."""
    base = tmp_path / "configurations" / "instructions"
    for name, text in {"default": "default answer", "concise": "Be concise."}.items():
        (base / name).mkdir(parents=True)
        (base / name / "answer.md").write_text(f"\n{text}\n", encoding="utf-8")
    monkeypatch.setattr(im, "root_dir", tmp_path)
    return tmp_path


def test_default_load_returns_the_packaged_answer_text(manager):
    expected = (_PACKAGE_ROOT / "configurations/instructions/default/answer.md").read_text().strip()
    assert manager.get_instructions("answer") == expected
    assert manager.get_instructions(NodeNames.FINAL_ANSWER_AGENT) == expected
    assert manager.get_instructions("plan") == ""
    assert manager.get_all_instruction_keys() == ["plan", "answer"]


def test_instruction_set_from_settings_loads_that_sets_answer(manager, package, env):
    assert manager.get_instructions("answer") == "default answer"
    env.setenv("DYNACONF_FINAL_ANSWER__INSTRUCTION_SET", "concise")
    config.reload_settings()
    assert manager.get_instructions("answer") == "Be concise."


def test_deprecated_instruction_set_env_name_applies_with_warning(manager, package, env):
    env.setenv("INSTRUCTIONS_INSTRUCTION_SET", "concise")
    with _warnings() as messages:
        config.reload_settings()
    assert manager.get_instructions("answer") == "Be concise."
    assert any(
        "INSTRUCTIONS_INSTRUCTION_SET" in m and "deprecated" in m and "final_answer.instruction_set" in m
        for m in messages
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [("instruction_set", "../../.."), ("instructions_base_path", "..")],
)
def test_path_outside_the_package_is_rejected(manager, package, env, key, value):
    (package.parent / "answer.md").write_text("outside", encoding="utf-8")
    (package.parent / "default").mkdir(exist_ok=True)
    (package.parent / "default" / "answer.md").write_text("outside", encoding="utf-8")
    env.setenv(f"DYNACONF_FINAL_ANSWER__{key.upper()}", value)
    config.reload_settings()
    with _warnings() as messages:
        assert manager.get_instructions("answer") == ""
    assert any("outside config directory" in m for m in messages)


def test_absolute_base_path_outside_the_package_is_rejected(manager, package, env, tmp_path_factory):
    other = tmp_path_factory.mktemp("elsewhere")
    (other / "default").mkdir()
    (other / "default" / "answer.md").write_text("outside", encoding="utf-8")
    env.setenv("DYNACONF_FINAL_ANSWER__INSTRUCTIONS_BASE_PATH", str(other))
    config.reload_settings()
    assert manager.get_instructions("answer") == ""


def test_sibling_directory_with_the_package_name_prefix_is_rejected(manager, package, env):
    sibling = package.parent / f"{package.name}_evil" / "default"
    sibling.mkdir(parents=True)
    (sibling / "answer.md").write_text("outside", encoding="utf-8")
    env.setenv("DYNACONF_FINAL_ANSWER__INSTRUCTIONS_BASE_PATH", f"../{package.name}_evil")
    config.reload_settings()
    assert manager.get_instructions("answer") == ""


def test_overrides_win_and_clearing_restores_the_file(manager, package):
    manager.set_instructions_from_one_file("## Answer\nOverride answer.")
    assert manager.get_instructions("answer") == "Override answer."
    manager.set_instructions_from_one_file(None)
    assert manager.get_instructions("answer") == "default answer"
    manager.set_instruction("answer", "Set directly.")
    assert manager.get_instructions(NodeNames.FINAL_ANSWER_AGENT) == "Set directly."


def test_key_mappings_are_unchanged(manager):
    assert manager.add_key_mapping("alias_for_answer", "answer") is True
    assert manager.add_key_mapping("bad", "missing") is False
    assert manager.remove_key_mapping("alias_for_answer") is True
    assert manager.remove_key_mapping("alias_for_answer") is False
    assert manager.get_key_mappings() == {NodeNames.FINAL_ANSWER_AGENT: "answer"}
