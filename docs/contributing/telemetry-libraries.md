# Telemetry libraries

This file holds the detail for the rule "Libraries that send telemetry" in [AGENTS.md](../../AGENTS.md).

## Why

With `observability.tracing = "otel"`, CUGA sets the global tracer provider of the process. So the spans of every library in the process leave through CUGA's exporter, not only CUGA's own. A library can write prompts, answers, tool data, exception text, request headers or tokens on them.

`src/cuga/backend/observability/otel/export.py` filters spans while `capture_message_content` is off, in two ways:

- **FastMCP, the MCP SDK and the A2A SDK: an allowed list** (`_ALLOWED`). They write spans as soon as there is a provider, so nobody asked for these spans. Every attribute that is not on the list is held back, numbers too. Nobody is told about a new attribute: it stays missing until someone adds it. The list also covers spans that an application creates with FastMCP's `get_tracer` or A2A's `trace_function`, and what LiteLLM writes on the active FastMCP span when the application calls a model inside a FastMCP tool (model name, token counts, cost). To keep attributes, use a tracer of your own.
- **All other spans: a list of known attributes to remove.** It knows names, not meanings: a new library, or a new attribute in a library that we know, passes until someone adds it. Most of these libraries write spans only when the application turns them on. ACP and Evolve need no switch either, but they write only names, counts and IDs.

Four principles:

1. CUGA does not change the code, the settings or the behavior of another library.
2. With `capture_message_content` off, private text must not leave through CUGA's exporter, also not on the spans of libraries. The accepted exceptions are the known gaps below.
3. With `capture_message_content` on, the spans of libraries leave as the library wrote them. CUGA is responsible for its own spans only: it drops the content that a library adds to a span of CUGA, such as the response headers that LiteLLM writes on the active span.
4. The metrics of a library belong to the developer of the application. CUGA does not filter them.

## CUGA's own spans

All tracing logic is in `src/cuga/backend/observability/otel/`. Other code imports only `hooks.py` (and `init_otel` and `flush_otel` to start and stop) and holds at most a decorator, a `with` line, one call, or a one-line fact such as "this code failed". It never asks whether tracing is on, and nothing is patched. `tests/unit/otel/test_hooks.py` checks the imports.

- A new tool needs nothing: `counted_tool_call` records every tool.
- A new graph step gives no span until you list it in `_OPERATIONS` in `langchain_handler.py`. The rule for that is in [AGENTS.md](../../AGENTS.md#libraries-that-send-telemetry). Only a real run of an agent is an `invoke_agent` span.
- A new policy check: put `@checks_policies(...)` on the function, and make its decision with `decision_from_metadata`, which records it. Call `policy_failed(error)` where the function, or the code that it calls, catches an error: otherwise the trace says `no_match`.
- A new review, which judges what the agent did: `await review("name", call)`. Add its label and text to `_verdict` in `spans.py`, and the name and the labels to [the page for operators](../readme/opentelemetry.md#policies-reviews-and-hooks).
- A check always has a span. The exception is a check with `blocked_by_result=True`, for the guards of a tool: call `tool_has_guard()` where it knows that a guard applies, otherwise a guard that passes gives no span.
- A review has a span only when there is something to show. A span of CUGA inside it, such as a model call, is enough.
- A new lifecycle hook needs nothing: the registry records every hook.
- How a run or a call ended is `cuga.outcome`. An exception that is not an error has a class attribute `trace_outcome`, such as `"paused"` or `"blocked"`.
- The name, ID and version of a server agent are read in one place, `_identify` in `spans.py`. A turn of the server reaches it through `server_agent`, the supervisor of `/run` through `AgentRun.identify`.
- A new attribute with content (prompts, answers, tool data): add it to the content attributes in `export.py`, and write it only through the helpers in `spans.py`, which check `capture_message_content` and hide credentials.

## What to do

New library: the full checklist. Upgrade of a library in `REVIEWED`: run the leak cases and read the release notes for telemetry changes.

`tests/unit/otel/test_reviewed_libraries.py` finds a new library; it does not notice an upgrade. Run it with all extras, because a library in an extra that is not installed can pass:

```bash
uv run --all-extras pytest tests/unit/otel/test_reviewed_libraries.py
```

The leak cases (the second command needs Docker):

```bash
uv run --all-extras pytest tests/unit/otel/test_export.py
uv run --all-extras pytest tests/e2e/otel -m otel_collector
```

If the release notes name a new span or attribute, do the full checklist for it.

## Checklist for a new library

1. **Read the library's code.** Search for `get_tracer`, `start_span`, `start_as_current_span`, `set_attribute`, `add_event`, `record_exception` and `set_status`. Does it write on the global provider? Which text does it write, also on spans that it did not create?
2. **Record a span** in the way CUGA or an application uses the library, with `SECRET` texts in the prompt, the answer, the arguments, the headers and an exception. Look at the original span: its name, attributes, events, links and status.
3. **Add a leak case.** Use `tests/e2e/otel/scripts/leaks.py` and `LEAKS` in `tests/e2e/otel/test_native_otel.py`, or `tests/unit/otel/test_export.py` when no other process is needed. The case must first prove that the original span holds the text, then that nothing arrives with capture off.
4. **If the text arrives,** add the attribute to the filter in `export.py` and to the lists in `test_export.py`. If the library writes spans without a switch, ask whether it needs the allowed list. Do not change a setting of the library. If the text is in the name of a span, stop and ask: names always stay.
5. **Break it once.** Remove the attribute from the filter, see the case fail, and put it back.
6. **Add the package to `REVIEWED`** in `tests/unit/otel/test_reviewed_libraries.py`, with its cases and a reason.
7. If what leaves the process changed, update [the page for operators](../readme/opentelemetry.md).

### When no case is needed

Write the reason in `REVIEWED` and leave the cases empty when one of these is true:

- The library writes no spans, or only to a provider of its own.
- You read all its span code, and it writes only names, counts and IDs. If the library handles prompts or tool data, a case which proves that the original spans hold no text is better (see `test_acp_spans_hold_no_content`).
- It works only when the application starts it, and this page lists it as a known gap.

## Known gaps

These can send private text with capture off. We accept them; do not work around them in an unrelated change.

- **Library versions that CI has not tested.** CI tests the versions in `uv.lock`. `pyproject.toml` allows others, and a new version can write a new attribute. For FastMCP, MCP and A2A the allowed list holds a new attribute back, but a new tracer name gets only the general list (a2a-sdk 1.4.1 has an opt-in one, `a2a-python-sdk.otel`).
- **Metrics of libraries.** They are not filtered. LiteLLM's metrics, when the application turns them on, hold response headers and can hold user data and tool data.
- **A tracer provider that the host application or a library set before CUGA.** CUGA uses it as it is and does not filter it. A warning in the log says so.
- **An application that starts OpenLit itself** next to `tracing = "otel"`. CUGA refuses its own `openlit` setting then, but it cannot see the application's call. The same holds for the `opentelemetry-instrumentation-*` packages.
- **Span names.** They always stay. When an application reads a resource through a mounted FastMCP server, the name is `delegate <address>`, with the full address of the resource. This is for FastMCP to fix.
- **FastMCP attributes that stay:** `mcp.session.id`, and the `*_uri_template` attributes, which hold the pattern of an address (`users://{name}/file`), not a value. The names of tools and methods stay too, and the caller sends them.
- **`altk_evolve.auto`.** With `EVOLVE_AUTO_ENABLED` and Phoenix installed, it can register its own provider and start instrumentors that write prompts and answers. CUGA does not import it.
- **`gen_ai.request.stop_sequences`.** LiteLLM writes the stop sequences of a request when `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental` is set; they stay.
- **What the alarm does not see.** Dependency groups that CI does not install (`google-genai`, `sandbox`, `evolve-image`): for these it knows only the dependencies in `uv.lock`, not the code. The same holds for a package that is installed without a list of its files. It does not see `.pyx` and compiled code, files that do not parse, imports by name (`importlib.import_module`), some editable packages, and a library that sends telemetry only through another library. And it cannot tell whether a review was really done.
