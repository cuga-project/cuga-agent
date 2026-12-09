"""Unit tests for sandbox fallback warning, stderr asset banner, and lazy server import (#1222)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import types

from loguru import logger
import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.prepare_node import _loaded_server_app
from cuga.backend.knowledge.awareness import get_engine_from_app_state
from cuga.config import _apply_native_sandbox_fallback

pytestmark = pytest.mark.unit

_SANDBOX_MODE_ENV = "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE"


def _unset_sandbox_mode_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset the variable so that monkeypatch also undoes the value the fallback writes.

    ``delenv`` of a missing variable records nothing, so the fallback's write would
    stay in ``os.environ`` for every later test. ``setenv`` first records the original.
    """
    monkeypatch.setenv(_SANDBOX_MODE_ENV, "")
    monkeypatch.delenv(_SANDBOX_MODE_ENV)


def test_native_sandbox_fallback_logs_warning_without_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_sandbox_mode_env(monkeypatch)
    records: list[tuple[str, str]] = []
    sink_id = logger.add(lambda msg: records.append((msg.record["level"].name, msg.record["message"])))
    try:
        fell_back = _apply_native_sandbox_fallback("native", "linux")
    finally:
        logger.remove(sink_id)

    assert fell_back is True
    assert os.environ.get("DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE") == "local"
    assert len(records) == 1
    level, message = records[0]
    assert level == "WARNING"
    assert "without a sandbox" in message.lower()


def test_native_sandbox_fallback_noop_on_darwin_or_non_native(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_sandbox_mode_env(monkeypatch)
    records: list[str] = []
    sink_id = logger.add(lambda msg: records.append(msg.record["message"]))
    try:
        assert _apply_native_sandbox_fallback("native", "darwin") is False
        assert _apply_native_sandbox_fallback("local", "linux") is False
    finally:
        logger.remove(sink_id)

    assert records == []
    assert "DYNACONF_ADVANCED_FEATURES__SANDBOX_MODE" not in os.environ


def test_prepare_node_and_awareness_do_not_import_server_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "cuga.backend.server.main", raising=False)

    assert _loaded_server_app() is None
    assert get_engine_from_app_state() is None
    assert "cuga.backend.server.main" not in sys.modules

    fake_engine = object()
    fake_app = types.SimpleNamespace(
        state=types.SimpleNamespace(app_state=types.SimpleNamespace(knowledge_engine=fake_engine))
    )
    fake_mod = types.ModuleType("cuga.backend.server.main")
    fake_mod.app = fake_app  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cuga.backend.server.main", fake_mod)

    assert _loaded_server_app() is fake_app
    assert get_engine_from_app_state() is fake_engine


def test_server_main_asset_banner_writes_to_stderr_not_stdout() -> None:
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["USE_EMBEDDED_ASSETS"] = "false"

    completed = subprocess.run(
        [sys.executable, "-c", "import cuga.backend.server.main"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""
    assert "Using file system assets" in completed.stderr
