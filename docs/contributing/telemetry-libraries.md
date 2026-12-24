# Telemetry libraries

This file holds the detail for the rule "Libraries that send telemetry" in [AGENTS.md](../../AGENTS.md).

## Why

With `observability.tracing = "otel"`, CUGA sets the global tracer provider of the process. So the spans of every library in the process leave through CUGA's exporter, not only CUGA's own. A library can write prompts, answers, tool data, exception text, request headers or tokens on them.

`src/cuga/backend/observability/otel/export.py` removes the known attributes while `capture_message_content` is off. It knows names, not meanings: a new library, or a new attribute in a library that we know, passes until someone adds it.

Four principles:

1. CUGA does not change the code, the settings or the behavior of another library.
2. With `capture_message_content` off, private text must not leave through CUGA's exporter, also not on the spans of libraries. The accepted exceptions are the known gaps below.
3. With `capture_message_content` on, the spans of libraries leave as the library wrote them. CUGA is responsible for its own spans only.
4. The metrics of a library belong to the developer of the application. CUGA does not filter them.

## Checklist

Use it when you add or upgrade a library that contains OpenTelemetry code, or when `tests/unit/otel/test_reviewed_libraries.py` fails. That test finds only libraries that are not on the list: for an upgrade of a reviewed library, nothing but the leak cases tells you about a change.

1. **Read the library's code.** Search for `get_tracer`, `start_span`, `start_as_current_span`, `set_attribute`, `add_event`, `record_exception` and `set_status`. Does it write on the global provider? Which text does it write, also on spans that it did not create?
2. **Record a span** in the way CUGA or an application uses the library, with `SECRET` texts in the prompt, the answer, the arguments, the headers and an exception. Look at the original span: its name, attributes, events, links and status.
3. **Add a leak case.** Use `tests/e2e/otel/scripts/leaks.py` and `LEAKS` in `tests/e2e/otel/test_native_otel.py`, or `tests/unit/otel/test_export.py` when no other process is needed. The case must first prove that the original span holds the text, then that nothing arrives with capture off.
4. **If the text arrives,** add the attribute to the filter in `export.py` and to the lists in `test_export.py`. Do not change a setting of the library. If the text is in the name of a span, stop and ask: names always stay.
5. **Break it once.** Remove the attribute from the filter, see the case fail, and put it back.
6. **Add the package to `REVIEWED`** in `tests/unit/otel/test_reviewed_libraries.py`, with its cases and a reason.
7. If what leaves the process changed, update the comments above `tracing` in `src/cuga/settings.toml`.

### When no case is needed

Write the reason in `REVIEWED` and leave the cases empty when one of these is true:

- The library writes no spans, or only to a provider of its own.
- You read all its span code, and it writes only names, counts and IDs. If the library handles prompts or tool data, a case which proves that the original spans hold no text is better (see `test_acp_spans_hold_no_content`).
- It works only when the application starts it, and this page lists it as a known gap.

## Known gaps

These can send private text with capture off. We accept them; do not work around them in an unrelated change.

- **Library versions that CI has not tested.** CI tests the versions in `uv.lock`. `pyproject.toml` allows others, and a new version can write a new attribute.
- **Metrics of libraries.** They are not filtered. LiteLLM's metrics, when the application turns them on, hold response headers and can hold user data and tool data.
- **A tracer provider that the host application or a library set before CUGA.** CUGA uses it as it is and does not filter it. A warning in the log says so.
- **An application that starts OpenLit itself** next to `tracing = "otel"`. CUGA refuses its own `openlit` setting then, but it cannot see the application's call. The same holds for the `opentelemetry-instrumentation-*` packages.
- **Span names.** They always stay. When an application reads a resource through a mounted FastMCP server, the name is `delegate <address>`, with the full address of the resource.
- **`enduser.scope`.** FastMCP writes the OAuth scopes of the caller; they stay.
- **`gen_ai.request.stop_sequences`.** LiteLLM writes the stop sequences of a request when `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental` is set; they stay.
- **What the alarm does not see.** Dependency groups that CI does not install (`google-genai`, `sandbox`, `evolve-image`): for these it knows only the dependencies in `uv.lock`, not the code. It also does not see imports by name (`importlib.import_module`) and compiled code. And it cannot tell whether a review was really done.
