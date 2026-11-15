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
    max_length: int = 8192,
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


@pytest.fixture(name="make_settings")
def make_settings_fixture():
    """Build a settings stand-in with the sections the observability code reads."""
    return make_settings


@pytest.fixture
def run_python():
    """Run a code snippet in a fresh interpreter; fail with its output when it exits non-zero.

    ``make_settings`` (above) is defined in the snippet's namespace.
    """
    prelude = "from types import SimpleNamespace\n\n" + inspect.getsource(make_settings)

    def _run(code: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        full_env = {**os.environ, **(env or {})}
        result = subprocess.run(
            [sys.executable, "-c", prelude + "\n" + textwrap.dedent(code)],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        return result

    return _run
