"""A real OpenTelemetry Collector in Docker, and what it received."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

CONFIG_FILE = Path(__file__).resolve().parent / "collector-config.yaml"
IMAGE = os.environ.get(
    "CUGA_E2E_OTEL_COLLECTOR_IMAGE",
    "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.159.0"
    "@sha256:1f2c54a30e713fac6b3ae77a1ec84010c2007e29ced8ec666214fc2f6739c1cc",
)
PULLS = 3
SIGNALS = ("traces", "metrics", "logs")


class CollectorUnavailable(RuntimeError):
    """Docker or the image is not available, or the collector does not start or answer."""


def _docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def _ensure_image() -> None:
    if shutil.which("docker") is None:
        raise CollectorUnavailable("the docker command is not installed")
    if _docker("info").returncode:
        raise CollectorUnavailable("the Docker daemon does not answer")
    if _docker("image", "inspect", IMAGE).returncode:
        for attempt in range(PULLS):
            pull = _docker("pull", IMAGE, timeout=300)
            if not pull.returncode:
                return
            if attempt < PULLS - 1:
                time.sleep(5)  # the registry can fail for a moment
        raise CollectorUnavailable(f"docker pull {IMAGE} failed: {pull.stderr}")


class OtelCollector:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.token = uuid.uuid4().hex
        self.container = f"cuga-e2e-otel-{uuid.uuid4().hex[:8]}"
        self.endpoint = ""

    def start(self, *, timeout: float = 60) -> None:
        """Start the container and wait until it answers. Raises CollectorUnavailable, after a cleanup."""
        try:
            _ensure_image()
            self._start(timeout)
        except (subprocess.TimeoutExpired, CollectorUnavailable) as e:
            reason = str(e)
            try:
                self.stop()
            except subprocess.TimeoutExpired:
                reason += f"\nThe cleanup timed out too: the container {self.container} can still exist."
            raise CollectorUnavailable(reason) from e

    def _start(self, timeout: float) -> None:
        # Run as the test user, so that the output files are readable here.
        user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        started = _docker(
            "run", "-d", "--rm", "--name", self.container, *user,
            "-e", f"E2E_OTLP_TOKEN={self.token}",
            "-p", "127.0.0.1::4318",
            "-v", f"{self.out_dir}:/out",
            "-v", f"{CONFIG_FILE}:/etc/otelcol-contrib/config.yaml:ro",
            IMAGE,
        )  # fmt: skip
        if started.returncode:
            raise CollectorUnavailable(f"the collector did not start: {started.stderr}")
        if not self.wait_for(lambda: "Everything is ready" in self._logs(), timeout=timeout):
            raise CollectorUnavailable(f"the collector is not ready after {timeout} s:\n{self._logs()}")
        port = _docker("port", self.container, "4318/tcp")
        if port.returncode or not port.stdout.split():
            raise CollectorUnavailable(f"docker port gave no address: {port.stderr}\n{self._logs()}")
        self.endpoint = f"http://{port.stdout.split()[0]}"
        # Docker Desktop and Rancher Desktop forward the port a moment later.
        if self.wait_for(self.post_without_token, timeout=timeout) is None:
            raise CollectorUnavailable(f"no answer on {self.endpoint}:\n{self._logs()}")

    def post_without_token(self) -> int | None:
        """The HTTP status of an export request without the bearer token; None when nothing answers."""
        headers = {"Content-Type": "application/json"}
        request = urllib.request.Request(f"{self.endpoint}/v1/traces", data=b"{}", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as e:
            return e.code
        except OSError:
            return None

    def stop(self) -> None:
        if shutil.which("docker"):
            _docker("rm", "-f", self.container)

    def _logs(self) -> str:
        try:
            result = _docker("logs", self.container)
        except subprocess.TimeoutExpired:
            return "(docker logs timed out)"  # an error here would hide the reason that the caller reports
        return result.stdout + result.stderr

    def env(self) -> dict[str, str]:
        """The variables that point a process at this collector."""
        return {
            "OTEL_EXPORTER_OTLP_ENDPOINT": self.endpoint,
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{self.token}",
        }

    def requests(self, signal: str, service_name: str = "") -> list[str]:
        """The export requests received, as JSON text; only those of one service, if given."""
        path = self.out_dir / f"{signal}.jsonl"
        # The last line can still be incomplete.
        lines = path.read_text().split("\n")[:-1] if path.exists() else []
        return [line for line in lines if service_name in line]

    def count(self) -> dict[str, int]:
        return {signal: len(self.requests(signal)) for signal in SIGNALS}

    def spans(self, service_name: str) -> dict[str, dict[str, Any]]:
        """Span name -> the span in OTLP JSON, with the scope name and the resource attributes added."""
        found = {}
        for request in self.requests("traces", service_name):
            for resource in json.loads(request)["resourceSpans"]:
                for scope in resource["scopeSpans"]:
                    for span in scope["spans"]:
                        extra = {
                            "scope": scope.get("scope", {}).get("name", ""),
                            "resource": {a["key"]: a["value"] for a in resource["resource"]["attributes"]},
                        }
                        found[span["name"]] = {**span, **extra}
        return found

    @staticmethod
    def wait_for(condition: Callable[[], Any], *, timeout: float = 20) -> Any:
        """Poll until the condition is true; return its last value."""
        deadline = time.monotonic() + timeout
        while not (value := condition()) and time.monotonic() < deadline:
            time.sleep(0.2)
        return value

    @staticmethod
    def settle() -> None:
        """Give data that should not exist the time to be written (flush_interval is 200 ms)."""
        time.sleep(1.5)
