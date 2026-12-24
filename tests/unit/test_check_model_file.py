"""scripts/check_model_file.py: the model-file lookup behind ``make env-check``."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_model_file.py"
_spec = importlib.util.spec_from_file_location("check_model_file", _SCRIPT)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DYNACONF_LLM__MODEL_FILE", raising=False)
    monkeypatch.delenv("CUGA_LOCAL_SETTINGS", raising=False)
    monkeypatch.delenv("SETTINGS_TOML_PATH", raising=False)
    return tmp_path


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("[llm]\nmodel_file = 'settings.groq.toml'\n", 0),
        ("[LLM]\nMODEL_FILE = \"settings.groq.toml\"\n", 0),
        ("  [llm]\n  model_file = \"x\"\n", 0),
        ("[llm]\n[other]\nmodel_file = \"x\"\n", 1),
        ("[llm]\nmodel_file = \"\"\n", 1),
        ("[llm\n", 2),
    ],
)
def test_local_file(work, text, code):
    (work / "settings.local.toml").write_text(text)
    assert check.main([]) == code


def test_env_and_dotenv_win_and_cuga_local_settings_is_honored(work, monkeypatch, capsys):
    assert check.main([]) == 1
    assert check.main(["settings.groq.toml"]) == 0 and "(.env)" in capsys.readouterr().out
    monkeypatch.setenv("DYNACONF_LLM__MODEL_FILE", "settings.groq.toml")
    assert check.main([]) == 0 and "(environment)" in capsys.readouterr().out
    monkeypatch.delenv("DYNACONF_LLM__MODEL_FILE")
    other = work / "elsewhere.toml"
    other.write_text("[llm]\nmodel_file = 'x'\n")
    monkeypatch.setenv("CUGA_LOCAL_SETTINGS", str(other))
    assert check.main([]) == 0 and str(other) in capsys.readouterr().out
    (work / "settings.local.toml").write_text("[llm]\nmodel_file = 'x'\n")
    monkeypatch.setenv("CUGA_LOCAL_SETTINGS", "none")
    assert check.main([]) == 1


def test_dotenv_local_settings_selector_is_honored_and_process_env_wins(work, monkeypatch):
    custom = work / "custom.toml"
    custom.write_text("[llm]\nmodel_file = 'x'\n")
    assert check.main(["", str(custom)]) == 0
    assert check.main(["", "none"]) == 1
    monkeypatch.setenv("CUGA_LOCAL_SETTINGS", "none")
    assert check.main(["", str(custom)]) == 1


def test_working_folder_settings_toml_counts_below_the_local_file(work, monkeypatch, capsys):
    (work / "settings.toml").write_text("[llm]\nmodel_file = 'settings.groq.toml'\n")
    assert check.main([]) == 0 and "settings.toml" in capsys.readouterr().out
    (work / "settings.local.toml").write_text("[llm]\nmodel_file = 'settings.openai.toml'\n")
    assert check.main([]) == 0 and "settings.local.toml" in capsys.readouterr().out
    (work / "settings.local.toml").write_text("[other]\nx = 1\n")
    assert check.main([]) == 0 and "(settings.toml)" in capsys.readouterr().out
    elsewhere = work / "elsewhere.toml"
    elsewhere.write_text("[llm]\nmodel_file = ''\n")
    monkeypatch.setenv("SETTINGS_TOML_PATH", str(elsewhere))
    assert check.main([]) == 1


def test_an_exported_empty_selector_wins_over_dotenv(work, monkeypatch):
    (work / "custom.toml").write_text("[llm]\nmodel_file = 'x'\n")
    monkeypatch.setenv("CUGA_LOCAL_SETTINGS", "")
    assert check.main(["", "custom.toml"]) == 1  # the loader uses ./settings.local.toml, which is absent
    (work / "settings.local.toml").write_text("[llm]\nmodel_file = 'y'\n")
    assert check.main(["", "custom.toml"]) == 0


def test_an_unreadable_working_settings_file_fails(work, capsys):
    (work / "settings.toml").write_text("[llm\n")
    assert check.main([]) == 2 and "cannot read" in capsys.readouterr().out


def test_a_blank_local_model_file_hides_the_working_folder_value(work, capsys):
    (work / "settings.toml").write_text("[llm]\nmodel_file = 'settings.groq.toml'\n")
    (work / "settings.local.toml").write_text("[llm]\nmodel_file = ''\n")
    assert check.main([]) == 1 and "empty in settings.local.toml" in capsys.readouterr().out


def test_without_tomllib_nothing_is_checked(work, monkeypatch):
    import builtins

    (work / "settings.local.toml").write_text("[llm]\nmodel_file = 'x'\n")
    real_import = builtins.__import__

    def no_tomllib(name, *args, **kwargs):
        if name == "tomllib":
            raise ModuleNotFoundError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_tomllib)
    assert check.main([]) == 3
