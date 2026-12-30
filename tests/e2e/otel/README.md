# Native OpenTelemetry e2e tests

Real CUGA processes send to a real OpenTelemetry Collector in Docker; the tests check what it received.
They need Docker and all extras (one case runs an ACP agent), but no model keys: no test calls a model.

```bash
uv run --all-extras pytest tests/e2e/otel -m otel_collector
```

- When the collector cannot start (no Docker, no image, no answer), the tests that need it are skipped, with
  the reason. With `CI=true` they fail. CI job: `otel-collector`.
- `collector.py` starts one collector per session on a free port, with a random bearer token, and removes it
  at the end. The image is pinned there; `CUGA_E2E_OTEL_COLLECTOR_IMAGE` replaces it.
- If pytest is killed (SIGTERM, SIGKILL), the container stays. Remove it with
  `docker rm -f $(docker ps -q --filter name=cuga-e2e-otel)`.
- `conftest.py` builds the environment of each CUGA process: nothing from `.env` or from your observability
  settings, no browser, and all files in the directory of the test. One exception: the embedding model that
  CUGA downloads at startup goes to CUGA's normal cache (`FASTEMBED_CACHE_PATH`), so it is downloaded once.
- `scripts/` are the CUGA processes. `leaks.py` has one function for each way in which content reaches CUGA's
  tracer provider. To cover another way, add a function there and a line in `LEAKS` in `test_native_otel.py`.
