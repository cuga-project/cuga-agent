"""Helpers for native OTel tests.

The tracing value is recorded when ``cuga.config`` is imported, and a global OTel provider can be
set only once per process, so most tests run their code in a fresh Python process.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# Nothing listens here, so an exporter that a test creates never reaches a collector.
OTEL_ON = {
    "DYNACONF_OBSERVABILITY__TRACING": "otel",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
    "OTEL_EXPORTER_OTLP_TIMEOUT": "1",
}
_SCRUBBED_PREFIXES = ("OTEL_", "LANGFUSE_", "DYNACONF_")
_SCRUBBED_NAMES = (
    "SETTINGS_TOML_PATH",
    "EVAL_CONFIG_TOML_PATH",
    "CUGA_CONFIGURATIONS_DIR",
    "AGENT_SETTING_CONFIG",
    "ENV_FILE",
    "ENV_FILE_PATH",
    "PYTHON_DOTENV_DISABLED",
    # loguru colors its output with one of these (CI: on GitHub), and the tests read the text.
    "CI",
    "PYCHARM_HOSTED",
)


@pytest.fixture
def otel_on() -> dict[str, str]:
    return dict(OTEL_ON)


@pytest.fixture
def run_python(tmp_path):
    """Run code in a fresh interpreter, in ``tmp_path``, without the developer's settings and .env.

    ``env_file``: a file to load as ENV_FILE. ``search_dotenv``: let CUGA search for ``.env``; the
    test must create ``tmp_path/.env``, where the search stops.
    """

    def _run(
        code: str,
        env: dict[str, str] | None = None,
        *,
        env_file: Path | None = None,
        search_dotenv: bool = False,
        exit_code: int = 0,
    ) -> subprocess.CompletedProcess:
        child = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(_SCRUBBED_PREFIXES) and k not in _SCRUBBED_NAMES
        }
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        child.update(HOME=str(home), ENV_FILE_PATH=os.devnull, OPENAI_API_KEY="sk-test-dummy")
        if search_dotenv:
            assert (tmp_path / ".env").is_file()
        else:
            child["ENV_FILE"] = str(env_file or os.devnull)
        if not (search_dotenv or env_file):
            # Third-party packages call load_dotenv() too, and would find the .env above .venv.
            child["PYTHON_DOTENV_DISABLED"] = "1"
        child.update(env or {})
        result = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(code)],
            env=child,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == exit_code, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        return result

    return _run
