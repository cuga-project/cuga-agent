"""Helpers for native OTel tests.

The global OTel tracer/meter provider can be set only once per process, so tests that set
it run their code in a fresh Python subprocess.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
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


def isolated_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Child env: inherited env minus observability vars, no .env file, plus ``extra``.

    cuga.config loads ``.env`` (or ``ENV_FILE`` with override=True) at import, which would bring
    back scrubbed vars; ENV_FILE pointing at an empty file stops that.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(_SCRUBBED_PREFIXES)}
    env["ENV_FILE"] = os.devnull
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
