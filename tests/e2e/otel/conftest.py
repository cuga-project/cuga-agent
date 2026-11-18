"""Fixtures for native OTel e2e tests against a real, test-only OpenTelemetry Collector.

Requires Docker. Locally, the collector tests are skipped when Docker or the collector image
is not available. In CI (``CI`` env var is ``true`` or ``1``) they fail instead, so a broken
setup cannot pass as green. The CI job ``otel-collector`` runs them (see README.md).
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from .collector import CollectorImageUnavailable, OtelCollector, docker_available, ensure_image


def _collector_required() -> bool:
    return os.environ.get("CI", "").strip().lower() in ("1", "true")


def _unavailable(reason: str) -> None:
    if _collector_required():
        pytest.fail(f"{reason} (CI is set, so this fails instead of skipping)", pytrace=False)
    pytest.skip(reason)


@pytest.fixture(scope="session")
def otel_collector(tmp_path_factory) -> OtelCollector:
    """One collector container for the session. Select your data by a unique service name."""
    if not docker_available():
        _unavailable("Docker is not available; the OTel collector e2e tests need it")
    try:
        ensure_image()
    except CollectorImageUnavailable as e:
        _unavailable(f"OTel collector image is not available: {e}")
    collector = OtelCollector(Path(tmp_path_factory.mktemp("otel-collector-out")))
    try:
        collector.start()
    except Exception:
        collector.stop()
        raise
    yield collector
    collector.stop()


@pytest.fixture
def service_name() -> str:
    """A service.name unique to the test, so its spans and metrics can be told apart."""
    return f"cuga-e2e-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def state_dir(tmp_path) -> Path:
    """Per-test directory for the child process's databases and logs."""
    return tmp_path / "cuga-state"
