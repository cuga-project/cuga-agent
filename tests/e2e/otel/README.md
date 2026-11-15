# Native OpenTelemetry e2e tests

Runs real CUGA processes (SDK init, server startup, e2b_sandbox import) against a real,
test-only OpenTelemetry Collector in Docker and checks what the collector received.

- `collector-config.yaml`: OTLP/HTTP receiver that requires a bearer token; `file` exporters
  write traces, metrics and logs as JSON lines.
- `collector.py`: start/stop the container, read spans and metrics (`OtelCollector.spans()`,
  `.metrics()`, `.mark()` / `.requests_since()`), and run child processes (`run_cuga_script`).
- `scripts/`: the child processes. `_probe.emit_probe()` emits one span (`e2e.probe`) and one
  counter (`e2e.probe.count`) through the global providers and force-flushes them.

Run: `uv run --frozen --no-sync pytest tests/e2e/otel -m e2e`. Needs Docker (skipped without it);
no model credentials. The tests are marked `e2e`; `tests/e2e/` is in no CI job, so they run
locally only. Override the image with `CUGA_E2E_OTEL_COLLECTOR_IMAGE`.
