"""Helpers for native OTel tests.

The global OTel tracer/meter provider can be set only once per process, so tests that set
it run their code in a fresh Python subprocess.
"""

from __future__ import annotations

import atexit
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from types import SimpleNamespace

import pytest


def make_settings(
    *,
    otel: bool = False,
    openlit: bool = False,
    langfuse: bool = False,
    metrics: bool = True,
    service_name: str = "cuga",
    capture: bool = False,
    max_length: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        observability=SimpleNamespace(
            openlit=openlit,
            otel=SimpleNamespace(
                enabled=otel,
                service_name=service_name,
                metrics=metrics,
                capture_message_content=capture,
                max_content_length=max_length,
            ),
        ),
        advanced_features=SimpleNamespace(langfuse_tracing=langfuse),
        service=SimpleNamespace(tenant_id="", instance_id=""),
    )


# Inherited env vars that would change which instrumentation is active or where it exports.
_SCRUBBED_PREFIXES = ("OTEL_", "LANGFUSE_", "DYNACONF_OBSERVABILITY", "DYNACONF_ADVANCED_FEATURES__LANGFUSE")
# Inherited env vars that select other settings files for cuga.config (config.py).
_SCRUBBED_NAMES = (
    "SETTINGS_TOML_PATH",
    "EVAL_CONFIG_TOML_PATH",
    "ENV_FILE_PATH",
    "CUGA_CONFIGURATIONS_DIR",
    "AGENT_SETTING_CONFIG",
)
_child_home: str | None = None


def _empty_home() -> str:
    """One empty HOME for all child processes of this test run, removed at exit."""
    global _child_home
    if _child_home is None:
        _child_home = tempfile.mkdtemp(prefix="cuga-otel-child-home-")
        atexit.register(shutil.rmtree, _child_home, True)
    return _child_home


def isolated_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Child env: inherited env minus observability vars and settings selectors, no .env file,
    an empty HOME, plus ``extra``.

    cuga.config loads ``.env`` (or ``ENV_FILE`` with override=True) at import, which would bring
    back scrubbed vars; ENV_FILE pointing at an empty file stops that.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(_SCRUBBED_PREFIXES) and k not in _SCRUBBED_NAMES
    }
    env["ENV_FILE"] = os.devnull
    home = _empty_home()
    env.update(
        HOME=home,
        XDG_CONFIG_HOME=os.path.join(home, ".config"),
        XDG_DATA_HOME=os.path.join(home, ".local", "share"),
        XDG_STATE_HOME=os.path.join(home, ".local", "state"),
    )
    env.update(extra or {})
    return env


@pytest.fixture(name="make_settings")
def make_settings_fixture():
    """Build a settings stand-in with the sections the observability code reads."""
    return make_settings


@pytest.fixture(name="isolated_env")
def isolated_env_fixture():
    """``isolated_env`` (above), for tests that start their own subprocess."""
    return isolated_env


@pytest.fixture
def run_python():
    """Run a code snippet in a fresh interpreter; fail with its output when it exits non-zero.

    The child gets ``isolated_env(env)``. ``make_settings`` (above) is defined in its namespace.
    """
    prelude = "from types import SimpleNamespace\n\n" + inspect.getsource(make_settings)

    def _run(code: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [sys.executable, "-c", prelude + "\n" + textwrap.dedent(code)],
            env=isolated_env(env),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        return result

    return _run
