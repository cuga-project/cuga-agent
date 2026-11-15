"""Exclusivity of native OTel with OpenLit and Langfuse tracing (R1/R2)."""

from __future__ import annotations

import pytest

from cuga.backend.observability import openlit_init
from cuga.backend.observability.otel import bootstrap
from cuga.backend.observability.otel.mode import (
    CONFLICT_MESSAGE,
    ObservabilityConfigError,
    resolve_instrumentation_mode,
)

EXPECTED_MESSAGE = (
    "Invalid observability configuration: [observability.otel] enabled = true cannot be combined with "
    "[observability] openlit = true (and/or [advanced_features] langfuse_tracing = true). Enable only one. "
    "Override with DYNACONF_OBSERVABILITY__OTEL__ENABLED=false or DYNACONF_OBSERVABILITY__OPENLIT=false / "
    "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING=false."
)

CONFLICTS = [
    pytest.param({"openlit": True}, id="openlit"),
    pytest.param({"langfuse": True}, id="langfuse"),
    pytest.param({"openlit": True, "langfuse": True}, id="both"),
]


@pytest.mark.unit
def test_message_is_exact():
    assert CONFLICT_MESSAGE == EXPECTED_MESSAGE


@pytest.mark.unit
@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({}, "none"),
        ({"openlit": True}, "openlit"),
        ({"langfuse": True}, "none"),
        ({"openlit": True, "langfuse": True}, "openlit"),
        ({"otel": True}, "otel"),
    ],
)
def test_resolve_mode_without_conflict(flags, expected, make_settings):
    assert resolve_instrumentation_mode(make_settings(**flags)) == expected


@pytest.mark.unit
def test_resolve_mode_coerces_string_values(make_settings):
    settings = make_settings()
    settings.observability.otel.enabled = "true"
    assert resolve_instrumentation_mode(settings) == "otel"


@pytest.mark.unit
def test_resolve_mode_tolerates_missing_sections():
    assert resolve_instrumentation_mode(object()) == "none"


@pytest.mark.unit
@pytest.mark.parametrize("flags", CONFLICTS)
def test_conflict_raises_exact_message(flags, make_settings):
    with pytest.raises(ObservabilityConfigError) as excinfo:
        resolve_instrumentation_mode(make_settings(otel=True, **flags))
    assert str(excinfo.value) == EXPECTED_MESSAGE
    assert isinstance(excinfo.value, ValueError)


@pytest.mark.unit
@pytest.mark.parametrize("flags", CONFLICTS)
def test_init_otel_propagates_conflict(flags, monkeypatch, make_settings):
    monkeypatch.setattr(bootstrap, "_initialized", False)
    with pytest.raises(ObservabilityConfigError, match="Enable only one"):
        bootstrap.init_otel(settings=make_settings(otel=True, **flags))


@pytest.mark.unit
def test_init_openlit_propagates_conflict(monkeypatch, make_settings):
    monkeypatch.setattr(openlit_init, "_initialized", False)
    monkeypatch.setattr("cuga.config.settings", make_settings(otel=True, openlit=True))
    with pytest.raises(ObservabilityConfigError, match="Enable only one"):
        openlit_init.init_openlit()


@pytest.mark.unit
def test_import_time_init_does_not_raise_on_conflict(run_python):
    result = run_python(
        """
        import cuga.backend.observability.openlit_init as m
        assert m._initialized is False
        print("imported")
        """,
        env={
            "DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true",
            "DYNACONF_OBSERVABILITY__OPENLIT": "true",
        },
    )
    assert "imported" in result.stdout
    assert "Invalid observability configuration" in result.stderr
