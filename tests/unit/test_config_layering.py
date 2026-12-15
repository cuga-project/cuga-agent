"""Layered settings load: table merge, settings.local.toml, reload, sandbox fallback."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from loguru import logger

import cuga.config as config
from cuga.config_layers import (
    LOCAL_SETTINGS_ENV,
    Layer,
    deep_merge,
    find_git_root,
    find_local_settings,
    make_layered_settings,
)

SANDBOX_ENV = "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


@pytest.fixture
def isolated(tmp_path):
    """Isolate cwd and env from the developer's machine; restore global settings after.

    The patch context is undone *before* the final reload, so the shared
    ``cuga.config.settings`` is rebuilt from the real environment again.
    """
    mp = pytest.MonkeyPatch()
    work = tmp_path / "work"
    work.mkdir()
    for name in list(os.environ):
        if name.startswith("DYNACONF_") or name == LOCAL_SETTINGS_ENV:
            mp.delenv(name)
    mp.chdir(work)
    try:
        yield mp, work
    finally:
        mp.undo()
        config.reload_settings()


@pytest.mark.unit
def test_deep_merge_tables_merge_and_lists_replace():
    base = {"a": {"x": 1, "y": [1, 2], "nested": {"k": 1, "j": 2}}, "b": 1}
    override = {"a": {"y": [3], "nested": {"k": 9}}, "c": 2}
    merged = deep_merge(base, override)
    assert merged == {"a": {"x": 1, "y": [3], "nested": {"k": 9, "j": 2}}, "b": 1, "c": 2}
    assert base["a"]["y"] == [1, 2]  # inputs untouched


@pytest.mark.unit
def test_later_layer_list_replaces_not_appends(tmp_path, monkeypatch):
    monkeypatch.delenv("DYNACONF_SECTION__ITEMS", raising=False)
    first = _write(tmp_path / "a.toml", '[section]\nitems = ["a", "b"]\nkeep = 1\n')
    second = _write(tmp_path / "b.toml", '[section]\nitems = ["c"]\n')
    layered, state = make_layered_settings(lambda: [Layer("a", first), Layer("b", second)])
    assert layered.section["items"] == ["c"]
    assert layered.section.keep == 1
    assert [layer.name for layer in state.loaded] == ["a", "b"]


@pytest.mark.unit
def test_env_vars_apply_on_top_of_layers_and_reload_rereads(tmp_path, monkeypatch):
    path = _write(tmp_path / "a.toml", "[section]\nvalue = 1\nother = 2\n")
    layered, _ = make_layered_settings(lambda: [Layer("a", path)])
    monkeypatch.setenv("DYNACONF_SECTION__VALUE", "5")
    assert layered.section.value == 5
    assert layered.section.other == 2
    _write(path, "[section]\nvalue = 1\nother = 3\n")
    layered.reload()
    assert layered.section.other == 3
    assert layered.section.value == 5


@pytest.mark.unit
def test_local_file_changes_one_key_and_keeps_other_defaults(isolated):
    mp, work = isolated
    config.reload_settings()
    before = config.settings.advanced_features.to_dict()
    _write(work / "settings.local.toml", "[advanced_features]\ncuga_lite_max_steps = 40\n")
    config.reload_settings()
    after = config.settings.advanced_features.to_dict()
    assert after["cuga_lite_max_steps"] == 40
    before.pop("cuga_lite_max_steps")
    after.pop("cuga_lite_max_steps")
    assert after == before
    assert config.settings_layers()[-1].name == "local"


@pytest.mark.unit
def test_local_file_list_replaces_packaged_list(isolated):
    mp, work = isolated
    _write(work / "settings.local.toml", '[auth]\nmanage_roles = ["Only"]\n')
    config.reload_settings()
    assert list(config.settings.auth.manage_roles) == ["Only"]


@pytest.mark.unit
def test_cuga_mode_present_after_full_load(isolated):
    config.reload_settings()
    # The mode file defines [features] too; merging keeps settings.toml's cuga_mode.
    assert config.settings.features.cuga_mode == config.base_settings.features.cuga_mode
    assert "code_generation" in config.settings.features


@pytest.mark.unit
def test_local_file_overrides_model_mode_knowledge_and_env_overrides_local(isolated):
    mp, work = isolated
    _write(
        work / "settings.local.toml",
        """
        [features]
        code_generation = "from-local"

        [agent.planner.model]
        temperature = 0.77

        [knowledge]
        citation_check = "from-local"
        """,
    )
    config.reload_settings()
    names = [layer.name for layer in config.settings_layers()]
    assert names.index("local") > max(names.index("model"), names.index("mode"), names.index("knowledge"))
    assert config.settings.features.code_generation == "from-local"
    assert config.settings.agent.planner.model.temperature == 0.77
    assert config.settings.agent.planner.model.platform  # sibling keys from the model file kept
    assert config.settings.knowledge.citation_check == "from-local"
    assert "enabled" in config.settings.knowledge

    mp.setenv("DYNACONF_KNOWLEDGE__CITATION_CHECK", "from-env")
    config.settings.reload()
    assert config.settings.knowledge.citation_check == "from-env"
    assert config.settings.features.code_generation == "from-local"


@pytest.mark.unit
def test_phase_one_reads_local_file(isolated):
    mp, work = isolated
    _write(work / "settings.local.toml", '[features]\ncuga_mode = "fast"\n')
    config.reload_settings()
    assert config.base_settings.features.cuga_mode == "fast"
    assert config.modes_file_path.endswith(os.path.join("modes", "fast.toml"))
    assert config.settings.features.cuga_mode == "fast"
    assert config.phase_one_state().merged["features"]["cuga_mode"] == "fast"


@pytest.mark.unit
def test_reload_reproduces_merged_result(isolated):
    mp, work = isolated
    local = _write(work / "settings.local.toml", "[server_ports]\ndemo = 7861\n")
    config.reload_settings()
    merged = config._phase_two_state.merged
    full = config.settings.as_dict()
    # reload_settings() = merged files + validator defaults for keys no file sets.
    assert {k: v for k, v in full["SERVER_PORTS"].items() if k in merged["server_ports"]} == merged[
        "server_ports"
    ]
    config.settings.reload()
    # settings.reload() re-reads the same merged files (it does not re-run validators).
    assert config.settings.as_dict()["SERVER_PORTS"] == merged["server_ports"]
    assert config.settings.as_dict()["FEATURES"] == merged["features"]
    assert config.settings.server_ports.demo == 7861
    assert config.settings.features.cuga_mode
    _write(local, "[server_ports]\ndemo = 7862\n")
    config.settings.reload()
    assert config.settings.server_ports.demo == 7862
    assert config.settings.server_ports.registry  # rest of the table still there


# --- settings.local.toml discovery ------------------------------------------------


@pytest.mark.unit
def test_local_found_in_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_SETTINGS_ENV, raising=False)
    local = _write(tmp_path / "settings.local.toml", "")
    assert find_local_settings(tmp_path) == local.resolve()


@pytest.mark.unit
@pytest.mark.parametrize("git_as_file", [False, True])
def test_local_found_in_git_root(tmp_path, monkeypatch, git_as_file):
    monkeypatch.delenv(LOCAL_SETTINGS_ENV, raising=False)
    repo = tmp_path / "repo"
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    if git_as_file:
        (repo / ".git").write_text("gitdir: elsewhere\n")
    else:
        (repo / ".git").mkdir()
    local = _write(repo / "settings.local.toml", "")
    assert find_git_root(sub) == repo.resolve()
    assert find_local_settings(sub) == local.resolve()


@pytest.mark.unit
def test_local_not_found_above_git_root(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_SETTINGS_ENV, raising=False)
    _write(tmp_path / "settings.local.toml", "")
    repo = tmp_path / "repo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()
    assert find_local_settings(sub) is None


@pytest.mark.unit
def test_local_not_found_in_parent_without_git_root(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_SETTINGS_ENV, raising=False)
    if find_git_root(tmp_path) is not None:
        pytest.skip("tmp_path is inside a git repository")
    _write(tmp_path / "settings.local.toml", "")
    child = tmp_path / "child"
    child.mkdir()
    assert find_local_settings(child) is None


@pytest.mark.unit
def test_cuga_local_settings_env_wins(tmp_path, monkeypatch):
    _write(tmp_path / "settings.local.toml", "")
    chosen = _write(tmp_path / "elsewhere" / "mine.toml", "")
    monkeypatch.setenv(LOCAL_SETTINGS_ENV, str(chosen))
    assert find_local_settings(tmp_path) == chosen.resolve()
    monkeypatch.setenv(LOCAL_SETTINGS_ENV, str(tmp_path / "missing.toml"))
    assert find_local_settings(tmp_path) is None


@pytest.mark.unit
def test_cuga_local_settings_env_used_by_load(isolated):
    mp, work = isolated
    _write(work / "settings.local.toml", "[server_ports]\ndemo = 1111\n")
    chosen = _write(work.parent / "other.toml", "[server_ports]\ndemo = 2222\n")
    mp.setenv(LOCAL_SETTINGS_ENV, str(chosen))
    config.reload_settings()
    assert config.settings.server_ports.demo == 2222


# --- working-directory settings.toml --------------------------------------------


@pytest.mark.unit
def test_cwd_settings_toml_warns_and_still_replaces(isolated):
    mp, work = isolated
    mp.delenv("SETTINGS_TOML_PATH", raising=False)
    cwd_settings = _write(work / "settings.toml", '[features]\ncuga_mode = "balanced"\n')
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        resolved = config._resolve_settings_toml_path()
    finally:
        logger.remove(sink)
    assert Path(resolved).resolve() == cwd_settings.resolve()
    assert any("settings.local.toml" in m and "INSTEAD OF" in m for m in messages)

    mp.setattr(config, "SETTINGS_TOML_PATH", resolved)
    config.reload_settings()
    # Replaced, not merged: a packaged key without a validator default is gone.
    assert config.settings.get("server_ports.demo") is None
    assert config.settings_layers()[0].path == resolved


@pytest.mark.unit
def test_packaged_settings_toml_does_not_warn(isolated):
    mp, work = isolated
    mp.delenv("SETTINGS_TOML_PATH", raising=False)
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        resolved = config._resolve_settings_toml_path()
    finally:
        logger.remove(sink)
    assert resolved == os.path.join(config.PACKAGE_ROOT, "settings.toml")
    assert not any("INSTEAD OF" in m for m in messages)


# --- sandbox_mode platform fallback ------------------------------------------------


@pytest.mark.unit
def test_native_sandbox_falls_back_without_env_write(isolated):
    mp, work = isolated
    mp.setattr(config, "platform", "linux")
    _write(work / "settings.local.toml", '[advanced_features]\nsandbox_mode = "native"\n')
    config.reload_settings()
    assert config.settings.advanced_features.sandbox_mode == "local"
    assert SANDBOX_ENV not in os.environ
    config.settings.reload()
    assert config.settings.advanced_features.sandbox_mode == "local"
    assert SANDBOX_ENV not in os.environ


@pytest.mark.unit
def test_explicit_env_sandbox_mode_keeps_precedence(isolated):
    mp, work = isolated
    mp.setattr(config, "platform", "linux")
    _write(work / "settings.local.toml", '[advanced_features]\nsandbox_mode = "native"\n')
    mp.setenv(SANDBOX_ENV, "opensandbox")
    config.reload_settings()
    assert config.settings.advanced_features.sandbox_mode == "opensandbox"
    mp.setenv(SANDBOX_ENV, "native")
    config.settings.reload()
    assert config.settings.advanced_features.sandbox_mode == "local"
    assert os.environ[SANDBOX_ENV] == "native"  # the user's value is not rewritten


@pytest.mark.unit
def test_native_sandbox_kept_on_macos(isolated):
    mp, work = isolated
    mp.setattr(config, "platform", "darwin")
    _write(work / "settings.local.toml", '[advanced_features]\nsandbox_mode = "native"\n')
    config.reload_settings()
    assert config.settings.advanced_features.sandbox_mode == "native"


@pytest.mark.unit
def test_import_does_not_write_sandbox_env(tmp_path):
    local = _write(tmp_path / "local.toml", '[advanced_features]\nsandbox_mode = "native"\n')
    empty_env = _write(tmp_path / "empty.env", "")
    env = {k: v for k, v in os.environ.items() if not k.startswith("DYNACONF_")}
    env.update({LOCAL_SETTINGS_ENV: str(local), "ENV_FILE": str(empty_env)})
    # Pretend to be Linux only while cuga.config itself is imported (it reads sys.platform
    # once); its dependencies are imported first under the real platform.
    script = (
        "import os, sys, sysconfig, dynaconf, dotenv, loguru, tomllib\n"
        "sysconfig.get_paths()\n"
        "import cuga.config_layers, cuga.backend.llm.request_params\n"
        "real = sys.platform\n"
        "sys.platform = 'linux'\n"
        "import cuga.config as c\n"
        "sys.platform = real\n"
        "assert c.platform == 'linux'\n"
        "c.settings.reload()\n"
        "c.reload_settings()\n"
        f"print(c.settings.advanced_features.sandbox_mode, {SANDBOX_ENV!r} in os.environ)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "local False"
