"""Phase 1b edge cases not covered elsewhere: content limit through real settings, the
openlit_init env gate's fallback branch and log text, and the e2e harness .env search (N8)."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
from loguru import logger

from cuga.backend.observability.otel import content
from cuga.backend.observability.otel.content import (
    MIN_MAX_CONTENT_LENGTH,
    TRUNCATION_MARKER,
    ContentPolicy,
    content_policy,
    content_value,
    exception_attributes,
    truncate,
)

COLLECTOR_PY = Path(__file__).resolve().parents[2] / "e2e" / "otel" / "collector.py"


@pytest.fixture
def warnings(monkeypatch):
    monkeypatch.setattr(content, "_warned", set())
    messages: list[str] = []
    handler = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    yield messages
    logger.remove(handler)


# --- content limit -------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(("raw", "expected"), [(0, 0), ("0", 0), (" 300 ", 300), ("256", 256)])
def test_policy_explicit_values_need_no_warning(raw, expected, make_settings, warnings):
    assert content_policy(make_settings(max_length=raw)).max_length == expected
    assert warnings == []


@pytest.mark.unit
def test_policy_from_real_settings_default_and_env_override(run_python):
    # The real Dynaconf path: settings.toml default (0) and the documented env override.
    default = run_python(
        """
        from cuga.config import settings
        from cuga.backend.observability.otel.content import content_policy

        print("LIMIT", content_policy(settings).max_length)
        """
    )
    assert "LIMIT 0" in default.stdout, default.stdout
    assert "max_content_length" not in default.stderr, default.stderr

    raised = run_python(
        """
        from cuga.config import settings
        from cuga.backend.observability.otel.content import content_policy

        for _ in range(3):
            print("LIMIT", content_policy(settings).max_length)
        """,
        env={"DYNACONF_OBSERVABILITY__OTEL__MAX_CONTENT_LENGTH": "100"},
    )
    assert raised.stdout.count("LIMIT 256") == 3, raised.stdout
    assert raised.stderr.count("is below the minimum 256; using 256") == 1, raised.stderr


@pytest.mark.unit
@pytest.mark.parametrize("value", ["y" * 10_000, {"k": "v" * 10_000}, ["z"] * 5_000])
def test_minimum_limit_never_exceeded(value):
    policy = ContentPolicy(capture=True, max_length=MIN_MAX_CONTENT_LENGTH)
    out = content_value(value, policy=policy)
    assert len(out) == MIN_MAX_CONTENT_LENGTH
    assert out.endswith(TRUNCATION_MARKER)


@pytest.mark.unit
def test_truncate_exactly_at_limit_is_unchanged():
    text = "a" * MIN_MAX_CONTENT_LENGTH
    assert truncate(text, max_length=MIN_MAX_CONTENT_LENGTH) == text
    assert len(truncate(text + "b", max_length=MIN_MAX_CONTENT_LENGTH)) == MIN_MAX_CONTENT_LENGTH


@pytest.mark.unit
def test_exception_attributes_unlimited_by_default():
    exc = RuntimeError("m" * 20_000)
    attributes = exception_attributes(exc, policy=ContentPolicy(capture=True))
    assert attributes["exception.message"] == "m" * 20_000
    assert "m" * 20_000 in attributes["exception.stacktrace"]


# --- openlit_init env gate (P2) and log text (N4) ------------------------------------------


@pytest.mark.unit
def test_env_gate_sets_resource_env_when_settings_cannot_load(run_python):
    # _native_otel_selected() returns False on errors other than ObservabilityConfigError,
    # so a broken cuga.config import keeps the pre-existing behavior (env vars set).
    result = run_python(
        """
        import os, sys, types

        sys.modules["cuga.config"] = types.ModuleType("cuga.config")  # no `settings` -> ImportError

        import cuga.backend.observability.openlit_init  # noqa: F401

        print("NAME", os.environ.get("OTEL_SERVICE_NAME"))
        print("ATTRS", os.environ.get("OTEL_RESOURCE_ATTRIBUTES"))
        """
    )
    assert "NAME cuga" in result.stdout, result.stdout
    assert "agent.id=CugaAgent" in result.stdout, result.stdout


@pytest.mark.unit
def test_conflict_at_import_logs_that_import_continues(run_python):
    result = run_python(
        """
        import cuga.backend.observability.openlit_init  # noqa: F401

        print("IMPORTED")
        """,
        env={"DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true", "DYNACONF_OBSERVABILITY__OPENLIT": "true"},
    )
    assert "IMPORTED" in result.stdout
    assert "Import continues; SDK initialize() and server startup raise this error." in result.stderr, (
        result.stderr
    )
    assert "Skipping OpenLit initialization" not in result.stderr


# --- e2e harness .env search (N8) -----------------------------------------------------------


@pytest.fixture
def collector_module(monkeypatch):
    spec = importlib.util.spec_from_file_location("_otel_e2e_collector_under_test", COLLECTOR_PY)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # dataclasses look the module up
    spec.loader.exec_module(module)
    monkeypatch.delenv("ENV_FILE", raising=False)
    return module


@pytest.mark.unit
def test_harness_finds_dotenv_in_a_parent_directory(collector_module, tmp_path, monkeypatch):
    root = tmp_path / "outer" / "repo"
    root.mkdir(parents=True)
    (tmp_path / "outer" / ".env").write_text("CUGA_N8_PROBE=from-parent\nOTEL_SERVICE_NAME=leak\n")
    monkeypatch.setattr(collector_module, "REPO_ROOT", root)

    assert collector_module._find_dotenv() == str(tmp_path / "outer" / ".env")
    env = collector_module.child_env()
    assert env["CUGA_N8_PROBE"] == "from-parent"
    assert "OTEL_SERVICE_NAME" not in env
    assert env["ENV_FILE"] == os.devnull


@pytest.mark.unit
def test_harness_prefers_repo_root_dotenv(collector_module, tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / ".env").write_text("CUGA_N8_PROBE=parent\n")
    (root / ".env").write_text("CUGA_N8_PROBE=root\n")
    monkeypatch.setattr(collector_module, "REPO_ROOT", root)

    assert collector_module._find_dotenv() == str(root / ".env")
    assert collector_module.child_env()["CUGA_N8_PROBE"] == "root"


@pytest.mark.unit
def test_harness_image_inspect_timeout_is_image_unavailable(collector_module, monkeypatch):
    # A hung Docker daemon must reach the conftest as CollectorImageUnavailable: skip locally, fail in CI.
    def hung(cmd, **kwargs):
        raise collector_module.subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(collector_module.subprocess, "run", hung)
    with pytest.raises(
        collector_module.CollectorImageUnavailable, match=r"docker image inspect .* timed out"
    ):
        collector_module.ensure_image("example/image:1")
