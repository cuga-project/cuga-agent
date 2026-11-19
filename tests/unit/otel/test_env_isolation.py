"""Regression test: the OTel unit subprocess helper is isolated from a hostile parent env (R2-SF1).

cuga.config loads ENV_FILE with override=True at import. Before the fix, scrubbing the parent's
observability vars did not help: ENV_FILE brought them back in the child.
"""

from __future__ import annotations

import os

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


@pytest.mark.unit
def test_run_python_ignores_hostile_settings_selectors_and_home(run_python, tmp_path, monkeypatch):
    # SETTINGS_TOML_PATH (and the other config.py selectors) would load another settings file in
    # the child; this one turns native OTel on. The child also gets an empty HOME.
    hostile = tmp_path / "settings.toml"
    hostile.write_text("[observability]\nopenlit = true\n\n[observability.otel]\nenabled = true\n")
    monkeypatch.setenv("SETTINGS_TOML_PATH", str(hostile))
    monkeypatch.setenv("EVAL_CONFIG_TOML_PATH", str(hostile))
    monkeypatch.setenv("AGENT_SETTING_CONFIG", "does-not-exist.toml")

    parent_home = os.environ.get("HOME", "")
    run_python(
        f"""
        import os

        from cuga.config import SETTINGS_TOML_PATH, settings

        assert SETTINGS_TOML_PATH != {str(hostile)!r}, SETTINGS_TOML_PATH
        assert "SETTINGS_TOML_PATH" not in os.environ and "AGENT_SETTING_CONFIG" not in os.environ
        assert settings.observability.otel.enabled is False
        assert settings.observability.openlit is False
        home = os.environ["HOME"]
        assert home != {parent_home!r} and os.path.basename(home).startswith("cuga-otel-child-home-"), home
        assert os.environ["XDG_CONFIG_HOME"].startswith(home)
        """
    )
