"""The waiting spans and metrics are sent when the server stops, within a time limit."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from loguru import logger

from cuga.backend.observability.otel import bootstrap

pytestmark = pytest.mark.unit

# The real server, as `uvicorn cuga.backend.server.main:app` runs it. It stops itself with SIGTERM.
SERVER = """
import asyncio, os, signal, threading, time
import uvicorn
from opentelemetry import metrics, trace
from cuga.backend.server.main import app

# The start of the server has a pause of 3 s that the test does not need.
sleep = asyncio.sleep
asyncio.sleep = lambda seconds, *args: sleep(min(seconds, 0.05), *args)
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0))

def record_and_stop():
    while not server.started:
        time.sleep(0.05)
    trace.get_tracer("a-library").start_span("last.span").end()
    metrics.get_meter("a-library").create_counter("last.count").add(1)
    print("STOP", time.time(), flush=True)
    os.kill(os.getpid(), signal.SIGTERM)

threading.Thread(target=record_and_stop, daemon=True).start()
server.run()
"""


@pytest.fixture
def receiver():
    """A local OTLP endpoint: ``bodies`` by path; it answers only when ``answer`` is set."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.bodies.setdefault(self.path, []).append(body)
            self.server.answer.wait()
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.bodies, server.answer = {}, threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.answer.set()
    server.shutdown()
    server.server_close()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM handling")
@pytest.mark.parametrize("answers", [True, False], ids=["collector answers", "collector does not answer"])
def test_sigterm_sends_the_waiting_data(run_python, otel_on, tmp_path, receiver, answers):
    if answers:
        receiver.answer.set()
    result = run_python(
        SERVER,
        {
            **otel_on,
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.server_port}",
            "OTEL_EXPORTER_OTLP_TIMEOUT": "30",
            # Nothing is sent before the stop.
            "OTEL_BSP_SCHEDULE_DELAY": "600000",
            "OTEL_METRIC_EXPORT_INTERVAL": "600000",
            "CUGA_DBS_DIR": str(tmp_path),
            "CUGA_LOGGING_DIR": str(tmp_path),
            "CUGA_TEST_ENV": "true",  # opens no browser
            "DYNACONF_POLICY__ENABLED": "false",  # it would download an embedding model
            "DYNACONF_SERVER_PORTS__REGISTRY": "9",  # closed: do not read a registry that runs on this machine
        },
        exit_code=-15,
    )
    seconds = time.time() - float(result.stdout.split("STOP")[1].split()[0])
    assert any(b"last.span" in body for body in receiver.bodies["/v1/traces"])
    assert any(b"last.count" in body for body in receiver.bodies["/v1/metrics"])
    assert ("did not send all waiting data" in result.stderr) == (not answers)
    # Without the limit it would be 30 s. The limit itself is checked below: a slow CI machine adds to this time.
    assert seconds < 15, result.stderr


class Provider:
    def __init__(self, flush):
        self.force_flush = flush


async def test_flush_has_one_limit_for_all_and_does_not_block_the_loop(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(bootstrap, "_own_providers", [Provider(release.wait), Provider(release.wait)])
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    start = time.monotonic()
    try:
        await asyncio.wait_for(
            bootstrap.flush_otel(limit=0.3), timeout=10
        )  # without the limit it would never return
        seconds = time.monotonic() - start
    finally:
        ticker.cancel()
        release.set()
    assert 0.3 <= seconds < 1.3
    assert ticks > 10


async def test_a_failing_flush_does_not_stop_the_other_one(monkeypatch):
    flushed, messages = [], []

    def fail():
        raise RuntimeError("no")

    monkeypatch.setattr(bootstrap, "_own_providers", [Provider(fail), Provider(lambda: flushed.append(True))])
    handler = logger.add(lambda message: messages.append(message.record["message"]), level="WARNING")
    try:
        await bootstrap.flush_otel()
    finally:
        logger.remove(handler)
    assert flushed == [True]
    assert messages == ["Native OTel could not send the waiting data of Provider: no"]


@pytest.mark.parametrize("host", ["tracer", "meter"])
def test_only_the_providers_of_cuga_are_flushed(run_python, otel_on, host):
    run_python(
        f"host = {host!r}"
        + """
import asyncio
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from cuga.backend.observability.otel.bootstrap import flush_otel, init_otel

flushed = []
for kind, cls in {"tracer": TracerProvider, "meter": MeterProvider}.items():
    cls.force_flush = lambda self, *args, kind=kind: flushed.append(kind)
if host == "tracer":
    trace.set_tracer_provider(TracerProvider())
else:
    metrics.set_meter_provider(MeterProvider())

asyncio.run(flush_otel())
assert flushed == []  # not set up yet, as with tracing off
assert init_otel() is True
asyncio.run(flush_otel())
assert flushed == [{"tracer": "meter", "meter": "tracer"}[host]], flushed
""",
        otel_on,
    )
