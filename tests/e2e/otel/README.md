# Native OpenTelemetry e2e tests

Real CUGA processes send to a real OpenTelemetry Collector in Docker; the tests check what it received.
They need Docker and all extras (one case runs an ACP agent). Only `test_real_model.py` calls a model.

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
- `trace_rules.py` has the rules for the trace of a turn, whatever the model answers. `test_real_model.py` applies
  them to an application and to a supervisor, with the model of the environment (`AGENT_SETTING_CONFIG` and its key).
  Without a key it is skipped. When the model or its provider fails twice, the message says so.
- `stability_traces.py` applies them to the stability tests (`src/system_tests/e2e`), in one job of that workflow.
  Its docstring shows how to run it locally. The traces stay in the temporary folder of the machine; CI uploads
  only a report without values.
- `scripts/` are the CUGA processes. `leaks.py` has one function for each way in which content reaches CUGA's
  tracer provider. To cover another way, add a function there and a line in `LEAKS` in `test_native_otel.py`.
