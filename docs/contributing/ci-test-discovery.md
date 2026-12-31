# CI test discovery

This file holds the detail for the rule "CI discovers tests by directory" in [AGENTS.md](../../AGENTS.md). The rules are in `AGENTS.md`; this file lists which tests run in which job.

CI shards in `.github/workflows/tests.yml` (and the matching commands in `external-fork-tests.yml`) select **directories and markers**, not individual `test_*.py` files. A new test is in CI when its directory is one of the shard roots below; adding a file path to YAML is the wrong change.

## Which job runs a test

| New test lives in | CI job | Notes |
|---|---|---|
| `tests/unit/` or `tests/integration/` | `unit-b` | Whole tree except `tests/unit/otel/` is collected; excluded only by marker (`manual`, `pgvector`, `load`, `e2e`, `stability`) |
| `tests/unit/otel/` | `unit-otel` | The same markers as `unit-b`. A job of its own because it starts many processes and takes long |
| One of the 7 colocated dirs listed in the `unit-a` step | `unit-a` | **Not** a `src/**/tests/` glob — an explicit list, one pytest process per suite (singleton isolation) |
| `src/cuga/backend/cuga_graph/policy/tests/` | `policy-a` / `policy-b` | `test_e2e_*.py` vs the rest of that directory |
| `src/cuga/sdk_core/tests/` | `sdk` | CRUD, mocks, supervisor policy invoke tests, and a small live invoke smoke (`-m "not e2e"`). Live-LLM duplicates (summarization, extra invoke variants, JSON utterance matching) are `@pytest.mark.e2e` — same opt-out as `unit-b`. |
| `tests/system/` or `src/system_tests/load/tests/` | `extras` | |
| `@pytest.mark.load` mocked load | `load` | |
| `@pytest.mark.pgvector` | `pgvector-integration` | Needs the pgvector service job |
| `tests/e2e/otel/` with `@pytest.mark.otel_collector` | `otel-collector` | Starts a real OpenTelemetry Collector in Docker. Without Docker, the tests that need it are skipped locally and fail in CI. `test_real_model.py` calls the model of the workflow; without a key (forks) it is skipped |
| `@pytest.mark.stability` | stability workflow | Not the unit-tests aggregator. The Python 3.13 job turns tracing on and checks the traces of all turns in a step of its own (`tests/e2e/otel/stability_traces.py`) |

## Known gap: directories that run in no job

`unit-a`'s directory list does not cover every colocated suite. These directories currently run in **no** job:

- `backend/evolve/tests`
- `demo_tools/crm/tests`
- `tools_env/code_sandbox/tests`
- `cuga_lite/executors/filesystem/tests`
- `tests/e2e/`, except `tests/e2e/otel/`

Adding a test there means it runs locally but never in CI — extend the `unit-a` list (a directory, not a file) if you need coverage.
