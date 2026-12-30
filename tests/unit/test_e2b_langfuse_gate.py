"""E2B sandbox calls are traced to Langfuse only while ``advanced_features.langfuse_tracing`` is on.

A Langfuse client installs a process-wide OpenTelemetry provider, so each case runs in a fresh interpreter.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

KEYS = {"LANGFUSE_PUBLIC_KEY": "pk-lf-fake", "LANGFUSE_SECRET_KEY": "sk-lf-fake"}

# Runs the three traced functions with a fake E2B sandbox. spans() returns what Langfuse recorded.
PRELUDE = """
import asyncio
import os
from types import SimpleNamespace

from langfuse._client.resource_manager import LangfuseResourceManager
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

# Langfuse adds its processor to an existing provider, so this one sees every Langfuse span.
exporter = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(exporter))
trace.set_tracer_provider(provider)

# <before import>

import cuga.backend.tools_env.code_sandbox.e2b_sandbox as e2b
from cuga.config import settings


class FakeSandbox:
    sandbox_id = "fake"

    @classmethod
    def create(cls, timeout):
        return cls()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run_code(self, code):
        return SimpleNamespace(error=None, logs=SimpleNamespace(stdout=["ran"], stderr=[]))


e2b.E2B_AVAILABLE = True
e2b.Sandbox = FakeSandbox


def run_all():
    exporter.clear()
    settings.set("advanced_features.e2b_sandbox_mode", "per-call")
    assert asyncio.run(e2b.execute_code_in_e2b("print('ran')")) == "ran"
    assert isinstance(e2b.E2BSandboxCache().get_or_create("thread-1"), FakeSandbox)
    asyncio.run(e2b.execute_in_e2b_sandbox_lite("x = 1", {}, thread_id="thread-1"))


def spans():
    return {s.name: s.attributes for s in exporter.get_finished_spans()}


def clients():
    return list(LangfuseResourceManager._instances)
"""

ALL_SPANS = {
    "execute_code_in_e2b",
    "get_or_create",
    "create-e2b-sandbox",
    "execute_in_e2b_sandbox_lite",
}


def _run(tmp_path: Path, code: str, env: dict[str, str], *, before_import: str = "") -> None:
    prelude = PRELUDE.replace("# <before import>\n", before_import)
    result = subprocess.run(
        # os._exit skips the exit-time export to the unreachable Langfuse host.
        [sys.executable, "-c", f"{prelude}\nALL_SPANS = {ALL_SPANS!r}\n{code}\nos._exit(0)"],
        cwd=tmp_path,
        env={
            # A minimal environment: no shell variables and no .env file reach cuga.config.
            "HOME": str(tmp_path),
            "PATH": os.defpath,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "LANG": "C.UTF-8",
            "ENV_FILE": os.devnull,
            "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
            "LANGFUSE_FLUSH_INTERVAL": "60",  # seconds; no export is attempted before os._exit
            **env,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _tracing(on: bool) -> dict[str, str]:
    return {"DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": str(on).lower()}


def test_keys_without_the_setting_create_no_client_and_no_spans(tmp_path):
    _run(
        tmp_path,
        """
assert clients() == [], clients()
run_all()
assert clients() == [], clients()
assert spans() == {}, spans()
""",
        {**KEYS, **_tracing(False)},
    )


def test_setting_without_keys_runs_untraced(tmp_path):
    _run(tmp_path, "run_all()\nassert clients() == [] and spans() == {}, spans()", _tracing(True))


@pytest.mark.parametrize("io_capture", [None, "false"])
def test_setting_and_keys_trace_with_the_langfuse_capture_defaults(tmp_path, io_capture):
    env = {**KEYS, **_tracing(True)}
    if io_capture is not None:
        env["LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED"] = io_capture
    _run(
        tmp_path,
        f"""
run_all()
got = spans()
assert set(got) == ALL_SPANS, set(got)
captured = {io_capture is None}
key = "langfuse.observation.input"
assert (key in got["get_or_create"]) is captured, got
assert (key in got["execute_in_e2b_sandbox_lite"]) is captured, got
assert key not in got["execute_code_in_e2b"], got  # capture_input=False: the code is never recorded
assert got["execute_code_in_e2b"]["langfuse.observation.output"] == "ran", got
""",
        env,
    )


@pytest.mark.parametrize("created", ["before_import", "after_import"])
def test_client_created_in_code_without_environment_keys_is_used(tmp_path, created):
    create = "import langfuse\nlangfuse.Langfuse(public_key='pk-lf-code', secret_key='sk-lf-code')\n"
    before, after = (create, "") if created == "before_import" else ("", create)
    _run(
        tmp_path,
        f"""{after}
run_all()
assert clients() == ["pk-lf-code"], clients()
assert set(spans()) == ALL_SPANS, spans()
""",
        _tracing(True),
        before_import=before,
    )


@pytest.mark.parametrize("on", [False, True])
def test_sandbox_creation_error_propagates(tmp_path, on):
    _run(
        tmp_path,
        f"""
def fail(timeout):
    raise ValueError("no sandbox")

FakeSandbox.create = fail
try:
    e2b.E2BSandboxCache().get_or_create("thread-1")
except RuntimeError as e:
    assert "no sandbox" in str(e) and isinstance(e.__cause__, ValueError), repr(e)
else:
    raise AssertionError("the error did not propagate")
errors = {{s.name for s in exporter.get_finished_spans() if s.status.status_code.name == "ERROR"}}
assert errors == ({{"get_or_create", "create-e2b-sandbox"}} if {on} else set()), errors
assert bool(spans()) is {on}, spans()
""",
        {**KEYS, **_tracing(on)},
    )


def test_setting_changed_after_import_applies_to_the_next_call(tmp_path):
    _run(
        tmp_path,
        """
settings.set("advanced_features.langfuse_tracing", True)
run_all()
assert set(spans()) == ALL_SPANS, spans()
settings.set("advanced_features.langfuse_tracing", False)
run_all()
assert spans() == {}, spans()
""",
        {**KEYS, **_tracing(False)},
    )
