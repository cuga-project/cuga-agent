"""Regression test: the OTel unit subprocess helper is isolated from a hostile parent env (R2-SF1).

cuga.config loads ENV_FILE with override=True at import. Before the fix, scrubbing the parent's
observability vars did not help: ENV_FILE brought them back in the child.
"""

from __future__ import annotations

import pytest


@pytest.mark.unit
def test_run_python_ignores_hostile_env_file_and_shell_vars(run_python, tmp_path, monkeypatch):
    hostile = tmp_path / "hostile.env"
    hostile.write_text(
        "DYNACONF_OBSERVABILITY__OPENLIT=true\n"
        "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING=true\n"
        "DYNACONF_OBSERVABILITY__OTEL__ENABLED=true\n"
        "OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:9\n"
        "LANGFUSE_PUBLIC_KEY=pk-hostile\n"
    )
    monkeypatch.setenv("ENV_FILE", str(hostile))
    monkeypatch.setenv("DYNACONF_OBSERVABILITY__OPENLIT", "true")
    monkeypatch.setenv("DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")

    run_python(
        """
        import os

        from cuga.config import settings
        from cuga.backend.observability.otel.mode import resolve_instrumentation_mode

        assert settings.observability.openlit is False, settings.observability.openlit
        assert settings.advanced_features.langfuse_tracing is False
        assert settings.observability.otel.enabled is False
        assert resolve_instrumentation_mode(settings) == "none"
        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in os.environ
        assert "LANGFUSE_PUBLIC_KEY" not in os.environ
        """
    )
