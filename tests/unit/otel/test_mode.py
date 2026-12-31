"""The tracing setting: allowed values, the conflict check, and changes after startup."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cuga.backend.observability.otel import mode

pytestmark = pytest.mark.unit

TRACING = "DYNACONF_OBSERVABILITY__TRACING"
OPENLIT = "DYNACONF_OBSERVABILITY__OPENLIT"
LANGFUSE = "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING"

# Prints which backends run. A stand-in replaces the openlit package, so nothing is instrumented.
PROBE = """
import sys, types
openlit_starts = []
sys.modules["openlit"] = types.SimpleNamespace(init=lambda **kwargs: openlit_starts.append(kwargs))

from cuga.config import settings
from cuga.backend.observability import openlit_init
from cuga.backend.observability.otel.bootstrap import init_otel
from cuga.backend.observability.otel.facade import is_enabled

def start():
    # The order of a public SDK call.
    init_otel()
    openlit_init.init_openlit()
    return is_enabled(), bool(openlit_starts)
"""


def test_default_is_off(run_python):
    run_python(
        PROBE
        + """
assert settings.observability.tracing == "off"
assert settings.observability.otel.service_name == "cuga"
assert settings.observability.otel.metrics is True
assert start() == (False, False)
"""
    )


def test_settings_file_without_the_new_keys_gets_the_defaults(run_python, tmp_path):
    from cuga.config import PACKAGE_ROOT

    lines = (PACKAGE_ROOT / "settings.toml").read_text(encoding="utf-8").splitlines()
    old = [line for line in lines if not line.startswith(("tracing =", "[observability.otel]", "metrics ="))]
    old = [line for line in old if not line.startswith("service_name =")]
    assert len(old) == len(lines) - 4
    (tmp_path / "old.toml").write_text("\n".join(old), encoding="utf-8")
    run_python(
        """
        from cuga.config import settings

        assert settings.observability.tracing == "off"
        assert settings.observability.otel.service_name == "cuga"
        assert settings.observability.otel.metrics is True
        """,
        {"SETTINGS_TOML_PATH": str(tmp_path / "old.toml")},
    )


def _settings(tracing, *switches) -> SimpleNamespace:
    observability = SimpleNamespace(tracing=tracing, openlit="openlit" in switches)
    features = SimpleNamespace(langfuse_tracing="langfuse" in switches)
    return SimpleNamespace(observability=observability, advanced_features=features)


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (("jaeger",), ["'jaeger'", "'off' or 'otel'"]),
        ((False,), ["False", "'off' or 'otel'"]),  # as dynaconf reads "false" from a variable
        (("openlit",), ["observability.openlit = true", f"{OPENLIT}=true"]),
        (("langfuse",), ["advanced_features.langfuse_tracing = true", f"{LANGFUSE}=true"]),
        (("otel", "openlit"), [f"Turn off observability.openlit ({OPENLIT}=false),"]),
        (("otel", "langfuse"), [f"Turn off advanced_features.langfuse_tracing ({LANGFUSE}=false),"]),
        (("otel", "openlit", "langfuse"), [f"{OPENLIT}=false", f"{LANGFUSE}=false"]),
    ],
)
def test_invalid_settings(monkeypatch, settings, expected):
    monkeypatch.setattr(mode, "_startup_tracing", "off")
    with pytest.raises(mode.ObservabilityConfigError) as error:
        mode.record_startup_tracing(_settings(*settings))
    for text in expected:
        assert text in str(error.value)
    assert mode.startup_tracing() == "off"


@pytest.mark.parametrize("switches", [(), ("openlit",), ("langfuse",), ("openlit", "langfuse")])
def test_the_old_switches_are_valid_without_native_otel(monkeypatch, switches):
    monkeypatch.setattr(mode, "_startup_tracing", "otel")
    mode.record_startup_tracing(_settings("off", *switches))
    assert mode.startup_tracing() == "off"


@pytest.mark.parametrize(
    ("entry", "env", "expected"),
    [
        ("from cuga import CugaAgent", {TRACING: "false"}, "= False: use 'off' or 'otel'"),
        ("from cuga import CugaAgent", {TRACING: "otel", LANGFUSE: "true"}, f"{LANGFUSE}=false"),
        ("import cuga.backend.server.main", {TRACING: "otel", OPENLIT: "true"}, f"{OPENLIT}=false"),
    ],
    ids=["SDK, value", "SDK, two backends", "server, two backends"],
)
def test_invalid_settings_stop_the_import(run_python, entry, env, expected):
    # The values are above. This is the check in cuga.config, with the variables that a user sets.
    result = run_python(f"import cuga\n{entry}", env, exit_code=1, fresh=True)
    error = result.stderr.strip().splitlines()[-1]
    assert "ObservabilityConfigError" in error and expected in error


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({OPENLIT: "true"}, (False, True)),
        ({LANGFUSE: "true"}, (False, False)),
        ({OPENLIT: "true", LANGFUSE: "true"}, (False, True)),
        ({TRACING: "otel"}, (True, False)),
        ({TRACING: ""}, (False, False)),
    ],
)
def test_valid_settings_start_one_backend(run_python, otel_on, env, expected):
    run_python(PROBE + f"assert start() == {expected}, start()", {**otel_on, TRACING: "off", **env})


def _reports(result) -> list[str]:
    return [line for line in result.stderr.splitlines() if "| ERROR" in line or "after startup" in line]


@pytest.mark.parametrize(
    ("startup", "value", "level"),
    [
        ("otel", "off", "WARNING"),
        ("off", "otel", "WARNING"),
        ("otel", "jaeger", "ERROR"),
        ("off", "langfuse", "ERROR"),
    ],
)
@pytest.mark.parametrize("change", ["reload", "set"])
def test_reload_keeps_the_startup_backend_and_logs_once(run_python, otel_on, startup, value, level, change):
    apply = (
        f"import os; os.environ[{TRACING!r}] = {value!r}; settings.reload()"
        if change == "reload"
        else f"settings.set('observability.tracing', {value!r})"
    )
    result = run_python(
        PROBE
        + f"""
expected = ({startup == "otel"}, False)
assert start() == expected
{apply}
assert settings.observability.tracing == {value!r}
assert [start() for _ in range(3)] == [expected] * 3
""",
        {**otel_on, TRACING: startup},
    )
    (line,) = _reports(result)
    assert level in line and repr(value) in line and f"Tracing stays {startup!r}" in line
    if level == "WARNING":
        assert f"({TRACING}) before CUGA is imported" in line


def test_reload_logs_every_new_value(run_python, otel_on):
    result = run_python(
        PROBE
        + """
for value in ("off", "jaeger", "off", "otel"):
    settings.set("observability.tracing", value)
    start()
""",
        otel_on,
    )
    assert len(_reports(result)) == 2


@pytest.mark.parametrize("switch", ["observability.openlit", "advanced_features.langfuse_tracing"])
def test_reload_old_switch_while_otel_runs_only_warns(run_python, otel_on, switch):
    result = run_python(
        PROBE
        + f"""
assert start() == (True, False)
settings.set({switch!r}, True)
assert start() == (True, False)
assert start() == (True, False)
""",
        otel_on,
    )
    (line,) = _reports(result)
    assert "WARNING" in line and f"{switch} = true" in line
    assert ("Langfuse then also traces, if its keys are set" in line) == ("langfuse" in switch)


@pytest.mark.parametrize("capture", ["false", "true"])
def test_langfuse_warning_ties_its_content_to_the_startup_setting(run_python, otel_on, capture):
    # test_export.py checks the export itself, for both values. A reloaded value changes nothing.
    reloaded = capture == "false"
    result = run_python(
        PROBE
        + f"""
assert start() == (True, False)
settings.set("observability.otel.capture_message_content", {reloaded})
settings.set("advanced_features.langfuse_tracing", True)
start()
""",
        {**otel_on, "DYNACONF_OBSERVABILITY__OTEL__CAPTURE_MESSAGE_CONTENT": capture},
    )
    (line,) = _reports(result)
    assert (
        "CUGA's exporter sends their prompts and answers only if observability.otel.capture_message_content "
        "was true at startup." in line
    )


@pytest.mark.parametrize("switch", ["observability.openlit", "advanced_features.langfuse_tracing"])
def test_old_switch_turned_on_before_the_first_call_stops_otel(run_python, otel_on, switch):
    result = run_python(
        PROBE
        + f"""
settings.set({switch!r}, True)
assert start() == (False, False)
assert start() == (False, False)
settings.set({switch!r}, False)
assert start() == (True, False)
""",
        otel_on,
    )
    (line,) = _reports(result)
    assert "ERROR" in line and "does not start" in line and f"Turn off {switch}" in line
