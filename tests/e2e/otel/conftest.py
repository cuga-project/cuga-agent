"""Fixtures for native OTel e2e tests against a real, test-only OpenTelemetry Collector.

Requires Docker; every test here is skipped when Docker is not available. Marked e2e, so
no CI job runs these tests (see tests/e2e/otel/README.md).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from .collector import OtelCollector, docker_available


@pytest.fixture(scope="session")
def otel_collector(tmp_path_factory) -> OtelCollector:
    """One collector container for the session. Select your data by a unique service name."""
    if not docker_available():
        pytest.skip("Docker is not available; the OTel collector e2e tests need it")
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
