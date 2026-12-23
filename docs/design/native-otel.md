# Native OpenTelemetry for CUGA — Design

Status: proposal for team review (2026-12-20, updated 2026-12-23). Nothing in this document is merged yet.
Issue: [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), epic [#1188](https://github.com/cuga-project/cuga-agent/issues/1188)
Labels on #1189: `design-impact: high`, `design-review: needed`, areas configuration, dependencies,
llm-integrations, observability, tools-integrations
Scope: `src/cuga/backend/observability/`, `src/cuga/settings.toml`, `src/cuga/sdk.py`,
`src/cuga/backend/server/main.py`, `pyproject.toml`, and the instrumentation points listed per phase

## Summary

CUGA gets opt-in, vendor-neutral OpenTelemetry traces and metrics that follow the OpenTelemetry
Generative AI (GenAI) and MCP semantic conventions. Any OTLP backend can then show one run
end to end, and find all runs of a conversation. The work is delivered in 8 phases, one pull request
each. Because #1189 is rated high design impact, the team reviews this design before any phase merges.

## Context and goals

Today CUGA can trace only through OpenLit or Langfuse. Each has its own conventions and setup.
The goal is first-party telemetry that any OTLP backend understands, so that someone can follow one
run from the entry point through agents and sub-agents, graph nodes, model, tool and MCP
calls, guards, and errors.

In scope:

- Entry points: SDK, HTTP server, inbound A2A and ACP, and event-triggered runs
- Supervisor and sub-agents, and remote delegation with trace-context propagation
- Graph nodes, model calls with token usage, and tool calls
- MCP client and server calls, knowledge retrieval and embeddings, and Evolve memory
- Guards: policy decisions, tool approval and human-in-the-loop, verify and reflection, context
  summarization, `find_tools`, and the shell and filesystem guards
- GenAI and MCP metrics

Out of scope: dashboards, migrating Langfuse users, cost attributes, a custom A2A attribute set,
removing or replacing OpenLit or Langfuse, and audit logging for compliance (#254, #381).

Decided at the start: one instrumentation at a time; no message content by default; an optional
install extra; no new public API parameter; delivery in phases, each a reviewable pull request.

## How it fits together

One run (one user turn or one resume) becomes one trace, unless the caller supplies a parent. The
runs of a conversation share one `gen_ai.conversation.id`. The phase that adds each span is
on the right. Phase 1 adds no spans: it is the plumbing (settings, conflict check, providers, OTLP/HTTP
export) that every later span uses.

```text
HTTP SERVER  POST /stream  (reads an incoming traceparent)              Phase 4
└── invoke_agent CugaAgent  (gen_ai.conversation.id on every span)      Phase 4
    ├── cuga.node {name}  (one per LangGraph node)                      Phase 3
    │   ├── chat {model}  (model, tokens, finish reasons)               Phase 3
    │   ├── execute_tool {tool}  (one per call through the wrapper)     Phase 2
    │   │   └── tools/call {tool}  (MCP, registry process, FastMCP)     Phase 7
    │   ├── execute_tool spawn_agent  (sync spawn of an ad-hoc agent)   Phase 2
    │   │   ├── create_agent  (builds the agent; it has no name)        Phase 4
    │   │   └── invoke_agent  (runs it, same conv. id)                  Phase 4
    │   └── cuga.guard {kind}  (check, or grading step + evaluation)    Phase 5
    ├── invoke_agent {sub-agent}  (delegated, same conv. id)            Phase 4
    └── invoke_agent  CLIENT  (A2A or ACP hop, sends traceparent)       Phase 6
```

The example starts at the HTTP server. The root depends on the entry point:

| Entry point | First CUGA span | Parent |
|---|---|---|
| `POST /stream`, `POST /run`, inbound A2A | HTTP SERVER, with `invoke_agent` under it | Incoming `traceparent` header, if any |
| SDK run | `invoke_agent` INTERNAL | The host app's current span, if any |
| Inbound ACP over stdio | `invoke_agent` INTERNAL | `TRACEPARENT` in the environment or the prompt `_meta`, if any |

Each CUGA agent run is signalled by one `invoke_agent` INTERNAL span: the top-level CugaAgent, a
delegated sub-agent, and a spawned agent. A call to a remote agent (A2A, ACP) is an `invoke_agent`
CLIENT span.

A public `invoke` or `stream` call gives exactly one top-level `invoke_agent` span, also when
lifecycle hooks send the agent back to work (today each such attempt calls `invoke` again).
`init_otel()` runs and the conversation ID is set before this span opens. The span ends when a stream
is closed early or cancelled.

When CUGA itself decides to create an ad-hoc agent (the `spawn_agent` tool), a `create_agent` span
covers building it, before the `invoke_agent` span of its run. Agents that the developer or the
configuration defines up front, and remote agents, get no `create_agent` span. In a sync spawn both
spans are children of the `execute_tool spawn_agent` span. In an async spawn the tool returns at once
and a background task builds and runs the agent. Both spans then stay in the same trace, as children
of the `invoke_agent` span of the agent that called the tool, and carry a span link to the
`execute_tool spawn_agent` span. They can end after their parent span.

## Observability settings: today and proposed

The proposal adds settings and changes no existing key or default. Five rows below are marked as
changed. Two changes apply to every user: E2B tracing with Langfuse keys, and `OTEL_SERVICE_NAME`
from `.env`. Three apply only when native OTel is on: the OpenLit conflict, the Langfuse conflict,
and the resource attributes. "Today" is the code on `main` at 1a582e31.

| Setting or variable | Default | What it does today | Proposal |
|---|---|---|---|
| `[observability] openlit` | `false` | Turns on OpenLit auto-instrumentation and OTLP export. Needs `cuga[observability]` | Changed: cannot be combined with native OTel; that combination fails startup |
| `[observability] pricing_json` | `""` | Local OpenLit pricing file for air-gapped setups; empty = bundled file | Unchanged |
| `[observability] litellm_local_model_cost_map` | `true` | Use LiteLLM's bundled model cost map instead of fetching it | Unchanged |
| `[advanced_features] langfuse_tracing` | `false` | Langfuse tracing. Server: a LangChain callback handler. SDK (with the keys set): one trace per `invoke`/`stream` with a root observation, model generations, one observation per tool call and per lifecycle hook call, nested under the graph step (#1131, #1290); a call paused for a user interaction is marked paused, not failed (#1256); values cut at 20,000 characters | Changed: cannot be combined with native OTel; that combination fails startup |
| `[advanced_features] run_receipt` | `false` | Attaches a per-run token, cost and timing receipt to the SDK result | Unchanged |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` (or `LANGFUSE_BASE_URL`) | unset | Langfuse credentials | Behavior changed: today the E2B sandbox module (imported by the code sandbox) creates a Langfuse client and traces E2B calls whenever the keys exist, even with `langfuse_tracing = false`. Proposed: only when `langfuse_tracing = true` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Where OpenLit sends data | Unchanged; native OTel reads it too |
| `OTEL_SERVICE_NAME` | CUGA sets `cuga` when the process has none | Service name on OpenLit data. CUGA sets its default when `openlit_init` is imported, before `.env` loads, so a value in a `.env` that CUGA finds by search is ignored. It is written to the process environment, so any provider built later uses it, including the host app's. A file named by `ENV_FILE` is loaded with override and does apply | Behavior changed: a `.env` value is honored too; the default stays `cuga`. In native mode the new `service_name` setting wins |
| `OTEL_RESOURCE_ATTRIBUTES` | CUGA adds `agent.id=CugaAgent` and `service.version` at import; with OpenLit on, also `tenant.id` and `service.instance.id`, each only when set in `[service]` | Resource attributes on OpenLit data. They are written to the process environment, so any provider built later gets them, including the host app's | Behavior changed for apps that embed CUGA: in native mode CUGA no longer adds these. Unchanged in default and OpenLit modes |
| `EVOLVE_OTEL_ENABLED` | on | Read by the Evolve library, not by CUGA: Evolve's own telemetry export | Unchanged |
| `[observability.otel] enabled` | `false` | — | New: turns native OTel on |
| `[observability.otel] service_name` | `"cuga"` | — | New: service name on native OTel data |
| `[observability.otel] metrics` | `true` | — | New: record GenAI and MCP metrics |
| `[observability.otel] capture_message_content` | `false` | — | New: record prompts, outputs, tool arguments and results, exception messages |
| `[observability.otel] max_content_length` | `0` (unlimited) | — | New: cut each recorded value to this length |
| `cuga[otel]` install extra | not installed | — | New: OpenTelemetry SDK and OTLP/HTTP exporter |

## Configuration contract

The new public contract is one settings block with five keys, all off or neutral by default.
Once released, these keys must stay supported. This is why #1189 is rated high design impact.

```toml
[observability.otel]
enabled = false                  # DYNACONF_OBSERVABILITY__OTEL__ENABLED
service_name = "cuga"            # resource service.name; wins over OTEL_SERVICE_NAME
metrics = true                   # gen_ai.* and mcp.* metrics
capture_message_content = false  # prompts, outputs, tool args/results, exception text
max_content_length = 0           # 0 = unlimited (default); 1-255 raised to 256 with a warning;
                                 # negative or not an integer = unlimited, with a warning
```

Configuration rule: when a CUGA setting exists, it is the only control, apart from the usual
`DYNACONF_…` overrides that work for every setting. There is no CUGA-specific environment variable,
and the standard `OTEL_INSTRUMENTATION_GENAI_*` content variable is not read.

Standard OpenTelemetry variables are read where CUGA has no setting of its own:

| Variable | What it does in CUGA |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` and the per-signal endpoints | Where traces and metrics go |
| `OTEL_EXPORTER_OTLP_HEADERS` | Auth headers, for example a bearer token |
| `OTEL_EXPORTER_OTLP_PROTOCOL` and per-signal variants | Only `http/protobuf`. Any other value logs a warning, only when CUGA creates its own exporter. The per-signal value wins |
| `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG` | Sampling, applied by the OTel SDK when CUGA creates the provider |
| `OTEL_SDK_DISABLED` | Turns native OTel off |
| `OTEL_RESOURCE_ATTRIBUTES` | Extra resource attributes |
| `OTEL_SERVICE_NAME` | Native mode: the `service_name` setting wins. Default and OpenLit modes: sets the service name; `cuga` when unset |

One instrumentation at a time. Native OTel cannot be combined with `[observability] openlit = true`
or `[advanced_features] langfuse_tracing = true`. A conflict raises `ObservabilityConfigError`, which
names every conflict and the override that fixes it:

- SDK: the explicit `init_otel()` and `init_openlit()` calls raise it. The automatic call at import
  of the OpenLit module only logs it, so `import cuga` never crashes.
- CUGA server: importing `cuga/backend/server/main.py` checks for the conflict and raises, before
  uvicorn runs the lifespan, so the process exits with code 1. Inside the lifespan it would be
  uvicorn's own code, 3. The check reads only settings, imports no OTel SDK, and never calls
  `sys.exit`, because the SDK also imports this module. The registry gets the same check in Phase 7.
- An SDK-only host is not affected: `CugaAgent` and `CugaSupervisor` runs raise the same conflict
  earlier, in their own check.
- With `--workers` or `--reload`, only the child process exits and the parent keeps running; with
  `--workers`, uvicorn restarts the child again and again. `cuga start` reports the failure only when
  its wait for the server times out.
- `cuga-acp` logs only the exception type today, so Phase 6 adds an explicit, safe conflict message.

Python API: no change. Internally, `init_otel()` sets up the providers. It runs in each process that
produces spans:

| Process | Where `init_otel()` runs | Phase |
|---|---|---|
| SDK | `CugaAgent` initialize, invoke and stream, and `CugaSupervisor` invoke. In the public invoke and stream calls it runs first, before the top-level span opens. `init_openlit()` runs later, in the inner call | 1 |
| CUGA server | Conflict check at import; `init_otel()` in the lifespan | 1 |
| Evaluation script (`src/cuga/evaluation/evaluate_cuga.py`), which runs an agent through `AgentRunner` | At startup | 4 |
| ACP over stdio (`cuga-acp`) | Startup | 6 |
| Tool registry server | Conflict check at import; `init_otel()` in the lifespan | 7 |
| CUGA's own MCP servers: knowledge and `server/mcp_servers/cuga.py` | Startup of the process | 7 |

The `cuga` CLI itself needs no call: `cuga start` and `cuga evaluate` launch the servers and the
evaluation script as child processes, and each child makes its own call.

Later phases use a small facade that imports only the standard library. The OpenTelemetry SDK and
exporter are imported only inside `init_otel()`, so `import cuga` stays fast (AGENTS.md lazy-import
rules). Phase 1 adds this rule to AGENTS.md.

## Key decisions

Each row is a decision the product manager made or approved, with its reason and the alternative
that was rejected. These are the points to challenge in the review.

| Decision | Why | Rejected alternative |
|---|---|---|
| Native OTel is exclusive with OpenLit and with Langfuse tracing; the conflict fails startup | Two instrumentations produce duplicate spans and compete for the global tracer provider. Langfuse 4.x is itself OTel-based and exports every span with a `gen_ai.*` attribute | Letting Langfuse run alongside through a private, non-global provider: the architect found it feasible, and the product manager chose exclusivity. A Dynaconf settings validator was also rejected, because CUGA's validators only log (`config.py`) |
| Reuse a tracer or meter provider that the host app already set; otherwise create one and make it global | CUGA's spans join the host app's trace. FastMCP's own MCP spans and context propagation need the global provider | A private provider that is never global |
| Content capture off by default; errors record only the exception type | Prompts, tool data and exception messages can hold personal data. The GenAI conventions make content opt-in | Recording messages and stack traces by default |
| `max_content_length` is unlimited by default; a limit below 256 is raised to 256 | The product manager: "the default should be unlimited". OpenLit uses the same convention (0 = unlimited), and the OTel SDK attribute limit is unlimited by default | A fixed default limit; rejecting bad values instead of falling back |
| Content is controlled only by the CUGA setting | One control per behavior, so it cannot be configured in two places | Also honoring the standard variable (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT` in v0.1.0) |
| Only `http/protobuf` export | No new dependency; CUGA does not support gRPC today, so the instrumentation does not either | Adding the gRPC exporter and `grpcio` |
| Exactly one `execute_tool` span per tool call that passes the shared tool wrapper; tools may add child spans | MCP, OpenAPI, LangChain, Python, filesystem and shell tools get the same span without per-tool work. Some paths do not pass the wrapper (see "Tool wrapper coverage") | LangChain `on_tool_start` spans, which miss CodeAct tools and duplicate others. Exception: the registry also emits its own span; a duplicate in local mode is accepted |
| A tool result of the form `{"error": ...}` marks the span ERROR, `error.type = tool_error`. A text result of `spawn_agent` or `get_agent_result` that starts with `[SpawnError]` (`tool_error`) or `[SpawnTimeout]` (`timeout`) also marks that call's `execute_tool` span as ERROR (Phase 4). A `create_agent` or `invoke_agent` span that fails is marked ERROR itself. In an async spawn, the `execute_tool spawn_agent` span has already ended and stays without error | Tools in CUGA often report failure in their result instead of raising | Treating only raised exceptions as errors |
| The root span is HTTP SERVER with `invoke_agent` under it for HTTP entry points, and `invoke_agent` for SDK runs and ACP over stdio; sub-agents keep the parent's `gen_ai.conversation.id`, their own thread goes in `cuga.thread.id` | One conversation stays one searchable ID across agents | A new conversation ID per sub-agent |
| A2A and ACP use the standard client `invoke_agent` span and W3C trace context; ACP propagates through both the child's environment and the prompt `_meta` | Standard conventions only, no custom A2A attributes. The A2A conventions in v0.1.0 are open question 4 | A `cuga.a2a.*` attribute set |
| `cuga.agent.version` (CUGA's own version) only on the `invoke_agent` span of the top-level CUGA agent run, also when another process calls CUGA over A2A or ACP; delegated and spawned sub-agents carry no version. `gen_ai.agent.version` only on the CLIENT `invoke_agent` span, when the remote agent's version is known | v0.1.0 removed `gen_ai.agent.version` from the internal span ([#322](https://github.com/open-telemetry/semantic-conventions-genai/pull/322)) | `gen_ai.agent.version` on internal spans; a version on every sub-agent |
| `create_agent` is emitted when CUGA creates an ad-hoc agent, as an INTERNAL span with `gen_ai.provider.name = cuga`, a documented custom value | The trace shows when CUGA itself decided to create an agent. INTERNAL, because CUGA creates the agent in its own process. This departs from v0.1.0, which says the kind SHOULD be CLIENT and the span is usually for remote agent services | Not emitting it; CLIENT kind |
| Evaluation results are always on the span, and also a log record | They must be visible in the span view, not only in logs | Only the standard log record |
| Names an application invents use the `cuga.` prefix (`cuga.node`, `cuga.guard`, `cuga.find_tools`) | OpenTelemetry reserves `gen_ai.*` for the spec and asks that application names carry the application's own prefix, so they never collide with a later standard name | Inventing a `gen_ai.guard` name, which the spec may later define differently |
| Span and attribute names are CUGA's own string constants in one module, pinned to one GenAI release | Every GenAI name in the `opentelemetry-semantic-conventions` package is still Development and lives only in the private `_incubating` module, which can rename or remove names in any release. The package also trails the spec. Own constants add no dependency, make a rename a one-line change, and let tests check every name against the pin | Importing names from `opentelemetry.semconv._incubating` |
| A CI job runs end-to-end tests against a real OpenTelemetry Collector in Docker, and fails in CI when the collector cannot start | The product manager wants every check that can feasibly run in CI | Running the collector tests only locally |

## Semantic conventions version

Decision (2026-12-20): pin to the GenAI semantic conventions release
[v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0)
(released 2026-11-21, built on core semantic conventions v1.45.0). The GenAI and MCP conventions
moved out of the core repository into `open-telemetry/semantic-conventions-genai`, so core v1.45.0
alone (the pin in the #1189 text) is no longer a clear reference.

- One constant in the names module holds the pinned version. Tests check every span, attribute,
  event and metric name against it.
- A monthly check looks for new GenAI release tags and for the status of the guardrail proposal
  (#427 below). It is a scheduled Claude Code cloud routine, outside the 8 phases, that reports and
  changes nothing. Owner: Erez Bilgory, who decides on each report whether to open an upgrade pull
  request. The product manager accepted the pin on the condition that revisiting it is easy; this
  check is that mechanism.

### Spec watch list

Changes already queued on the GenAI repository `main` (fragments in
[`changelog.d`](https://github.com/open-telemetry/semantic-conventions-genai/tree/main/changelog.d)),
not in v0.1.0. The table is a selection as of 2026-12-23: the changes that affect this design. Each
one needs a decision when CUGA moves the pin. The last row is an open issue, not a queued change.

| Fragment or issue | Change | Affects in CUGA |
|---|---|---|
| 676 (breaking) | `gen_ai.tool.call.result` becomes an object with `value` and `parts` | Tool result capture on `execute_tool` |
| 776 (breaking) | The inference span must be CLIENT; INTERNAL is no longer allowed | `chat` spans (already planned as CLIENT) |
| 783 (breaking) | The memory span must be CLIENT | Evolve memory spans (already planned as CLIENT) |
| 707 (bug fix) | `gen_ai.provider.name` on the CLIENT `invoke_agent` span is required only under a condition, so a remote agent with an unknown provider can omit it | Outbound A2A and ACP spans in Phase 6 |
| 759 (breaking) | MCP spans and metrics set `error.type = _OTHER` when `CallToolResult.isError` is true | MCP spans and metrics in Phase 7 |
| 655 (breaking) | New duration histogram bucket boundaries | All duration metrics |
| 678 (breaking) | Finish reason `interrupted` instead of `error` when the caller closes a stream early | Finish reasons on `chat` spans |
| 769 (breaking) | Message parts and tool definitions that the conventions do not document get `type = _OTHER`, with the provider's type in `type_original` | Content capture serialization |
| `+remove-internal-agent-request-params` (breaking) | Model request parameters are removed from the internal `invoke_agent` span; `gen_ai.request.model` stays | `invoke_agent` spans: do not add these attributes |
| 771 (breaking) | Omit properties with no value instead of setting them to null | Content capture serialization |
| `+.breaking.2` (breaking) | Tool definitions (`gen_ai.tool.definitions`) fall under the shared content-capture configuration | `capture_message_content` scope |
| Issue [#33](https://github.com/open-telemetry/semantic-conventions-genai/issues/33) (open) | Spans for evaluation results in addition to events. v0.1.0 has only the event, no evaluation span | `cuga.guard` spans of grading steps |

Fragments 745 and 779 change only the buckets of the `invoke_agent` duration metrics, which are not
emitted (see below).

Also watched:

- [semantic-conventions-genai#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)
  (open): a guardrail client span and a `gen_ai.guardrail.result` event. See "Guards and reflection".
- The Python logs API still lives in the private module `opentelemetry._logs`. A rename to a public
  module changes one function (see "Errors and tool exceptions").

## Telemetry: spans and metrics

Spans use the GenAI conventions where they exist and a small `cuga.*` set where they do not
(nodes, guards, sandbox). Every span carries `gen_ai.conversation.id`; where the spec does not list it
for a span (for example `retrieval`), adding it is CUGA's choice.

Every tool, node and agent span is opened before the work starts and is the current OpenTelemetry
span while it runs. Node spans wrap the node function; they are not created from LangChain callbacks,
whose context is not visible in the node's code. A `chat` span takes the current OpenTelemetry span as
parent, not the LangChain parent run, so a model call inside a tool nests under it. #1290 fixed this
same nesting problem in the Langfuse tracing.

| Span | Kind | Covers | Main attributes | Phase |
|---|---|---|---|---|
| `execute_tool {tool}` | INTERNAL | Every tool call that passes the shared wrapper (see "Tool wrapper coverage") | `gen_ai.tool.name`, `gen_ai.tool.type` (function, extension, datastore), call ID; arguments and result only with capture on; `gen_ai.transfer.*` for delegation, `gen_ai.skill.name` for skills (a skill-loading tool's span is named `execute_tool {tool} {skill}`). For command tools such as `run_command`, the Phase 2 plan decides on the v0.1.0 command refinement (`execute_tool {tool} {executable}`, `process.exit.code`) | 2 |
| sandbox span | INTERNAL | Each CodeAct sandbox run; tool calls made inside the kernel nest under it | Name fixed in the Phase 2 plan | 2 |
| `chat {model}` | CLIENT | Every model call, through a global LangChain hook | Provider, request and response model, finish reasons, input, output, cache-read, cache-write and reasoning tokens; `gen_ai.prompt.name` for named templates | 3 |
| `cuga.node {name}` | INTERNAL | LangGraph nodes | Node name | 3 |
| HTTP SERVER | SERVER | `POST /stream`, `/run` and inbound A2A | Method and route only | 4 |
| `invoke_agent {name}` | INTERNAL | Every CUGA agent run: CugaAgent, supervisor, delegated and spawned sub-agents | `gen_ai.agent.name` ("CugaAgent" or the roster key; left out for a spawned agent, whose span is plain `invoke_agent`), `cuga.thread.id`; `cuga.agent.version` on the top-level run only | 4 |
| `create_agent` | INTERNAL | Building an ad-hoc agent for `spawn_agent` | `gen_ai.operation.name`, `gen_ai.provider.name` (`cuga`), `gen_ai.request.model` if available; instructions only with capture on. No `gen_ai.agent.name`: `spawn_agent` gives the agent no name today, and v0.1.0 says to leave it out then. If a real name is available later, it is added to both spans and their names | 4 |
| `plan {agent}` | INTERNAL | The browser planner node only | Agent name | 4 |
| `cuga.guard {kind}` | INTERNAL | Blocking or allowing checks, and grading steps (see below) | Checks: kind, outcome, policy ID and name, and the #427-style fields below; reasoning only with capture on. Grading steps: kind and `gen_ai.evaluation.*` | 5 |
| `cuga.find_tools` | INTERNAL | Tool selection | Result count | 5 |
| `invoke_agent {name}` | CLIENT | Outbound A2A and ACP | `gen_ai.agent.name`; `gen_ai.agent.version` when the remote agent's version is known; `gen_ai.provider.name` (see below). The call carries the injected `traceparent` | 6 |
| `tools/call {tool}` | CLIENT and SERVER | MCP calls in the registry and CUGA's own MCP servers | `mcp.method.name`, `mcp.session.id`, `mcp.protocol.version`; FastMCP emits these itself | 7 |
| `embeddings {model}` | CLIENT | Knowledge base embedding calls | Provider, request model, input tokens | 8 |
| `retrieval` | INTERNAL | Knowledge base search | `gen_ai.retrieval.top_k`; query text and documents only with capture on | 8 |
| `search_memory`, `create_memory`, `update_memory`, `upsert_memory`, `delete_memory` | CLIENT | Evolve memory calls. `store_user_facts` maps to `upsert_memory`; the Phase 8 plan maps the others. Evolve runs as a separate service, and v0.1.0 recommends CLIENT for that | `gen_ai.memory.*`; query text and records only with capture on | 8 |

v0.1.0 requires `gen_ai.provider.name` on the CLIENT `invoke_agent` span but defines no value for a
generic A2A or ACP agent. The Phase 6 plan chooses a documented custom value, never CUGA's own model
provider.

Metrics (when `metrics = true`), all with the buckets the pinned spec defines:

| Metric | Covers |
|---|---|
| `gen_ai.client.inference.duration` | Model calls |
| `gen_ai.client.inference.operation.input_tokens`, `gen_ai.client.inference.operation.output_tokens` | Tokens per model call (histograms) |
| `gen_ai.client.inference.usage.*` (`input_tokens`, `output_tokens`, `cache_read.input_tokens`, `cache_write.input_tokens`, `reasoning.output_tokens`) | Tokens used (counters); cache and reasoning are subsets of input and output |
| `gen_ai.client.embeddings.duration`, `gen_ai.client.embeddings.operation.input_tokens` | Embedding calls |
| `gen_ai.execute_tool.duration` | Tool calls |
| `mcp.client.operation.duration`, `mcp.client.session.duration` | MCP calls in the registry |

Not emitted: `invoke_workflow` (the spec says not to report a runner internal to an agent), and the
metrics `gen_ai.invoke_agent.duration`, `gen_ai.client.invoke_agent.duration` and
`gen_ai.retrieval.duration`. Any other v0.1.0 metric that is not in the table is also not
planned.

Token rules, for spans and metrics:

- `gen_ai.usage.input_tokens` is the total and includes cache-read and cache-write tokens; output
  tokens include reasoning tokens. Cache and reasoning values are subsets and are never added to the
  totals.
- When a provider reports cache tokens separately from input, CUGA adds them once. When its input
  already includes them, or LangChain has already normalized the usage, it does not.
- `gen_ai.response.model` comes from the response and is omitted when absent, never copied from the
  request.

The events concierge (a routing-decision span, meta-tools through the tool wrapper, and
event-triggered runs as roots) is agreed in principle; its phase is not set yet.

### Guards and reflection

Decision (2026-12-20). The GenAI spec has no guardrail convention, neither in v0.1.0 nor on `main`.
The open proposal [#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)
adds a `gen_ai.apply_guardrail.client` span for remote guardrail services and a
`gen_ai.guardrail.result` event for services or dedicated in-process guardrail APIs. Generic hooks
and middleware are out of its scope (tracked in
[#320](https://github.com/open-telemetry/semantic-conventions-genai/issues/320)).

CUGA splits its checks into two groups:

1. Blocking or allowing checks: terms-of-use checks, intent guards, policies, and stopping a
   forbidden action. Each gets a `cuga.guard` span. Its attributes mirror #427: policy
   ID, source (input or output), result type and value. If #427 merges, CUGA can switch to
   `gen_ai.guardrail.result` with a small change.
2. Grading steps: reflection or verify steps that judge whether an answer is correct or complete.
   Each also gets a `cuga.guard` span, and the result is always on that span as attributes:
   `gen_ai.evaluation.name`, `gen_ai.evaluation.score.label`, `gen_ai.evaluation.score.value`, and
   `gen_ai.evaluation.explanation` only with content capture on. The standard defines these
   attributes on an event; putting them on a span is CUGA's choice.

For each grading step CUGA also writes the standard `gen_ai.evaluation.result` log record, through the
same function as the tool exception record (see "Errors and tool exceptions"), so it is dropped when
the host has no OTel logging. As the spec asks, the record is parented to the span of the evaluated
operation when that context is available; otherwise it carries `gen_ai.response.id` when known.

LLM calls, sub-agents and tools inside a check get their normal spans (`chat`, `invoke_agent`,
`execute_tool`). When planning Phase 5, the architect classifies each CUGA node into one of the
two groups, including the other checks in scope (tool approval and human-in-the-loop waits,
context summarization, NL auto-continue classification, and the filesystem and shell guards).

### Tool wrapper coverage

Phase 2 reuses the existing wrapper `counted_tool_call` (`cuga_lite/tracking/tracker.py`) instead of
adding a second one. It sits where the agent's tools are handed to the code executor and to function
calling. A call refused before it starts, for example by a call budget, gets no `execute_tool` span.

Four paths do not pass this wrapper. The Phase 2 plan covers each one or lists it as a known limit:

- Filesystem and shell tools that run inside a remote kernel (execd). They only charge the call budget
  through `counted_tool_call`; that charge is not a tool call and must not get a span of its own.
- Tools called from an E2B sandbox.
- Tools that a ToolGuard check calls.
- The chat agent's own tools.

### Errors and tool exceptions

Every failed span: ERROR status and `error.type`. The exception message and stack trace are recorded
only with content capture on, so CUGA does not use the SDK's `record_exception()` as is, because it
always records both. Cancellation, ACP permission pauses and tools paused for a user interaction are
not errors.

Decision for tool exceptions (2026-12-20): both signals.

- The `execute_tool` span always gets ERROR status, `error.type` and the classic `exception` span
  event (type always; message and stack trace only with capture on).
- CUGA also writes the `gen_ai.execute_tool.exception` log record (severity WARN, number 13).

Both log records, this one and `gen_ai.evaluation.result`, go through the global OpenTelemetry logs
API. CUGA builds no log pipeline: if the host application configured OTel logging, the records flow
through it; otherwise the API drops them. CUGA's own log export pipeline is a possible later phase,
not scheduled. The logs API call is isolated in one function, because the Python logs API still lives
in `opentelemetry._logs`.

Reason for both signals: core semantic conventions v1.45.0 (the version v0.1.0 builds on) already
deprecate exceptions as span events in favor of log records, but some trace backends may not accept
OTel logs. This departs on purpose from the core
[recording errors](https://github.com/open-telemetry/semantic-conventions/blob/v1.45.0/docs/general/recording-errors.md)
page, which does not recommend recording the same exception more than once. The transition variable
`OTEL_SEMCONV_EXCEPTION_SIGNAL_OPT_IN` is not read: CUGA always emits both.

Out of scope for now, with no decision: the other v0.1.0 exception events, such as
`gen_ai.client.inference.exception` and `gen_ai.invoke_agent.exception`.

### Tools paused for a user interaction

Proposed, see open question 5. A tool that pauses the run for a user interaction (#1256) is not an
error:

- Its one `execute_tool` span ends at the pause with unset status and `cuga.tool.paused = true`,
  `cuga.interaction.id` and `cuga.interaction.kind`; no result is recorded. Today the ID is created
  only after the tool call has ended, so Phase 2 has to create it before the span ends.
- The pause is raised as an internal exception (`BlockPause`). It gives no `exception` event and no
  exception log record.
- The wait has no span, because it can last for hours and outlive the process.
- The resume is a new run with its own `invoke_agent` span, the same `gen_ai.conversation.id` and
  `cuga.interaction.id`, and `cuga.interaction.status` (resolved, cancelled or expired). The tool is
  not called again, so there is no second `execute_tool` span.
- A user interaction is not a check, so it gets no `cuga.guard` span.

## Dependencies

Phase 1 adds an optional `cuga[otel]` extra with `opentelemetry-sdk` and
`opentelemetry-exporter-otlp-proto-http`. Both are already in `uv.lock` today as transitive
dependencies (through `langfuse`, `openlit` and others); the extra makes them direct for users who
opt in. `opentelemetry-api` is already a direct dependency with a security floor.

Every new dependency must pass the license policy in [AGENTS.md](../../AGENTS.md)
([`.github/licenses/policy.json`](../../.github/licenses/policy.json), see
[License CI](../contributing/license-ci.md)). The table uses the versions locked in `uv.lock` and the
license in their PyPI metadata, checked on 2026-12-23:

| Package | Locked version | License | Approved |
|---|---|---|---|
| `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`, `opentelemetry-exporter-otlp-proto-common`, `opentelemetry-proto` | 1.45.2 | Apache-2.0 | yes |
| `opentelemetry-semantic-conventions`, `opentelemetry-exporter-http-transport`, `opentelemetry-exporter-otlp-common` | 0.66b2 | Apache-2.0 | yes |
| `googleapis-common-protos` | 1.74.0 | Apache-2.0 | yes |
| `protobuf` | 6.33.6 | BSD-3-Clause | yes |
| `requests` | 2.34.2 | Apache-2.0 | yes |
| `typing-extensions` | 4.16.0 | PSF-2.0 | yes |

`requests` also pulls in `certifi`, `charset-normalizer`, `idna` and `urllib3`, which CUGA's core
dependencies already install. `certifi` is MPL-2.0, which is not in `approved_expressions`, but it is
already a direct CUGA dependency, so the extra does not add it. The `Licenses` workflow checks the
locked versions in CI.

## Delivery plan

Eight pull requests, about 2,300 non-test lines in total, merged in order. All phases are
proposals. Each phase gets its own detailed plan before work starts, and each is verified with
unit tests and with observed behavior against a real collector. Unit tests go in `tests/unit/otel/`
with `@pytest.mark.unit` (CI job `unit-b`). An author may have at most 5 open pull requests, drafts
included (AGENTS.md), so one author cannot have all 8 phases open at once.

| Phase | Scope | Size (non-test lines) | Gate before merge |
|---|---|---|---|
| 1 | Foundation: settings, mode and conflict error, provider setup, content policy, name constants with the pinned version, facade, OpenLit gate, E2B Langfuse fix, `cuga[otel]` extra, collector CI job, AGENTS.md notes | ~600 (code, settings, docs, CI job) | Nothing exported by default; conflicts fail startup; a span and a metric reach a real collector; no content or exception message leaks with capture off; the E2B Langfuse change and the service-name change are tested |
| 2 | Tools: `execute_tool` span in the existing tool wrapper, sandbox span, in-kernel tool callback, tool exception log record | ~260 | Exactly one span per call for each tool source that passes the wrapper; the four other paths are covered or listed as known limits; a refused call gives no span; a tool call inside a tool nests under it; raising and `{"error"}` tools give ERROR; a paused tool gives one span without ERROR; no content unless capture on |
| 3 | Model calls and graph nodes, token metrics | ~300 | `chat` spans with tokens, one test per usage style (cache separate from input, cache included, normalized by LangChain); tool and `chat` spans nest under their node span, and a `chat` span inside a tool nests under the tool |
| 4 | Agents and entry points: SERVER root, `invoke_agent`, `create_agent` for ad-hoc agents, conversation ID, delegation and spawn nesting, `plan`, human-in-the-loop, evaluation script setup | ~260 | One trace per run and one conversation ID across the runs of a scripted conversation; one top-level `invoke_agent` span with lifecycle hooks and with a stream closed early; a resume after a paused tool carries the interaction ID and status, with no second `execute_tool` span; async context kept; a successful spawn, sync or async, gives one `create_agent` and one `invoke_agent` span in the run's trace; agents defined up front give no `create_agent`; a failed or timed-out spawn gives ERROR on the tool call that returns the failure |
| 5 | Guards, evaluation results of grading steps (span attributes and log record), and `find_tools` | ~200 | Guard spans with outcome; evaluation results visible on the span without OTel logging; each node classified as guard or grading step |
| 6 | Outbound and inbound A2A and ACP, propagation, ACP stdio setup | ~220 | The trace ID survives a hop |
| 7 | Registry and MCP client and server spans, MCP metrics | ~220 | Agent, registry and MCP server spans in one trace |
| 8 | Knowledge retrieval and embeddings, Evolve memory spans (CLIENT), docs | ~220 | Retrieval and memory spans |

Sizes were estimated before the 2026-12-20 decisions; Phases 2, 4 and 5 may grow a little.

## Feedback on #1189 and changes since the issue

The issue has a review from CodeRabbit, which called the plan sound and asked for three refinements,
and a comment from roy-tong (2026-12-13):

| Feedback | Where the design stands |
|---|---|
| roy-tong: record the resolved response model, and keep provider cache attributes separate so they never blend into wrong spend numbers | Adopted: `gen_ai.response.model` comes only from the response, and cache tokens are separate subsets of input (see the token rules in "Telemetry: spans and metrics") |
| CodeRabbit: pin the right conventions: GenAI and MCP now live in a separate repository, so core v1.45.0 alone is not a clear pin | Decided: pin GenAI v0.1.0 with a monthly check (see "Semantic conventions version") |
| CodeRabbit: define who owns the tracer and meter providers, including shutdown | Decided. If the host app set a provider, CUGA uses it, adds no exporters and leaves shutdown to the host. Otherwise CUGA creates both, makes them global, and the OTel SDK flushes and shuts them down at process exit |
| CodeRabbit: test end to end: async context, no duplicate spans, no content or exception-message leaks with capture off | No leaks with capture off is a Phase 1 gate against a real collector. Duplicate spans and async context are gates of Phases 2 and 4 |

Where the design now differs from the #1189 text (the issue description is updated after the review):

- Pin: GenAI v0.1.0 instead of core v1.45.0.
- Content length: the issue says each value is truncated to `max_content_length`. The decision is
  unlimited by default (`0`), with a 256-character minimum when a limit is set.
- Protocol: export is `http/protobuf` only. Other protocols log a warning.
- Service name: `OTEL_SERVICE_NAME` is honored in default and OpenLit modes; in native mode the
  CUGA setting wins.
- Registry tool spans: the issue assumes one span per tool call. For registry tools in local mode,
  a duplicate `execute_tool` span is accepted.
- Metric names: the issue lists `gen_ai.client.token.usage` and `gen_ai.client.operation.duration`.
  v0.1.0 removed the first and no longer uses the second for model and embedding calls. See the
  metrics table for the new names.
- New since the issue: evaluation results of grading steps (`gen_ai.evaluation.*` span attributes and
  the `gen_ai.evaluation.result` log record), the `gen_ai.execute_tool.exception` log record for tool
  exceptions, and the `create_agent` span for ad-hoc agents (the issue lists only `invoke_agent`).

## Risks

| Risk | Mitigation |
|---|---|
| The GenAI conventions are in Development status and can rename attributes | All names live in one module with one pinned version; the monthly check reports new releases; the spec watch list tracks queued breaking changes |
| With content capture on and no limit, some collectors or vendors may reject large spans, for example spans with big tool results | `max_content_length`; document it |
| Setting the global provider is final for the process; a reused host provider brings its own sampler and exporters | Documented behavior; host apps keep control |
| Context is lost across sync tools, async generators and detached spawned agents | Explicit context passing; span links for detached spawns; covered by phase gates |
| FastMCP emits its own spans, outside CUGA's control | Accept them and nest them under CUGA's spans |
| Startup cost | The facade imports only the standard library; a test checks that no exporter or metrics SDK loads on import |
| Open PR [#1291](https://github.com/cuga-project/cuga-agent/pull/1291) (settings refactor, not merged) replaces the `openlit` and `langfuse_tracing` switches with one `observability.tracing` setting | If it merges, revisit the settings table, the conflict rule and `[observability.otel] enabled` (open question 6) |
| The new CI job needs Docker on GitHub runners | The job fails instead of skipping when the collector cannot start, so a broken setup is visible |
| The Python logs API is private (`opentelemetry._logs`) and may move | The call is isolated in one function |
| Tool exception and evaluation log records are dropped when the host has no OTel logging | Intended; the span always carries the error and the evaluation result |

## Open questions for the reviewers

1. Is exclusivity with Langfuse tracing acceptable for users who run Langfuse today, or is
   coexistence needed later? Note that since #1131 and #1290, the SDK's Langfuse tracing records
   root, tool and hook observations, so Langfuse users get more from it than when this was decided.
2. Should a spawned or delegated agent be marked with a `cuga.agent.origin` attribute (main,
   delegated, spawned, remote)? Proposed, not confirmed. `create_agent` already identifies spawned
   agents, so the attribute would mainly mark delegated ones.
3. Is the duplicate `execute_tool` span for registry tools in local mode acceptable?
4. Should Phase 6 use the [A2A conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/a2a.md)
   of v0.1.0? They define `a2a.client` and `a2a.server` spans, named after the A2A method, and `a2a.*`
   attributes. For A2A over HTTP they ask to rename and extend the HTTP SERVER span instead of adding
   an `a2a.server` span. They also set `gen_ai.conversation.id` to the A2A `contextId`. How does that
   fit the rule that sub-agents keep the parent's conversation ID?
5. Paused tools (see "Tools paused for a user interaction"): is linking the paused and the resumed run
   by `cuga.interaction.id` enough, or should there also be a span link? A link means storing trace
   context with the checkpoint.
6. If #1291 merges, should native OTel become a value of that one setting (`tracing = "otel"`) instead
   of `[observability.otel] enabled`?

## How to continue

- Where the decision is recorded: after the review meeting, the outcome (answers to the open
  questions and any changed decision) is written as a comment on
  [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), and the #1189 description is
  updated to link this document and the differences listed above. Update this document in the same
  way, so it stays the single current design. Then change the #1189 label to `design-review: done` and
  link the decision comment in the description.
- What a new owner does first:
  1. Read this document and the decision comment on #1189.
  2. Check the spec: a newer GenAI release than v0.1.0, and the state of #427. If either changed,
     update "Semantic conventions version" and the watch list before planning.
  3. Get a detailed plan for Phase 1 (with acceptance criteria and a test plan), approved before
     code starts. Each later phase gets its own plan in the same way.
  4. Set the pull request labels with `.claude/skills/cuga-contributor-workflows/labels.md`.
     Each phase pull request is reviewed against this design.

## Related

- #382: policy decisions as OTel spans; should reuse this tracer and these names.
- [`docs/design/sdk-tool-observation-ownership.md`](sdk-tool-observation-ownership.md): who writes
  Langfuse tool observations in the SDK today.
- `deployment/docker-compose/openlit/`: the existing local OpenLit stack (collector, Tempo,
  Prometheus, Grafana).

## Sources

- [#1189](https://github.com/cuga-project/cuga-agent/issues/1189) Support OpenTelemetry Generative
  AI semantic conventions, and its CodeRabbit review; epic [#1188](https://github.com/cuga-project/cuga-agent/issues/1188)
- [OpenTelemetry GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/)
  and [MCP semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/mcp/)
- v0.1.0 pages: [model calls](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/client-inference.md), [embeddings](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/client-embeddings.md),
  [memory](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-spans.md#memory), [agents](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-agent-spans.md), [client `invoke_agent`](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/client-invoke-agent.md),
  [tools and `gen_ai.execute_tool.exception`](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/execute-tool.md), [retrieval](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/retrieval.md),
  [`gen_ai.evaluation.result`](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-events.md#event-gen_aievaluationresult), [MCP](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/mcp.md), [A2A](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/a2a.md)
- [Core v1.45.0: exceptions on spans (deprecated)](https://github.com/open-telemetry/semantic-conventions/blob/v1.45.0/docs/exceptions/exceptions-spans.md)
- [GenAI release v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0)
  and the [`changelog.d` folder](https://github.com/open-telemetry/semantic-conventions-genai/tree/main/changelog.d)
- [semantic-conventions-genai#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)
  (guardrail span and result event) and [#320](https://github.com/open-telemetry/semantic-conventions-genai/issues/320)
  (agent harness hooks)
- The design-review rules in `.claude/skills/cuga-contributor-workflows/labels.md`
