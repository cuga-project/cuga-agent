"""openlit_init sets OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES at import, except in native OTel mode (PRE7)."""

from __future__ import annotations

import json
import subprocess
import sys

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


# OTEL_SERVICE_NAME from the shell or .env configures service.name in default and OpenLit modes;
# "cuga" is only the fallback. cuga.config loads .env before openlit_init sets the fallback.
REPORT_RESOURCE = """
import json, os

import cuga.backend.observability.openlit_init  # noqa: F401
from opentelemetry.sdk.resources import Resource

attributes = Resource.create().attributes
print("RESOURCE", json.dumps({k: attributes.get(k) for k in ("service.name", "agent.id", "service.version")}))
"""


def _resource_after_import(env: dict[str, str], *, cwd) -> dict[str, str | None]:
    result = subprocess.run(
        [sys.executable, "-c", REPORT_RESOURCE], env=env, cwd=cwd, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("RESOURCE ")]
    return json.loads(line.removeprefix("RESOURCE "))


@pytest.mark.unit
def test_service_name_from_env_file(tmp_path, isolated_env):
    dotenv = tmp_path / "custom.env"
    dotenv.write_text("OTEL_SERVICE_NAME=from-dotenv\n")
    resource = _resource_after_import(isolated_env({"ENV_FILE": str(dotenv)}), cwd=tmp_path)
    assert resource["service.name"] == "from-dotenv"
    assert resource["agent.id"] == "CugaAgent" and resource["service.version"]


@pytest.mark.unit
def test_service_name_from_dotenv_found_in_cwd(tmp_path, isolated_env):
    # No ENV_FILE: config.py's find_dotenv(usecwd=True) finds the .env in the child's cwd first,
    # so the developer's real .env is never read.
    (tmp_path / ".env").write_text("OTEL_SERVICE_NAME=from-cwd-dotenv\n")
    env = isolated_env()
    del env["ENV_FILE"]
    resource = _resource_after_import(env, cwd=tmp_path)
    assert resource["service.name"] == "from-cwd-dotenv"
    assert resource["agent.id"] == "CugaAgent" and resource["service.version"]


@pytest.mark.unit
def test_service_name_defaults_to_cuga_when_unset(tmp_path, isolated_env):
    resource = _resource_after_import(isolated_env(), cwd=tmp_path)  # ENV_FILE is an empty file
    assert resource["service.name"] == "cuga"
    assert resource["agent.id"] == "CugaAgent" and resource["service.version"]
