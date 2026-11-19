"""openlit_init sets OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES at import, except in native OTel mode (PRE7)."""

from __future__ import annotations

import json

import pytest

REPORT_ENV = """
import json, os

import cuga.backend.observability.openlit_init  # noqa: F401

print("ENV", json.dumps({k: os.environ.get(k) for k in ("OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES")}))
"""


def _env_after_import(run_python, env: dict[str, str]) -> dict[str, str | None]:
    result = run_python(REPORT_ENV, env=env)
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("ENV ")]
    return json.loads(line.removeprefix("ENV "))


@pytest.mark.unit
@pytest.mark.parametrize(
    "mode_env",
    [
        pytest.param({"DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true"}, id="otel"),
        pytest.param(
            {"DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true", "DYNACONF_OBSERVABILITY__OPENLIT": "true"},
            id="otel+openlit-conflict",
        ),
        pytest.param(
            {
                "DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true",
                "DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING": "true",
            },
            id="otel+langfuse-conflict",
        ),
    ],
)
def test_native_otel_mode_leaves_resource_env_unchanged(run_python, mode_env):
    env = _env_after_import(run_python, {**mode_env, "OTEL_RESOURCE_ATTRIBUTES": "team=obs"})
    assert env == {"OTEL_SERVICE_NAME": None, "OTEL_RESOURCE_ATTRIBUTES": "team=obs"}


@pytest.mark.unit
def test_default_mode_still_sets_resource_env(run_python):
    # Langfuse (langfuse_tracing) and host providers created with Resource.create() rely on these.
    env = _env_after_import(run_python, {"OTEL_RESOURCE_ATTRIBUTES": "team=obs"})
    assert env["OTEL_SERVICE_NAME"] == "cuga"
    attributes = dict(pair.split("=", 1) for pair in env["OTEL_RESOURCE_ATTRIBUTES"].split(","))
    assert attributes["team"] == "obs"
    assert attributes["agent.id"] == "CugaAgent"
    assert attributes["service.version"]
