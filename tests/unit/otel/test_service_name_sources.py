"""service.name sources in each mode (user decision 2026-11-19, tester round).

Default and OpenLit modes: OTEL_SERVICE_NAME from the shell, ENV_FILE or a cwd ``.env`` sets
the resource service.name; "cuga" is the fallback. agent.id and service.version are merged in
every case. Native mode: ``[observability.otel] service_name`` wins over OTEL_SERVICE_NAME.

cuga.config loads .env before openlit_init sets the "cuga" fallback. Every child runs in a temp
cwd; a case without ENV_FILE puts a ``.env`` there, so config.py's dotenv search stops in the
temp dir and never reaches the developer's ``.env``.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

REPORT = """
import json

import cuga.backend.observability.openlit_init  # noqa: F401
from opentelemetry.sdk.resources import Resource

attributes = Resource.create().attributes
print("RESOURCE", json.dumps({k: attributes.get(k) for k in ("service.name", "agent.id", "service.version")}))
"""

NATIVE_REPORT = """
import os

from cuga.config import settings
from cuga.backend.observability.otel import bootstrap
from cuga.backend.observability.otel.mode import otel_settings

print("ENV", os.environ.get("OTEL_SERVICE_NAME"))
print("NATIVE", bootstrap._resource(settings, otel_settings(settings)).attributes["service.name"])
"""

MODES = [
    pytest.param({}, id="default"),
    pytest.param({"DYNACONF_OBSERVABILITY__OPENLIT": "true"}, id="openlit"),
]


def _run(code: str, env: dict[str, str], cwd) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, cwd=cwd, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _resource(env: dict[str, str], cwd) -> dict[str, str | None]:
    (line,) = [line for line in _run(REPORT, env, cwd).splitlines() if line.startswith("RESOURCE ")]
    return json.loads(line.removeprefix("RESOURCE "))


def _assert_static_attributes(resource: dict[str, str | None]) -> None:
    assert resource["agent.id"] == "CugaAgent"
    assert resource["service.version"]


@pytest.mark.unit
@pytest.mark.parametrize("mode_env", MODES)
def test_shell_service_name_wins(tmp_path, isolated_env, mode_env):
    resource = _resource(isolated_env({**mode_env, "OTEL_SERVICE_NAME": "from-shell"}), tmp_path)
    assert resource["service.name"] == "from-shell"
    _assert_static_attributes(resource)


@pytest.mark.unit
@pytest.mark.parametrize("mode_env", MODES)
def test_env_file_service_name(tmp_path, isolated_env, mode_env):
    dotenv = tmp_path / "custom.env"
    dotenv.write_text("OTEL_SERVICE_NAME=from-env-file\n")
    resource = _resource(isolated_env({**mode_env, "ENV_FILE": str(dotenv)}), tmp_path)
    assert resource["service.name"] == "from-env-file"
    _assert_static_attributes(resource)


@pytest.mark.unit
@pytest.mark.parametrize("mode_env", MODES)
def test_cwd_dotenv_service_name(tmp_path, isolated_env, mode_env):
    (tmp_path / ".env").write_text("OTEL_SERVICE_NAME=from-cwd-dotenv\n")
    env = isolated_env(mode_env)
    del env["ENV_FILE"]
    resource = _resource(env, tmp_path)
    assert resource["service.name"] == "from-cwd-dotenv"
    _assert_static_attributes(resource)


@pytest.mark.unit
@pytest.mark.parametrize("mode_env", MODES)
@pytest.mark.parametrize("dotenv_source", ["env-file-empty", "cwd-dotenv-without-name"])
def test_unset_service_name_falls_back_to_cuga(tmp_path, isolated_env, mode_env, dotenv_source):
    # The two branches of config.py's .env loading: ENV_FILE set (here an empty file), and the
    # search from the cwd (here a .env without OTEL_SERVICE_NAME).
    env = isolated_env(mode_env)
    if dotenv_source == "cwd-dotenv-without-name":
        (tmp_path / ".env").write_text("CUGA_UNRELATED=1\n")
        del env["ENV_FILE"]
    resource = _resource(env, tmp_path)
    assert resource["service.name"] == "cuga"
    _assert_static_attributes(resource)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("shell_env", "expected_env_value"),
    [
        pytest.param({}, "from-cwd-dotenv", id="dotenv-loaded"),
        pytest.param({"OTEL_SERVICE_NAME": "from-shell"}, "from-shell", id="shell-and-dotenv"),
    ],
)
def test_native_mode_setting_wins_over_otel_service_name(
    tmp_path, isolated_env, shell_env, expected_env_value
):
    (tmp_path / ".env").write_text("OTEL_SERVICE_NAME=from-cwd-dotenv\n")
    env = isolated_env(
        {
            "DYNACONF_OBSERVABILITY__OTEL__ENABLED": "true",
            "DYNACONF_OBSERVABILITY__OTEL__SERVICE_NAME": "from-setting",
            **shell_env,
        }
    )
    del env["ENV_FILE"]
    lines = _run(NATIVE_REPORT, env, tmp_path).splitlines()
    # The child really had OTEL_SERVICE_NAME (from .env or the shell); the setting still wins.
    assert f"ENV {expected_env_value}" in lines, lines
    assert "NATIVE from-setting" in lines, lines
