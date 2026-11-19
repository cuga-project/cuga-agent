"""Test-only OpenTelemetry Collector in Docker, and helpers to read what it received.

The collector (``collector-config.yaml``) accepts OTLP/HTTP with a required bearer token and
writes every request it accepts to JSON-lines files in a mounted directory, one per signal.
Tests run real CUGA processes against it (``run_cuga_script``) and assert on the parsed
output (``spans()`` / ``metrics()``), so what is checked is what the collector actually got.

Reuse in later phases: start real agent runs with ``run_cuga_script`` and select their spans
with ``collector.spans(service_name=...)``; give each test its own service name.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = HERE / "scripts"
REPO_ROOT = HERE.parents[2]
CONFIG_FILE = HERE / "collector-config.yaml"
IMAGE = os.environ.get(
    "CUGA_E2E_OTEL_COLLECTOR_IMAGE",
    "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.159.0",
)

# Env vars a child process must not inherit from the developer shell or .env: they would
# change which instrumentation is active or where it exports.
_SCRUBBED_PREFIXES = (
    "OTEL_",
    "LANGFUSE_",
    "DYNACONF_OBSERVABILITY",
    "DYNACONF_ADVANCED_FEATURES__LANGFUSE",
    "TRACELOOP_",
)
# Settings-file selectors for cuga.config that could turn observability on in the child.
# Kept on purpose: AGENT_SETTING_CONFIG / CUGA_CONFIGURATIONS_DIR (the model settings that
# CugaAgent.initialize() uses; CI sets AGENT_SETTING_CONFIG) and HOME (model and cache dirs).
_SCRUBBED_NAMES = ("SETTINGS_TOML_PATH", "EVAL_CONFIG_TOML_PATH", "ENV_FILE_PATH")


class CollectorImageUnavailable(RuntimeError):
    """The collector image is not present locally and ``docker pull`` failed."""


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_image(image: str = IMAGE, *, timeout: float = 300) -> None:
    """Pull ``image`` unless it is present locally; raise CollectorImageUnavailable on failure."""
    try:
        if (
            subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=30).returncode
            == 0
        ):
            return
        result = subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise CollectorImageUnavailable(f"{' '.join(e.cmd)} timed out after {e.timeout}s") from e
    if result.returncode != 0:
        raise CollectorImageUnavailable(f"docker pull {image} failed:\n{result.stdout}{result.stderr}")


def _value(any_value: dict[str, Any]) -> Any:
    """Decode an OTLP JSON AnyValue."""
    if not any_value:
        return None
    kind, raw = next(iter(any_value.items()))
    if kind == "intValue":
        return int(raw)
    if kind == "arrayValue":
        return [_value(v) for v in raw.get("values", [])]
    if kind == "kvlistValue":
        return _attributes(raw.get("values", []))
    return raw


def _attributes(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {item["key"]: _value(item.get("value", {})) for item in items or []}


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str
    kind: int
    status: dict[str, Any]
    attributes: dict[str, Any]
    events: list[dict[str, Any]]
    scope: str
    resource: dict[str, Any]

    @property
    def service_name(self) -> str | None:
        return self.resource.get("service.name")


@dataclass
class Metric:
    name: str
    scope: str
    resource: dict[str, Any]
    data: dict[str, Any] = field(repr=False)

    @property
    def service_name(self) -> str | None:
        return self.resource.get("service.name")

    @property
    def data_points(self) -> list[dict[str, Any]]:
        for kind in ("sum", "gauge", "histogram", "exponentialHistogram", "summary"):
            if kind in self.data:
                return self.data[kind].get("dataPoints", [])
        return []


@dataclass(frozen=True)
class Mark:
    """Line counts of the output files at one moment (see ``OtelCollector.mark``)."""

    traces: int
    metrics: int
    logs: int


class OtelCollector:
    def __init__(self, out_dir: Path, *, token: str | None = None) -> None:
        self.out_dir = out_dir
        self.token = token or uuid.uuid4().hex
        self.container = f"cuga-e2e-otel-{uuid.uuid4().hex[:8]}"
        self.endpoint = ""

    # -- lifecycle ---------------------------------------------------------------------------
    def start(self, *, timeout: float = 60) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.out_dir, 0o777)  # the collector image runs as a non-root user
        # On Linux, run as the test user so the output files it writes are readable here.
        user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        subprocess.run(
            [
                "docker", "run", "-d", "--rm", "--name", self.container, *user,
                "-e", f"E2E_OTLP_TOKEN={self.token}",
                "-p", "127.0.0.1::4318",
                "-v", f"{self.out_dir}:/out",
                "-v", f"{CONFIG_FILE}:/etc/otelcol-contrib/config.yaml:ro",
                IMAGE,
            ],
            check=True, capture_output=True, text=True, timeout=300,
        )  # fmt: skip
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            logs = self.logs()
            if "Everything is ready" in logs:
                break
            if self._exited():
                raise RuntimeError(f"collector exited during startup:\n{logs}")
            time.sleep(0.3)
        else:
            raise RuntimeError(f"collector not ready after {timeout}s:\n{self.logs()}")
        port = subprocess.run(
            ["docker", "port", self.container, "4318/tcp"], check=True, capture_output=True, text=True
        ).stdout.split()[0]
        self.endpoint = f"http://{port}"

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.container], capture_output=True, timeout=60)

    def logs(self) -> str:
        result = subprocess.run(
            ["docker", "logs", self.container], capture_output=True, text=True, timeout=30
        )
        return result.stdout + result.stderr

    def _exited(self) -> bool:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.container], capture_output=True, text=True
        )
        return result.stdout.strip() != "true"

    # -- export settings for child processes -------------------------------------------------
    def otlp_env(self, *, token: str | None = None) -> dict[str, str]:
        """OTEL_EXPORTER_OTLP_* env vars that point a child process at this collector."""
        return {
            "OTEL_EXPORTER_OTLP_ENDPOINT": self.endpoint,
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{token or self.token}",
            "OTEL_EXPORTER_OTLP_TIMEOUT": "5",
        }

    # -- reading output ----------------------------------------------------------------------
    def _lines(self, signal: str) -> list[dict[str, Any]]:
        path = self.out_dir / f"{signal}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def mark(self, *, settle: float = 1.0) -> Mark:
        """Wait ``settle`` seconds for pending writes, then record the current output position."""
        time.sleep(settle)
        return Mark(len(self._lines("traces")), len(self._lines("metrics")), len(self._lines("logs")))

    def requests_since(self, mark: Mark, *, settle: float = 1.0) -> dict[str, list[dict[str, Any]]]:
        """Raw export requests written after ``mark`` (waits ``settle`` seconds first)."""
        time.sleep(settle)
        return {
            "traces": self._lines("traces")[mark.traces :],
            "metrics": self._lines("metrics")[mark.metrics :],
            "logs": self._lines("logs")[mark.logs :],
        }

    def spans(self, *, service_name: str | None = None, name: str | None = None) -> list[Span]:
        found = []
        for request in self._lines("traces"):
            for resource_spans in request.get("resourceSpans", []):
                resource = _attributes(resource_spans.get("resource", {}).get("attributes"))
                for scope_spans in resource_spans.get("scopeSpans", []):
                    scope = scope_spans.get("scope", {}).get("name", "")
                    for raw in scope_spans.get("spans", []):
                        span = Span(
                            name=raw["name"],
                            trace_id=raw.get("traceId", ""),
                            span_id=raw.get("spanId", ""),
                            parent_span_id=raw.get("parentSpanId", ""),
                            kind=raw.get("kind", 0),
                            status=raw.get("status", {}),
                            attributes=_attributes(raw.get("attributes")),
                            events=[
                                {"name": e.get("name"), "attributes": _attributes(e.get("attributes"))}
                                for e in raw.get("events", [])
                            ],
                            scope=scope,
                            resource=resource,
                        )
                        if service_name is not None and span.service_name != service_name:
                            continue
                        if name is not None and span.name != name:
                            continue
                        found.append(span)
        return found

    def metrics(self, *, service_name: str | None = None, name: str | None = None) -> list[Metric]:
        found = []
        for request in self._lines("metrics"):
            for resource_metrics in request.get("resourceMetrics", []):
                resource = _attributes(resource_metrics.get("resource", {}).get("attributes"))
                for scope_metrics in resource_metrics.get("scopeMetrics", []):
                    scope = scope_metrics.get("scope", {}).get("name", "")
                    for raw in scope_metrics.get("metrics", []):
                        metric = Metric(name=raw["name"], scope=scope, resource=resource, data=raw)
                        if service_name is not None and metric.service_name != service_name:
                            continue
                        if name is not None and metric.name != name:
                            continue
                        found.append(metric)
        return found

    def wait_for(self, predicate: Callable[[], Any], *, timeout: float = 15) -> Any:
        """Poll ``predicate`` until it returns a truthy value; return that value (or the last one)."""
        deadline = time.monotonic() + timeout
        result = predicate()
        while not result and time.monotonic() < deadline:
            time.sleep(0.25)
            result = predicate()
        return result


def _find_dotenv() -> str:
    """The .env that cuga.config finds for a child started in REPO_ROOT (searches upwards)."""
    for directory in (REPO_ROOT, *REPO_ROOT.parents):
        if (directory / ".env").is_file():
            return str(directory / ".env")
    return ""


def child_env(extra: dict[str, str] | None = None, *, state_dir: Path | None = None) -> dict[str, str]:
    """Environment for a CUGA child process: inherited env minus observability settings, no .env, plus ``extra``."""
    # cuga.config loads .env (or ENV_FILE, overriding) at import, which would bring scrubbed vars
    # back. Merge the file here with the same precedence (model credentials still reach the
    # child), scrub, and point the child at an empty ENV_FILE.
    env_file = os.environ.get("ENV_FILE")
    path = env_file or _find_dotenv()
    file_vars = {k: v for k, v in dotenv_values(path).items() if v is not None} if path else {}
    merged = {**os.environ, **file_vars} if env_file else {**file_vars, **os.environ}
    env = {
        k: v for k, v in merged.items() if not k.startswith(_SCRUBBED_PREFIXES) and k not in _SCRUBBED_NAMES
    }
    env["ENV_FILE"] = os.devnull
    if state_dir is not None:
        # Keep databases and logs of the child out of the source tree.
        (state_dir / "dbs").mkdir(parents=True, exist_ok=True)
        (state_dir / "logging").mkdir(parents=True, exist_ok=True)
        env["CUGA_DBS_DIR"] = str(state_dir / "dbs")
        env["CUGA_LOGGING_DIR"] = str(state_dir / "logging")
    env.update(extra or {})
    return env


def run_cuga_script(
    script: str | list[str], env: dict[str, str], *, timeout: float = 300
) -> subprocess.CompletedProcess:
    """Run ``scripts/<script>`` (or an explicit argv list) in a fresh interpreter from the repo root."""
    argv = [sys.executable, str(SCRIPTS_DIR / script)] if isinstance(script, str) else script
    return subprocess.run(argv, cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=timeout)


def provider_report(result: subprocess.CompletedProcess) -> dict[str, Any]:
    """The ``E2E_PROVIDER`` JSON line printed by ``scripts/_probe.print_report``."""
    for line in result.stdout.splitlines():
        if line.startswith("E2E_PROVIDER "):
            return json.loads(line.removeprefix("E2E_PROVIDER "))
    raise AssertionError(f"no E2E_PROVIDER line.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr[-4000:]}")


def describe(result: subprocess.CompletedProcess) -> str:
    return f"exit={result.returncode}\nstdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-8000:]}"
