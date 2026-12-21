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
