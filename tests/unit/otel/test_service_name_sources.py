"""Where service.name comes from, and what CUGA writes to the OTel resource variables."""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

REPORT = """
import json, os, sys, types
sys.modules["openlit"] = types.SimpleNamespace(init=lambda **kwargs: None)
import cuga.backend.observability.openlit_init
print("ENV", json.dumps({k: os.environ.get(k) for k in ("OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES")}))
"""
NATIVE = """
from cuga.backend.observability.otel.bootstrap import init_otel
from opentelemetry import trace
assert init_otel()
print("NATIVE", trace.get_tracer_provider().resource.attributes["service.name"])
"""


def _line(result, prefix: str) -> str:
    (line,) = [line for line in result.stdout.splitlines() if line.startswith(prefix)]
    return line.removeprefix(prefix)


OPENLIT = {"DYNACONF_OBSERVABILITY__OPENLIT": "true"}


@pytest.mark.parametrize(
    ("mode", "source", "expected"),
    [
        ({}, "shell", "from-shell"),
        ({}, "ENV_FILE", "from-env-file"),
        ({}, ".env", "from-dotenv"),
        ({}, "shell and .env", "from-shell"),
        ({}, "none", "cuga"),
        # The variables are set before OpenLit starts, so not every source again.
        (OPENLIT, "shell and .env", "from-shell"),
        (OPENLIT, "none", "cuga"),
    ],
)
def test_default_and_openlit_modes(run_python, tmp_path, mode, source, expected):
    env, options = dict(mode), {}
    if "shell" in source:
        env["OTEL_SERVICE_NAME"] = "from-shell"
    if source == "ENV_FILE":
        options["env_file"] = tmp_path / "custom.env"
        options["env_file"].write_text("OTEL_SERVICE_NAME=from-env-file\n")
    if ".env" in source:
        (tmp_path / ".env").write_text("OTEL_SERVICE_NAME=from-dotenv\n")
        options["search_dotenv"] = True
    values = json.loads(_line(run_python(REPORT, env, **options), "ENV "))
    assert values["OTEL_SERVICE_NAME"] == expected
    attributes = dict(pair.split("=", 1) for pair in values["OTEL_RESOURCE_ATTRIBUTES"].split(","))
    assert attributes["agent.id"] == "CugaAgent" and attributes["service.version"]


def test_default_mode_keeps_resource_attributes_from_dotenv(run_python, tmp_path):
    (tmp_path / ".env").write_text("OTEL_RESOURCE_ATTRIBUTES=team=from-dotenv\n")
    values = json.loads(_line(run_python(REPORT, search_dotenv=True), "ENV "))
    attributes = dict(pair.split("=", 1) for pair in values["OTEL_RESOURCE_ATTRIBUTES"].split(","))
    assert attributes["team"] == "from-dotenv" and attributes["agent.id"] == "CugaAgent"


@pytest.mark.parametrize("in_shell", [True, False])
def test_native_mode_uses_the_setting(run_python, otel_on, tmp_path, in_shell):
    (tmp_path / ".env").write_text("OTEL_SERVICE_NAME=from-dotenv\n")
    env = {**otel_on, "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": "from-setting"}
    if in_shell:
        env["OTEL_SERVICE_NAME"] = "from-shell"
    result = run_python(REPORT + NATIVE, env, search_dotenv=True)
    # The variable was really there, and the setting still wins.
    assert json.loads(_line(result, "ENV "))["OTEL_SERVICE_NAME"] == (
        "from-shell" if in_shell else "from-dotenv"
    )
    assert _line(result, "NATIVE ") == "from-setting"


def test_native_mode_does_not_write_the_resource_variables(run_python, otel_on):
    result = run_python(REPORT, {**otel_on, "OTEL_RESOURCE_ATTRIBUTES": "team=obs"})
    assert json.loads(_line(result, "ENV ")) == {
        "OTEL_SERVICE_NAME": None,
        "OTEL_RESOURCE_ATTRIBUTES": "team=obs",
    }
