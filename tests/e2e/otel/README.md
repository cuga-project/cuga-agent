# Native OpenTelemetry e2e tests

Real CUGA processes send to a real OpenTelemetry Collector in Docker; the tests check what it received.
They need Docker, but no model keys: no test calls a model.

```bash
uv run pytest tests/e2e/otel -m otel_collector
```

- Without Docker, or when the image cannot be pulled, the tests that need the collector are skipped. With
  `CI=true` they fail. CI job: `otel-collector`.
- `collector.py` starts one collector per session on a free port, with a random bearer token, and removes it
  at the end. The image is pinned there; `CUGA_E2E_OTEL_COLLECTOR_IMAGE` replaces it.
- `conftest.py` builds the environment of each CUGA process: nothing from `.env` or from your observability
  settings, no browser, and all files in the directory of the test.
- `scripts/` are the CUGA processes. `leaks.py` has one function for each way in which content reaches CUGA's
  tracer provider. To cover another way, add a function there and a line in `LEAKS` in `test_native_otel.py`.
