"""Fixtures: the collector, and CUGA processes in an environment that the test builds."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from .collector import CollectorUnavailable, OtelCollector

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
REPO_ROOT = Path(__file__).resolve().parents[3]

# All that a CUGA process gets from the developer's shell or from CI. No keys, no OTEL_*, LANGFUSE_* or
# DYNACONF_* variables, and no settings or .env file.
INHERITED = (
    "PATH", "PYTHONPATH", "VIRTUAL_ENV", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE",
    "HF_HOME", "XDG_CACHE_HOME",
)  # fmt: skip


class StillRuns(AssertionError):
    """A CUGA process did not end in time. ``stdout``: what it had printed."""

    def __init__(self, message: str, stdout: str) -> None:
        super().__init__(message)
        self.stdout = stdout


def child_env(directory: Path) -> dict[str, str]:
    env = {name: os.environ[name] for name in INHERITED if name in os.environ}
    for name, folder in {"HOME": "home", "CUGA_DBS_DIR": "dbs", "CUGA_LOGGING_DIR": "logging"}.items():
        (directory / folder).mkdir(exist_ok=True)
        env[name] = str(directory / folder)
    # CUGA downloads its embedding model at startup: use the normal cache, not the empty HOME.
    cache = os.environ.get("FASTEMBED_CACHE_PATH") or str(Path.home() / ".cache" / "cuga" / "fastembed")
    return {
        **env,
        "FASTEMBED_CACHE_PATH": cache,
        "ENV_FILE": os.devnull,
        "ENV_FILE_PATH": os.devnull,
        "PYTHON_DOTENV_DISABLED": "1",  # litellm searches for .env itself
        "CUGA_TEST_ENV": "true",  # the server opens no browser
        "OPENAI_API_KEY": "sk-not-a-key",  # pragma: allowlist secret
        "OPENAI_BASE_URL": "http://127.0.0.1:9",  # a model call would fail, not leave the machine
    }


def _repo_state() -> dict[str, float]:
    return {str(p): p.stat().st_mtime for p in (REPO_ROOT / ".cuga").rglob("*") if p.is_file()}


@pytest.fixture(scope="session")
def collector(tmp_path_factory):
    """One collector for the session. In CI it must start; elsewhere the tests are skipped without it."""
    collector = OtelCollector(tmp_path_factory.mktemp("collector"))
    try:
        collector.start()
    except CollectorUnavailable as e:
        if os.environ.get("CI", "").lower() in ("1", "true", "yes"):
            pytest.fail(f"CI is set, so the collector is required: {e}", pytrace=False)
        pytest.skip(f"No OpenTelemetry Collector: {e}")
    yield collector
    collector.stop()


@pytest.fixture
def service_name() -> str:
    """Unique to the test, so that it finds its own data."""
    return f"cuga-e2e-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def run_cuga(tmp_path):
    """Run ``scripts/<name> <args>``, or a ``python -m`` command, in the directory of the test."""

    # A server start took up to 87 s, offline and with an empty embedding cache.
    def _run(
        *args: str, env: dict[str, str], exit_code: int = 0, timeout: float = 150
    ) -> subprocess.CompletedProcess:
        script = [str(SCRIPTS_DIR / args[0])] if args[0].endswith(".py") else [args[0]]
        before = _repo_state()
        try:
            result = subprocess.run(
                [sys.executable, *script, *args[1:]],
                cwd=tmp_path,
                env={**child_env(tmp_path), **env},
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            text = (e.stderr or b"").decode(errors="replace")[-8000:]
            stdout = (e.stdout or b"").decode(errors="replace")
            raise StillRuns(f"{args} still runs after {timeout} s:\n{text}", stdout) from None
        output = f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-8000:]}"
        assert result.returncode == exit_code, f"exit code {result.returncode}\n{output}"
        assert _repo_state() == before, "the process wrote to .cuga/ of the repository"
        return result

    return _run
