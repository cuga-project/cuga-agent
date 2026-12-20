# Native OpenTelemetry for CUGA — Design

Status: proposal for team review (2026-12-20). Nothing in this document is implemented yet.
Issue: [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), epic [#1188](https://github.com/cuga-project/cuga-agent/issues/1188)
Labels on #1189: `design-impact: high`, `design-review: needed`, areas configuration, dependencies,
llm-integrations, observability, tools-integrations
Scope: `src/cuga/backend/observability/`, `src/cuga/settings.toml`, `src/cuga/sdk.py`,
`src/cuga/backend/server/main.py`, `pyproject.toml`, and the instrumentation points listed per phase

## Summary

CUGA gets opt-in, vendor-neutral OpenTelemetry traces and metrics that follow the OpenTelemetry
Generative AI (GenAI) and MCP semantic conventions. Any OTLP backend can then show one conversation
end to end. The work is delivered in 8 phases, one pull request each. Because #1189 is rated
high design impact, the team reviews this design before any phase merges.

## Context and goals

Today CUGA can trace only through OpenLit or Langfuse. Each has its own conventions and setup.
The goal is first-party telemetry that any OTLP backend understands, so that someone can follow one
conversation from the entry point through agents and sub-agents, graph nodes, model, tool and MCP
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

One conversation becomes one trace. Every span below the root shares one trace ID and one
`gen_ai.conversation.id`. The phase that adds each span is on the right. Phase 1 adds no spans:
it is the plumbing (settings, conflict check, providers, OTLP/HTTP export) that every later span uses.

```text
HTTP SERVER  POST /stream  (reads an incoming traceparent)              Phase 4
└── invoke_agent CugaAgent  (gen_ai.conversation.id on every span)      Phase 4
    ├── cuga.node {name}  (one per LangGraph node)                      Phase 3
    │   ├── chat {model}  (model, tokens, finish reasons)               Phase 3
    │   ├── execute_tool {tool}  (one per tool call, any source)        Phase 2
    │   │   └── tools/call {tool}  (MCP, registry process, FastMCP)     Phase 7
    │   └── cuga.guard {kind}  (policy, approval, verify, reflection)   Phase 5
    ├── invoke_agent {sub-agent}  (delegated or spawned, same conv. id)  Phase 4
    └── invoke_agent  CLIENT  (A2A or ACP hop, sends traceparent)       Phase 6
```

## Observability settings: today and proposed

The proposal adds settings and changes no existing key or default. Three existing behaviors change;
they are marked below. "Today" is the code on `main` at a65c9e00.

| Setting or variable | Default | What it does today | Proposal |
|---|---|---|---|
| `[observability] openlit` | `false` | Turns on OpenLit auto-instrumentation and OTLP export. Needs `cuga[observability]` | Changed: cannot be combined with native OTel; that combination fails startup |
| `[observability] pricing_json` | `""` | Local OpenLit pricing file for air-gapped setups; empty = bundled file | Unchanged |
| `[observability] litellm_local_model_cost_map` | `true` | Use LiteLLM's bundled model cost map instead of fetching it | Unchanged |
| `[advanced_features] langfuse_tracing` | `false` | Langfuse tracing. Server: a LangChain callback handler. SDK (with the keys set): one trace per `invoke`/`stream` with a root observation, model generations, one observation per tool call and per lifecycle hook call, nested under the graph step (#1131, #1290); values cut at 20,000 characters | Changed: cannot be combined with native OTel; that combination fails startup |
| `[advanced_features] run_receipt` | `false` | Attaches a per-run token, cost and timing receipt to the SDK result | Unchanged |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` (or `LANGFUSE_BASE_URL`) | unset | Langfuse credentials | Behavior changed: today the E2B sandbox module (imported by the code sandbox) creates a Langfuse client and traces E2B calls whenever the keys exist, even with `langfuse_tracing = false`. Proposed: only when `langfuse_tracing = true` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Where OpenLit sends data | Unchanged; native OTel reads it too |
| `OTEL_SERVICE_NAME` | CUGA sets `cuga` when the process has none | Service name on OpenLit data. CUGA sets its default when `openlit_init` is imported, before `.env` loads, so a value in a `.env` that CUGA finds by search is ignored. A file named by `ENV_FILE` is loaded with override and does apply | Behavior changed: a `.env` value is honored too; the default stays `cuga`. In native mode the new `service_name` setting wins |
| `OTEL_RESOURCE_ATTRIBUTES` | CUGA adds `agent.id=CugaAgent` and `service.version` at import; with OpenLit on, also `tenant.id` and `service.instance.id` from `[service]` | Resource attributes on OpenLit data | Unchanged for OpenLit; in native mode CUGA no longer adds these |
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
or `[advanced_features] langfuse_tracing = true`. Startup of the SDK or the server fails with
`ObservabilityConfigError`, which names every conflict and the override that fixes it. The server
exits with code 3. The automatic call made when the OpenLit module is imported only logs the
conflict, so `import cuga` never crashes.

Python API: no change. Internally, `init_otel()` runs next to every `init_openlit()` call and in
the server startup. Later phases use a small facade that imports only the standard library. The
OpenTelemetry SDK and exporter are imported only inside `init_otel()`, so `import cuga` stays fast
(AGENTS.md lazy-import rules). Phase 1 adds this rule to AGENTS.md.

## Key decisions

Each row is a decision the product manager made or approved, with its reason and the alternative
that was rejected. These are the points to challenge in the review.

| Decision | Why | Rejected alternative |
|---|---|---|
| Native OTel is exclusive with OpenLit and with Langfuse tracing; the conflict fails startup | Two instrumentations produce duplicate spans and compete for the global tracer provider. Langfuse 4.x is itself OTel-based and exports every span with a `gen_ai.*` attribute | Letting Langfuse run alongside through a private, non-global provider: the architect found it feasible, and the product manager chose exclusivity. A Dynaconf settings validator was also rejected, because CUGA's validators only log (`config.py`) |
| Reuse a tracer or meter provider that the host app already set; otherwise create one and make it global | Embedding apps keep one trace. FastMCP's own MCP spans and context propagation need the global provider | A private provider that is never global |
| Content capture off by default; errors record only the exception type | Prompts, tool data and exception messages can hold personal data. The GenAI conventions make content opt-in | Recording messages and stack traces by default |
| `max_content_length` is unlimited by default; a limit below 256 is raised to 256 | The product manager: "the default should be unlimited". OpenLit uses the same convention (0 = unlimited), and the OTel SDK attribute limit is unlimited by default | A fixed default limit; rejecting bad values instead of falling back |
| Content is controlled only by the CUGA setting | One control per behavior, so it cannot be configured in two places | Also honoring `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` |
| Only `http/protobuf` export | No new dependency; CUGA does not support gRPC today, so the instrumentation does not either | Adding the gRPC exporter and `grpcio` |
| Exactly one `execute_tool` span per tool call, from one global wrapper; tools may add child spans | Every tool source (MCP, OpenAPI, LangChain, Python, filesystem, shell) gets the same span without per-tool work | LangChain `on_tool_start` spans, which miss CodeAct tools and duplicate others. Exception: the registry also emits its own span; a duplicate in local mode is accepted |
| A tool result of the form `{"error": ...}` marks the span ERROR, `error.type = tool_error` | Tools in CUGA often report failure in their result instead of raising | Treating only raised exceptions as errors |
| Root span is an HTTP SERVER span with `invoke_agent` under it; sub-agents keep the parent's `gen_ai.conversation.id`, their own thread goes in `cuga.thread.id` | One conversation stays one searchable ID across agents | A new conversation ID per sub-agent |
| A2A and ACP use the standard client `invoke_agent` span and W3C trace context; ACP propagates through both the child's environment and the prompt `_meta` | Standard conventions only, no custom A2A attributes | A `cuga.a2a.*` attribute set |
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
- A scheduled monthly check looks for new GenAI release tags and for the status of the guardrail
  proposal (#427 below), and reports what it finds. The product manager accepted the pin on the
  condition that revisiting it is easy; this check is that mechanism.

### Spec watch list

Changes already queued on the GenAI repository `main` (fragments in
[`changelog.d`](https://github.com/open-telemetry/semantic-conventions-genai/tree/main/changelog.d)),
not in v0.1.0. Each one needs a decision when CUGA moves the pin.

| Fragment | Change | Affects in CUGA |
|---|---|---|
| 676 (breaking) | `gen_ai.tool.call.result` becomes an object with `value` and `parts` | Tool result capture on `execute_tool` |
| 776 (breaking) | The inference span must be CLIENT; INTERNAL is no longer allowed | `chat` spans (already planned as CLIENT) |
| 783 (breaking) | The memory span must be CLIENT | Evolve memory spans (planned as INTERNAL in Phase 8) |
| 759 (breaking) | MCP spans and metrics set `error.type = _OTHER` when `CallToolResult.isError` is true | MCP spans and metrics in Phase 7 |
| 655, 745, 779 (breaking) | New duration histogram bucket boundaries | All duration metrics |
| 771 (breaking) | Omit properties with no value instead of setting them to null | Content capture serialization |
| `+.breaking.2` | Tool definitions (`gen_ai.tool.definitions`) fall under the shared content-capture configuration | `capture_message_content` scope |

Also watched:

- [semantic-conventions-genai#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)
  (open): a guardrail client span and a `gen_ai.guardrail.result` event. See "Guards and reflection".
- The Python logs API still lives in the private module `opentelemetry._logs`. A rename to a public
  module changes one function (see "Errors and tool exceptions").

## Telemetry: spans and metrics

Spans use the GenAI conventions where they exist and a small `cuga.*` set where they do not
(nodes, guards, sandbox). Every span carries `gen_ai.conversation.id`.

| Span | Kind | Covers | Main attributes | Phase |
|---|---|---|---|---|
| `execute_tool {tool}` | INTERNAL | Every tool call, from one wrapper | `gen_ai.tool.name`, `gen_ai.tool.type` (function, extension, datastore), call ID; arguments and result only with capture on; `gen_ai.transfer.*` for delegation, `gen_ai.skill.name` for skills | 2 |
| sandbox span | INTERNAL | Each CodeAct sandbox run; tool calls made inside the kernel nest under it | Name fixed in the Phase 2 plan | 2 |
| `chat {model}` | CLIENT | Every model call, through a global LangChain hook | Provider, request and response model, finish reasons, input, output, cache-read, cache-write and reasoning tokens; `gen_ai.prompt.name` for named templates | 3 |
| `cuga.node {name}` | INTERNAL | LangGraph nodes | Node name | 3 |
| HTTP SERVER | SERVER | `POST /stream`, `/run`, inbound A2A and ACP | Method and route only | 4 |
| `invoke_agent {name}` | INTERNAL | CugaAgent, supervisor, delegated and spawned sub-agents | `gen_ai.agent.name` ("CugaAgent" or the roster key), `gen_ai.agent.version`, `cuga.thread.id` | 4 |
| `plan {agent}` | INTERNAL | The browser planner node only | Agent name | 4 |
| `cuga.guard {kind}` | INTERNAL | Blocking or allowing checks (see below) | Kind, outcome, policy ID and name, and the #427-style fields below; reasoning only with capture on | 5 |
| `cuga.find_tools` | INTERNAL | Tool selection | Result count | 5 |
| `invoke_agent {name}` | CLIENT | Outbound A2A and ACP | Plus injected `traceparent` | 6 |
| `tools/call {tool}` | CLIENT and SERVER | MCP calls in the registry and CUGA's own MCP servers | `mcp.method.name`, `mcp.session.id`, `mcp.protocol.version`; FastMCP emits these itself | 7 |
| `embeddings {model}`, `retrieval {source}` | CLIENT, INTERNAL | Knowledge base | Model, data source | 8 |
| `search_memory`, `create_memory`, `update_memory`, `delete_memory` | INTERNAL | Evolve memory calls | `gen_ai.memory.*` | 8 |

Metrics (when `metrics = true`): `gen_ai.client.token.usage` and `gen_ai.client.operation.duration`
for model and embedding calls, `gen_ai.execute_tool.duration` for tools, and
`mcp.client.operation.duration` and `mcp.client.session.duration` in the registry, all with the
buckets the pinned spec defines.

Not emitted: `create_agent` (the spec means remote agent services; in-process spawning is a poor
fit) and `invoke_workflow` (the spec says not to report a runner internal to an agent).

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
   They also emit the standard `gen_ai.evaluation.result` event, parented to the span that
   produced the evaluated output. That event is for scoring the quality of GenAI output, not for
   allow or block decisions.

LLM calls, sub-agents and tools inside a check get their normal spans (`chat`, `invoke_agent`,
`execute_tool`). When planning Phase 5, the architect classifies each CUGA node into one of the
two groups, including the other checks in scope (tool approval and human-in-the-loop waits,
context summarization, NL auto-continue classification, and the filesystem and shell guards).

### Errors and tool exceptions

Every span: ERROR status and `error.type`. The exception message and stack trace are recorded only
with content capture on, so CUGA does not use the SDK's `record_exception()` as is, because it
always records both. Cancellation and ACP permission pauses are not errors.

Decision for tool exceptions (2026-12-20): both signals.

- The `execute_tool` span always gets ERROR status, `error.type` and the classic `exception` span
  event (type always; message and stack trace only with capture on).
- CUGA also writes the `gen_ai.execute_tool.exception` log record (severity WARN, number 13)
  through the global OpenTelemetry logs API. CUGA builds no log pipeline: if the host application
  configured OTel logging, the records flow through it; otherwise the API drops them. The logs API
  call is isolated in one function, because the Python logs API still lives in `opentelemetry._logs`.

Reason: core semantic conventions v1.46.0 deprecate recording exceptions as span events in favor of
log records (transition variable `OTEL_SEMCONV_EXCEPTION_SIGNAL_OPT_IN`, values `logs` and
`logs/dup`; the default stays span events). Many trace backends show span events but do not ingest
OTLP logs. A CUGA-owned log exporter can be a later phase.

## Dependencies

Phase 1 adds an optional `cuga[otel]` extra with `opentelemetry-sdk` and
`opentelemetry-exporter-otlp-proto-http`. Both are already in `uv.lock` today as transitive
dependencies (through `langfuse`, `openlit` and others); the extra makes them direct for users who
opt in. `opentelemetry-api` is already a direct dependency with a security floor.

Every new dependency must pass the license policy in [AGENTS.md](../../AGENTS.md)
([`.github/licenses/policy.json`](../../.github/licenses/policy.json), see
[License CI](../contributing/license-ci.md)). License check on 2026-12-20:

| Package | License | Approved |
|---|---|---|
| `opentelemetry-sdk` | Apache-2.0 | yes |
| `opentelemetry-exporter-otlp-proto-http` | Apache-2.0 | yes |
| `opentelemetry-exporter-otlp-proto-common`, `opentelemetry-proto`, `opentelemetry-semantic-conventions` | Apache-2.0 | yes |
| `protobuf` | BSD-3-Clause | yes |
| `googleapis-common-protos`, `requests` | Apache-2.0 | yes |
| `opentelemetry-exporter-http-transport`, `opentelemetry-exporter-otlp-common` (0.66b2, new in the locked 1.45.2 tree) | not checked | pending |

The licenses above were read with `pip-licenses` for version 1.41.1; `uv.lock` pins 1.45.2. The Phase 1 pull request must confirm the locked versions, and the `Licenses` workflow
checks them in CI.

## Delivery plan

Eight pull requests, about 2,300 non-test lines in total, merged in order. All phases are
proposals. Each phase gets its own detailed plan before work starts, and each is verified with
unit tests and with observed behavior against a real collector.

| Phase | Scope | Size (non-test lines) | Gate before merge |
|---|---|---|---|
| 1 | Foundation: settings, mode and conflict error, provider setup, content policy, name constants with the pinned version, facade, OpenLit gate, E2B Langfuse fix, `cuga[otel]` extra, collector CI job, AGENTS.md notes | ~600 (code, settings, docs, CI job) | Nothing exported by default; conflicts fail startup; a span and a metric reach a real collector; no content or exception message leaks with capture off; the E2B Langfuse change and the service-name change are tested |
| 2 | Tools: `execute_tool` wrapper at the single tool choke point, sandbox span, in-kernel tool callback, tool exception log record | ~260 | Exactly one span per tool for each tool source; raising and `{"error"}` tools give ERROR; no content unless capture on |
| 3 | Model calls and graph nodes, token metrics | ~300 | `chat` spans with tokens; node spans |
| 4 | Agents and entry points: SERVER root, `invoke_agent`, conversation ID, delegation and spawn nesting, `plan`, human-in-the-loop | ~260 | One trace for a scripted conversation; async context kept |
| 5 | Guards, `gen_ai.evaluation.result` for grading steps, and `find_tools` | ~200 | Guard spans with outcome; each node classified as guard or grading step |
| 6 | Outbound and inbound A2A and ACP, propagation | ~220 | The trace ID survives a hop |
| 7 | Registry and MCP client and server spans, MCP metrics | ~220 | Agent, registry and MCP server spans in one trace |
| 8 | Knowledge retrieval and embeddings, Evolve memory spans, docs | ~220 | Retrieval and memory spans |

Size estimates were made before the 2026-12-20 decisions; the evaluation event and the exception
log record may add a little to Phases 2 and 5.

## Feedback on #1189 and changes since the issue

The only review on the issue so far is CodeRabbit's (it called the plan sound). Its three
refinements and where the design stands:

| Feedback | Where the design stands |
|---|---|
| Pin the right conventions: GenAI and MCP now live in a separate repository, so core v1.45.0 alone is not a clear pin | Decided: pin GenAI v0.1.0 with a monthly check (see "Semantic conventions version") |
| Define who owns the tracer and meter providers, including shutdown | Decided. If the host app set a provider, CUGA uses it, adds no exporters and leaves shutdown to the host. Otherwise CUGA creates both, makes them global, and the OTel SDK flushes and shuts them down at process exit |
| Test end to end: async context, no duplicate spans, no content or exception-message leaks with capture off | No leaks with capture off is a Phase 1 gate against a real collector. Duplicate spans and async context are gates of Phases 2 and 4 |

Where the design now differs from the #1189 text (the issue description is updated after the review):

- Pin: GenAI v0.1.0 instead of core v1.45.0.
- Content length: the issue says each value is truncated to `max_content_length`. The decision is
  unlimited by default (`0`), with a 256-character minimum when a limit is set.
- Protocol: export is `http/protobuf` only. Other protocols log a warning.
- Service name: `OTEL_SERVICE_NAME` is honored in default and OpenLit modes; in native mode the
  CUGA setting wins.
- Registry tool spans: the issue assumes one span per tool call. For registry tools in local mode,
  a duplicate `execute_tool` span is accepted.
- New since the issue: `gen_ai.evaluation.result` for grading steps, and the
  `gen_ai.execute_tool.exception` log record for tool exceptions.

## Risks

| Risk | Mitigation |
|---|---|
| The GenAI conventions are in Development status and can rename attributes | All names live in one module with one pinned version; the monthly check reports new releases; the spec watch list tracks queued breaking changes |
| With content capture on and no limit, some collectors or vendors may reject large spans, for example spans with big tool results | `max_content_length`; document it |
| Setting the global provider is final for the process; a reused host provider brings its own sampler and exporters | Documented behavior; host apps keep control |
| Context is lost across sync tools, async generators and detached spawned agents | Explicit context passing; span links for detached spawns; covered by phase gates |
| FastMCP emits its own spans, outside CUGA's control | Accept them and nest them under CUGA's spans |
| Startup cost | The facade imports only the standard library; a test checks that no exporter or metrics SDK loads on import |
| The new CI job needs Docker on GitHub runners | The job fails instead of skipping when the collector cannot start, so a broken setup is visible |
| The Python logs API is private (`opentelemetry._logs`) and may move | The call is isolated in one function |
| Tool exception log records are dropped when the host has no OTel logging | Intended; the span event always carries the error. A CUGA log exporter can be a later phase |

## Open questions for the reviewers

1. Is exclusivity with Langfuse tracing acceptable for users who run Langfuse today, or is
   coexistence needed later? Note that since #1131 and #1290, the SDK's Langfuse tracing records
   root, tool and hook observations, so Langfuse users get more from it than when this was decided.
2. Should a spawned or delegated agent be marked with a `cuga.agent.origin` attribute (main,
   delegated, spawned, remote) instead of a `create_agent` span? Proposed, not confirmed.
3. Is the duplicate `execute_tool` span for registry tools in local mode acceptable?

## How to continue

- Where the decision is recorded: after the review meeting, the outcome (answers to the open
  questions and any changed decision) is written as a comment on
  [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), and the #1189 description is
  updated to link this document and the differences listed above. Update this document in the same
  way, so it stays the single current design.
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
- [GenAI spans](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-spans.md)
  and [agent spans](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-agent-spans.md) (v0.1.0)
- [Execute tool span](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/execute-tool.md)
  and its [`gen_ai.execute_tool.exception` event](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/execute-tool.md#event-gen_aiexecute_toolexception) (v0.1.0)
- [`gen_ai.evaluation.result` event](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-events.md#event-gen_aievaluationresult) (v0.1.0)
- [Core recording errors, v1.46.0](https://github.com/open-telemetry/semantic-conventions/blob/v1.46.0/docs/general/recording-errors.md)
  and [exceptions on spans (deprecated)](https://github.com/open-telemetry/semantic-conventions/blob/v1.46.0/docs/exceptions/exceptions-spans.md)
- [GenAI release v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0)
  and the [`changelog.d` folder](https://github.com/open-telemetry/semantic-conventions-genai/tree/main/changelog.d)
- [semantic-conventions-genai#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)
  (guardrail span and result event) and [#320](https://github.com/open-telemetry/semantic-conventions-genai/issues/320)
  (agent harness hooks)
- The design-review rules in `.claude/skills/cuga-contributor-workflows/labels.md`
