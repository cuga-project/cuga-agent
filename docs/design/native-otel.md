# Native OpenTelemetry for CUGA — Design

Status: proposal for team review (2026-12-20, updated 2026-12-27). Phase 1 is merged: the E2B Langfuse
fix (#1303), the native OpenTelemetry setup behind `tracing = "otel"` (#1304), the content settings (#1305)
and the filter for spans of libraries (#1306). Phase 2 is in review
([#1316](https://github.com/cuga-project/cuga-agent/pull/1316)).
Issue: [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), epic [#1188](https://github.com/cuga-project/cuga-agent/issues/1188)
Labels on #1189: `design-impact: high`, `design-review: needed`, areas configuration, dependencies,
llm-integrations, observability, tools-integrations
Scope: `src/cuga/backend/observability/`, `src/cuga/settings.toml`, `src/cuga/sdk.py`,
`src/cuga/backend/server/main.py`, `pyproject.toml`, and the instrumentation points listed per phase
One-page overview: [`docs/design-reviews/native-otel/index.html`](../design-reviews/native-otel/index.html).
GitHub shows only its source, so download it and open it in a browser.

## Summary

CUGA gets opt-in, vendor-neutral OpenTelemetry traces and metrics that follow the OpenTelemetry Generative AI
(GenAI) and MCP semantic conventions. Any OTLP backend can then show one user turn end to end, and find all turns of
a conversation. The work is delivered in phases. The foundation is merged. The pull request in review (#1316)
brings tools, model calls, graph steps, agents and the registry together, so that one turn is one trace. The
remaining phases are built now, on top of it, and merge after a test with real users of the traces. Because #1189 is
rated high design impact, the team reviews this design before more phases merge.

## Context and goals

Today CUGA can trace only through OpenLit or Langfuse. Each has its own conventions and setup.
The goal is first-party telemetry that any OTLP backend understands, so that someone can follow one
user turn from the entry point through agents and sub-agents, graph nodes, model, tool and MCP
calls, guards, and errors.

In scope:

- Entry points: SDK, HTTP server, inbound A2A and [Agent Client Protocol (ACP)](https://agentclientprotocol.com/),
  and event-triggered runs
- Supervisor and sub-agents, and delegation to external agents with trace-context propagation
- Graph nodes, model calls with token usage, tool calls (including `find_tools`), and lifecycle hooks
- MCP client and server calls, knowledge retrieval and embeddings, and Evolve memory
- Guards: policy decisions, tool approval and human-in-the-loop, verify and reflection, context
  summarization, and the shell and filesystem guards
- GenAI and MCP metrics

Out of scope: dashboards, migrating Langfuse users, cost attributes, a custom A2A attribute set,
removing or replacing OpenLit or Langfuse, and audit logging for compliance (#254, #381).

Decided at the start: one instrumentation at a time; no message content by default; an optional
install extra; no new public API parameter; delivery in phases, each a reviewable pull request.

## How it fits together

One user turn is one trace. If the caller supplies a parent, the turn joins the caller's trace. Proposed for now: a
resume after a pause continues the trace of the paused run, for a user interaction and for a tool approval
(exceptions in "Tools paused for a user interaction"). Until Phase 4b, a resume is a new trace. The turns of a
conversation share one `gen_ai.conversation.id`. The phase that adds each span is on the right. Phase 1 is the
plumbing (settings, providers, OTLP/HTTP export) that every later span uses. CUGA adds no spans in it, but library
spans, such as FastMCP's, are exported once a provider exists.

```text
HTTP SERVER  POST /stream  (reads an incoming traceparent)              Phase 2
└── invoke_agent {agent}  (the agent that was asked; conversation ID)   Phase 2
    └── cuga.node CugaLiteSubgraph  (one per LangGraph node)            Phase 2
        ├── cuga.guard {kind}  (check, or grading step + evaluation)    Phase 5
        ├── cuga.node call_model                                        Phase 2
        │   └── chat {model}  (model, tokens, finish reasons)           Phase 2
        └── cuga.node sandbox                                           Phase 2
            └── execute_tool execute_code  (code the model wrote)       Phase 2
                ├── execute_tool {tool}  (called by the code)           Phase 2
                │   ├── cuga.hook before_tool_call  (and after)         Phase 5
                │   └── HTTP SERVER  POST /functions/call  (registry)   Phase 2
                │       └── tools/call {tool}  (MCP, from FastMCP)      Phase 2
                ├── execute_tool spawn_agent                            Phase 2
                │   └── invoke_agent  (the agent has no name)           Phase 2
                └── execute_tool delegate_to_{agent}  (one of these)    Phase 2
                    ├── invoke_agent {sub-agent}  (CUGA agent)          Phase 2
                    └── invoke_agent  CLIENT  (A2A or ACP)              Phase 6
                        └── SendMessage  CLIENT  (A2A only)             Phase 6
```

In function-calling mode there is no `execute_code` span: the `execute_tool` spans sit directly under the node.

CUGA sends the `traceparent` with each call to the registry process, which continues the trace. It writes an
`execute_tool` span only when the caller has none, so no tool call is recorded twice. With E2B, the sandbox sends no
spans; it only passes the `traceparent` on, and the registry records the call
(`execute_code` → `POST /functions/call` → `execute_tool {tool}`). Spans from inside the sandbox would need the
credentials of the collector there, beside code that the model wrote.

Below the `invoke_agent` span, the same rules apply to every entry point. The graph of the server only has more steps
than that of an SDK run, such as the `CugaLiteSubgraph` step. The example starts at the HTTP server. What is above
`invoke_agent` depends on the entry point:

| Entry point | First CUGA span | Parent |
|---|---|---|
| `POST /stream`, `POST /run`, `POST /extension/agent_query`, inbound A2A | HTTP SERVER, with `invoke_agent` under it | Incoming `traceparent` header, if any. If it says "not sampled", the turn has no spans. When something in the same process already recorded the request, that span is the parent of `invoke_agent`, and CUGA adds no HTTP SERVER span |
| SDK run | `invoke_agent` INTERNAL | The host app's current span, if any. A resume continues the paused run's trace (see "Tools paused for a user interaction") |
| Inbound ACP over stdio | `invoke_agent` INTERNAL | `TRACEPARENT` in the environment or the prompt `_meta`, if any |

The request counts as already recorded when OpenTelemetry's FastAPI or ASGI instrumentation, or an application that
mounts CUGA, has an open span for it. A caller in another process keeps its own client span, and CUGA continues that
trace.

Each real run of a CUGA agent is one `invoke_agent` INTERNAL span: the agent that was asked, each delegated
sub-agent, and each spawned agent. So the number of these spans is the number of agent runs. CugaLite, ChatAgent, the
supervisor's own step and all other graph steps are `cuga.node` spans, for every entry point. A call to an external
agent (A2A over the network, or an ACP program that CUGA starts on the same machine) is an `invoke_agent` CLIENT span.

A public `invoke` or `stream` call gives exactly one top-level `invoke_agent` span, also when lifecycle hooks send
the agent back to work (today each such attempt calls `invoke` again). `init_otel()` runs before
this span opens. The conversation ID is set then too, or as soon as the graph has created one. The span ends when a
stream is closed early or cancelled. With native OTel on, `stream()` runs the agent in an asyncio task of its own, as with Langfuse. A context variable that a tool sets is
then not visible in the loop of the caller.

Later, not in Phase 2: when CUGA itself decides to create an ad-hoc agent (the `spawn_agent` tool), a `create_agent`
span covers building it, before the `invoke_agent` span of its run. Agents that the developer or the configuration
defines up front, and external agents, get no `create_agent` span.

A spawned agent runs under the `execute_tool spawn_agent` span. In an async spawn the tool returns at once and the
agent runs in the background, so its span can end after its parent. Later, a span link can replace this parent.

## Observability settings: today and proposed

Native OTel is switched on with `[observability] tracing = "otel"`. #1304 added this setting. In this section,
"today" is the code before this work (1a582e31), which does not have it. Open PR
[#1291](https://github.com/cuga-project/cuga-agent/pull/1291) adds it too, with the values `off`, `openlit` and
`langfuse`, and removes the old switches. Phase 1 does not wait for #1291:

- **Until #1291 lands:** Phase 1 adds `tracing` itself, with only `off` and `otel`. The old switches
  `openlit` and `langfuse_tracing` stay as they are, and a temporary check stops startup when `otel` and an
  old switch are both on. `settings.toml` marks `tracing` as experimental until #1291 is settled.
- **When #1291 lands:** its two values join, and the old switches and the temporary check go. Users of
  `otel` change nothing. If #1291 merges first, Phase 1 only adds `otel` and skips the temporary check.
- **Whoever merges second** resolves a small conflict in `settings.toml`, `config.py`,
  `observability/__init__.py` and the settings docs. #1291 lists the allowed values in both Python files; a
  value missing from the second list is read as `off`.
- If #1291 changes the name or shape of the setting, Phase 1 follows it.

Beyond the new settings, the proposal changes three rows. Two apply to every user: E2B tracing with
Langfuse keys, and `OTEL_SERVICE_NAME` from `.env`. The resource attributes change only in native mode.

| Setting or variable | Default | What it does today | Proposal |
|---|---|---|---|
| `[observability] tracing` | — | Does not exist | New: `off` (default; an empty value means `off`) or `otel`; experimental until #1291 is settled |
| `[observability] openlit` | `false` | Turns on OpenLit auto-instrumentation and OTLP export. Needs `cuga[observability]` | Unchanged, but cannot be on with `tracing = "otel"`. #1291 replaces it with `tracing = "openlit"` |
| `[observability] pricing_json` | `""` | Local OpenLit pricing file for air-gapped setups; empty = bundled file | Unchanged |
| `[observability] litellm_local_model_cost_map` | `true` | Use LiteLLM's bundled model cost map instead of fetching it | Unchanged by this design; #1291 moves it to `[llm]` |
| `[advanced_features] langfuse_tracing` | `false` | Langfuse tracing. Server: a LangChain callback handler. SDK (with the keys set): one trace per `invoke`/`stream` with a root observation, model generations, one observation per tool call and per lifecycle hook call, nested under the graph step (#1131, #1290); a call paused for a user interaction is marked paused, not failed (#1256); values cut at 20,000 characters | Unchanged, but cannot be on with `tracing = "otel"`. #1291 replaces it with `tracing = "langfuse"` |
| `[advanced_features] run_receipt` | `false` | Attaches a per-run token, cost and timing receipt to the SDK result | Unchanged |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` (or `LANGFUSE_BASE_URL`) | unset | Langfuse credentials | Behavior changed, merged in #1303: E2B sandbox calls are traced only when Langfuse tracing is on. Before, they were traced whenever the keys existed, even with `langfuse_tracing = false` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Where OpenLit sends data | Unchanged; native OTel reads it too |
| `OTEL_SERVICE_NAME` | CUGA sets `cuga` when the process has none | Not used for OpenLit data when OpenLit creates the provider: CUGA passes it the fixed name `cuga`. It names a provider that another library or the host app builds in the process. CUGA sets its default when `openlit_init` is imported, before `.env` loads, so a value in a `.env` that CUGA finds by search is ignored. A file named by `ENV_FILE` is loaded with override and does apply | Behavior changed: a `.env` value is honored too; the default stays `cuga`. In native mode the new `service_name` setting wins, if CUGA creates the provider |
| `OTEL_RESOURCE_ATTRIBUTES` | CUGA adds `agent.id=CugaAgent` and `service.version` at import; with OpenLit on, also `tenant.id` and `service.instance.id`, each only when set in `[service]` | Resource attributes on OpenLit data. They are written to the process environment, so any provider built later gets them, including the host app's | Behavior changed for apps that embed CUGA: in native mode CUGA no longer writes these to the process environment. Instead, when CUGA creates the provider, its resource carries `service.name`, `service.version`, and `tenant.id` and `service.instance.id` when set in `[service]`. `agent.id` is dropped. A reused host provider keeps its own resource. Unchanged in default and OpenLit modes |
| `EVOLVE_OTEL_ENABLED` | on | Read by the Evolve library, not by CUGA: Evolve's own telemetry export | Unchanged |
| `[observability.otel] service_name` | `"cuga"` | — | New: service name on native OTel data. Applies only when CUGA creates the provider; a reused host provider keeps its own service name |
| `[observability.otel] metrics` | `true` | — | New: record GenAI and MCP metrics |
| `[observability.otel] capture_message_content` | `false` | — | New: record prompts, outputs, tool definitions, arguments and results, code and its output, exception messages. Tools that analyze runs need it (see "Content at export") |
| `[observability.otel] max_content_length` | `0` (no limit from this setting) | — | New: the limit for each recorded text (see "Content at export") |
| `cuga[otel]` install extra | not installed | — | New: OpenTelemetry SDK and OTLP/HTTP exporter. Adds no package today (see "Dependencies") |

## Configuration contract

The new public contract is one value, `tracing = "otel"`, and one settings block with four keys that
have an effect only with that value. Once released, they must stay supported (`tracing`
itself once #1291 is settled). This is why #1189 is rated high design impact.

```toml
[observability]
tracing = "otel"                 # off (default) | otel; #1291 adds openlit | langfuse
                                 # DYNACONF_OBSERVABILITY__TRACING

[observability.otel]
service_name = "cuga"            # resource service.name; wins over OTEL_SERVICE_NAME;
                                 # only when CUGA creates the provider
metrics = true                   # gen_ai.* and mcp.* metrics; metrics of libraries also leave, unfiltered
capture_message_content = false  # prompts, outputs, tool args/results, exception text; when on, library
                                 # spans can also hold request headers that the app adds
max_content_length = 0           # 0 = no limit from this setting (default); 1-255 raised to 256 with a
                                 # warning; negative or not an integer = 0, with a warning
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
| `OTEL_RESOURCE_ATTRIBUTES` | Other resource attributes, such as `deployment.environment.name`. The ones that CUGA sets itself win |
| `OTEL_SERVICE_NAME` | Native mode: the `service_name` setting wins, if CUGA creates the provider. Otherwise: names providers that other libraries or the host app build, not the one OpenLit creates (always `cuga`) |

One tracing backend at a time:

- Unknown value: stops startup. For `openlit` and `langfuse`, the error names the old switch to use until
  #1291 lands.
- Temporary conflict check, until #1291 lands: `tracing = "otel"` with `openlit` or `langfuse_tracing` on
  stops startup, and the error names the switch to turn off.
- Both checks are one function that runs when `cuga.config` is imported: in the SDK at
  `from cuga import CugaAgent` (a plain `import cuga` still works), and in the server while uvicorn imports
  the app, so the process exits with code 1.
- E2B: its Langfuse client follows the Langfuse switch since #1303 (see the table).
- After a settings reload or a change in code, the value of `tracing` at startup stays, and a changed or
  unknown value is logged: a backend such as OpenLit cannot be turned off in a running process, and #1291
  has no rule for this. A change needs a restart.
- An old switch turned on after startup is logged only when the startup value is `otel`. If native OTel has
  not started yet, it then does not start. If it is running, OpenLit does not start, but Langfuse traces as
  well (accepted until #1291), and a warning says so. With tracing off, OpenLit can still start later, as
  today.
- A Langfuse client that the host application creates itself is not checked.

Python API: no change. Internally, `init_otel()` sets up the providers. It runs in each process that
produces spans:

| Process | Where `init_otel()` runs | Phase |
|---|---|---|
| SDK | `CugaAgent` initialize, invoke and stream, and `CugaSupervisor` invoke. In the public invoke and stream calls it runs first, before the top-level span opens. `init_openlit()` runs later, in the inner call | 1 |
| CUGA server | In the lifespan | 1 |
| Tool registry server | In the lifespan. At shutdown it first sends the waiting data, because `cuga` ends it after 3 s | 2 |
| ACP over stdio (`cuga-acp`) | Startup | 6 |
| CUGA's own MCP servers: knowledge and `server/mcp_servers/cuga.py` | Startup of the process | 7 |
| Evaluation script (`src/cuga/evaluation/evaluate_cuga.py`), which runs an agent through `AgentRunner` | At startup | Later |
| E2B sandbox | Never: it only passes the `traceparent` on | — |

The `cuga` CLI itself needs no call: `cuga start` and `cuga evaluate` launch the servers and the
evaluation script as child processes, and each child makes its own call.

All tracing logic lives in the package `src/cuga/backend/observability/otel/`: names, attributes, content rules,
errors, metrics, and whether tracing is on. Other code gets only hooks of one line: a decorator, a `with` line, one
call, or a fact such as "this code failed". There is no monkey patching, and no tool has tracing code of its own.
The hooks import only the standard library and call straight through when tracing is off. The OpenTelemetry SDK and
exporter are imported only inside `init_otel()`, so `import cuga` stays fast (AGENTS.md lazy-import rules). Phase 1
adds this rule to AGENTS.md.

## Key decisions

Each row has a decision, its reason and the alternative that was rejected. Several were
[agreed in the review](https://github.com/cuga-project/cuga-agent/issues/1189#issuecomment-8044500531). The others
are proposals until the review meeting, also the
[answers to the questions on #1189](https://github.com/cuga-project/cuga-agent/issues/1189#issuecomment-8121006150).
These are the points to challenge in the review.

| Decision | Why | Rejected alternative |
|---|---|---|
| Native OTel is one value of the single tracing setting (`tracing = "otel"`), so it is exclusive with OpenLit and with Langfuse tracing | Two instrumentations produce duplicate spans and compete for the global tracer provider. Langfuse 4.x is itself OTel-based and exports every span with a `gen_ai.*` attribute. With one setting, two backends cannot be configured together; until #1291 lands, a temporary check prevents it. Phase 1 uses the final name from the start, so nobody has to change their settings later | A separate `[observability.otel] enabled` key; a throwaway setting until #1291 lands; waiting for #1291. Letting Langfuse run alongside through a private, non-global provider: the architect found it feasible, and the product manager chose exclusivity |
| Model calls, graph steps, and tools that code calls directly through LangChain come from a LangChain callback handler of CUGA's own. It is registered through LangChain's configure hook, with a context variable that is set only during CUGA runs | It covers every LangChain model call and graph step of a run without patching, and leaves the host app's LangChain calls outside a run alone | `opentelemetry-instrumentation-genai-langchain` 1.4b0: it patches LangChain and LangGraph for the whole process, and we found no way to limit it to CUGA; it gives no span for ordinary graph nodes; it is a beta and needs OpenTelemetry 1.46. Look again when it is stable |
| Reuse a tracer or meter provider that the host app already set; otherwise create one and make it global | CUGA's spans join the host app's trace. FastMCP's own MCP spans and context propagation need the global provider | A private provider that is never global |
| Content capture off by default; errors record only the exception type. CUGA's own provider applies this to all spans at export, also those of libraries | Prompts, tool data and exception messages can hold personal data. The GenAI conventions make content opt-in. Libraries record exception messages and can write content onto any active span | Recording messages and stack traces by default; filtering only CUGA's own spans |
| With capture off, spans of FastMCP, the MCP SDK and the A2A SDK keep only attributes on an allowed list; spans of libraries that a developer turns on (LiteLLM, LangSmith, Langfuse) lose the known private attributes and, under `llm.*`, `langfuse.*` and `langsmith.*`, every name not known to be safe | Nobody asked for the first group: these libraries write spans as soon as a provider exists. The developer asked for the second group | Passing only numbers and booleans under unknown names: this would remove data that the developer asked for and the application's own attributes, and a number can be private too |
| Metrics of libraries are sent unchanged | LiteLLM records metrics only when a developer turns them on | A private meter provider that sends only CUGA's metrics |
| CUGA's own provider exports every span that reaches it, also those of other tracing products (Langfuse, LangSmith, LiteLLM) | Losing the data of a host app is worse than a duplicate span, and the instrumentation scope shows which library wrote a span | Dropping the spans of other tracing products to avoid duplicates |
| CUGA's own spans never hold request headers. With capture on, values under known credential names become `***`, as best effort | CUGA is responsible for its own spans. A short list of names keeps harmless values such as `page_token` | Hiding every name with "key" or "token" |
| With capture on, LiteLLM's and LangSmith's spans keep the headers that a developer adds to a model call, and a warning at startup says that content is exported | The developer added these headers and turned capture on | Removing the header attributes: any header can hold a token, so all would have to go, also the useful ones |
| `max_content_length` is unlimited by default; a limit below 256 is raised to 256. CUGA always records at most 500,000 characters per value | The product manager: "the default should be unlimited". The fixed limit exists because cleaning a very large value would block the agent. OpenLit uses the same convention (0 = unlimited), and the OTel SDK attribute limit is unlimited by default | A fixed default limit; rejecting bad values instead of falling back |
| Content is controlled only by the CUGA setting | One control per behavior, so it cannot be configured in two places | Also honoring the standard variable (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT` in v0.1.0) |
| Only `http/protobuf` export | No new dependency; CUGA does not support gRPC today, so the instrumentation does not either | Adding the gRPC exporter and `grpcio` |
| Exactly one `execute_tool` span per tool call that passes the shared tool wrapper; tools may add child spans | MCP, OpenAPI, LangChain, Python, filesystem and shell tools get the same span without per-tool work. For calls that do not pass it, see "Tool wrapper coverage" | Only LangChain `on_tool_start` spans, which miss CodeAct tools; tracing code in each tool |
| A tool that raises, or returns `{"error": ...}` or `{"status": "exception"}`, marks its span ERROR; for a returned error, `error.type = tool_error`. In the same way, an `execute_code` run whose code fails or does not finish is ERROR. A tool that reports a failure only as ordinary text looks successful, also `spawn_agent` and `get_agent_result`; the `invoke_agent` span of a spawned agent that fails is ERROR itself | Tools in CUGA often report failure in their result instead of raising. One rule for all tools needs no code per tool | Treating only raised exceptions as errors; special rules for single tools; searching the text for error words |
| A run of code that the model wrote is an `execute_tool execute_code` span, around the calls that the code makes. The block that CUGA builds in function-calling mode gets none | Running code is one action of the agent. In function-calling mode the model chose the tools, not the code. One fixed tool name lets any backend count and compare these runs | A CUGA-specific sandbox span; a sub-agent span, which would show the sandbox as an agent |
| Each call of a lifecycle hook gets its own `cuga.hook` span, never merged into the tool span. The returned value is recorded as content | Hooks must be visible separately from the tool, with what they returned | Hook data as attributes or events on the `execute_tool` span |
| `find_tools` gets one span, `execute_tool find_tools` | It is a tool call like any other; a second span would repeat it | A separate span for tool selection |
| Proposed for now: a run resumed after a user interaction or a tool approval continues the trace of the paused run. CUGA saves the trace context in the checkpoint | A resume belongs to the same user turn, and the caller sends nothing extra. To be checked again with the users of the traces | A new trace with a link to the paused one, for tools that treat a trace as complete after some seconds without spans. Giving the caller a span ID to send back: a new public field that callers can forget, and it helps in no case, because without the checkpoint the resume itself fails |
| Proposed: one `invoke_agent` span per real agent run (the agent that was asked, delegated, spawned). All graph steps are `cuga.node`, for every entry point | The server and the SDK show the same work by the same rules, and counting `invoke_agent` spans counts agent runs. v0.1.0 has no span for a graph step | `invoke_agent` also for steps where the model chooses the tools (CugaLite, ChatAgent, supervisor), or for every step that does agent work, also the final answer step |
| The root span is HTTP SERVER with `invoke_agent` under it for HTTP entry points, and `invoke_agent` for SDK runs and ACP over stdio; sub-agents keep the parent's `gen_ai.conversation.id`, their own thread goes in `cuga.thread.id` | One conversation stays one searchable ID across agents | A new conversation ID per sub-agent |
| Proposed: when something in the same process already recorded the request, CUGA uses that span and adds none | One request is one server span | A second server span under the first |
| A2A and ACP use the standard client `invoke_agent` span and W3C trace context; ACP propagates through both the child's environment and the prompt `_meta`. Proposed: also the standard A2A spans and attributes of v0.1.0, in Phase 6 (see "A2A calls") | Standard conventions only, no custom A2A attributes. The A2A span shows the actual request | A `cuga.a2a.*` attribute set; no A2A spans |
| Proposed: CUGA passes the `traceparent` to an external A2A agent, but not its own conversation ID | The trace connects both sides. The [A2A specification, 3.4.1](https://a2a-protocol.org/latest/specification/#341-context-identifier-semantics) advises clients against sending a `contextId` of their own | Sending CUGA's conversation ID as `contextId`: the other agent can reject the request |
| Proposed: `cuga.agent.config.version`, the version of the agent's stored configuration, on the `invoke_agent` span of an agent of the server. CUGA's own version only in `service.version`. `gen_ai.agent.version` only on the CLIENT `invoke_agent` and A2A spans, when the external agent's version is known | Users can compare results before and after a configuration change. v0.1.0 removed `gen_ai.agent.version` from the internal span ([#322](https://github.com/open-telemetry/semantic-conventions-genai/pull/322)) | `gen_ai.agent.version` on internal spans; `cuga.agent.version` for CUGA's own version, which repeats `service.version` |
| Later: `create_agent` is emitted when CUGA creates an ad-hoc agent, as an INTERNAL span with `gen_ai.provider.name = cuga`, a documented custom value | The trace shows when CUGA itself decided to create an agent. INTERNAL, because CUGA creates the agent in its own process. This departs from v0.1.0, which says the kind SHOULD be CLIENT and the span is usually for remote agent services | Not emitting it; CLIENT kind |
| Proposed: `gen_ai.agent.name` comes only from the agent's configuration; without one it is left out, also for a regular SDK agent and a spawned agent. The ID of an agent of the server goes in `cuga.agent.id`; CUGA's own agents never have a `gen_ai.agent.id` | v0.1.0 says to leave the name out when there is no meaningful one, and advises against constants and framework defaults. It has no `gen_ai.agent.id` on the internal span | "CugaAgent" and "CugaSupervisor" as fixed names; a fixed name for all spawned agents; a generated name or ID for each spawn; a new name parameter in the SDK |
| Proposed: no attribute for how an agent was started | The parent span already shows it, and the standard has no such name | `cuga.agent.origin` (main, delegated, spawned, remote); using `gen_ai.agent.invocation.root` before it is released |
| Evaluation results are always on the `cuga.guard` span, and also a span event on the graded span and a log record | They must be visible in the span view, not only in logs. The log record is the standard form; the span event is for backends that receive traces only | Only the standard log record |
| Names an application invents use the `cuga.` prefix (`cuga.node`, `cuga.guard`, `cuga.hook`) | OpenTelemetry reserves `gen_ai.*` for the spec and asks that application names carry the application's own prefix, so they never collide with a later standard name | Inventing a `gen_ai.guard` name, which the spec may later define differently |
| Span and attribute names are CUGA's own string constants in one module, pinned to one GenAI release | Every GenAI name in the `opentelemetry-semantic-conventions` package is still Development and lives only in the private `_incubating` module, which can rename or remove names in any release. The package also trails the spec. Own constants add no dependency, make a rename a one-line change, and let tests check every name against the pin | Importing names from `opentelemetry.semconv._incubating` |
| Proposed: no promise about names. Tracing stays experimental; each change of a name is agreed with the users of the traces and listed in the release notes | The conventions are in Development status, and breaking changes are already queued | Promising stable names now; sending old and new names together for some time, which doubles the data and the rules |
| A CI job runs end-to-end tests against a real OpenTelemetry Collector in Docker, and fails in CI when the collector cannot start | The product manager wants every check that can feasibly run in CI | Running the collector tests only locally |

## Semantic conventions version

Decision (2026-12-20): pin to the GenAI semantic conventions release
[v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0)
(released 2026-11-21, built on core semantic conventions v1.45.0). The GenAI and MCP conventions
moved out of the core repository into `open-telemetry/semantic-conventions-genai`, so core v1.45.0
alone (the pin in the #1189 text) is no longer a clear reference.

- Proposed: no promise that names stay. Tracing is experimental. CUGA uses v0.1.0, agrees each change with the users
  of the traces, and lists it in the release notes. Old and new names are not sent together.
- One constant in the names module holds the pinned version. Tests check every span, attribute,
  event and metric name against it.
- A monthly check looks for new GenAI release tags and for the status of the guardrail proposal
  (#427 below). It is a scheduled Claude Code cloud routine, outside the phases, that reports and
  changes nothing. Owner: Erez Bilgory, who decides on each report whether to open an upgrade pull
  request. The product manager accepted the pin on the condition that revisiting it is easy; this
  check is that mechanism.

### Spec watch list

Changes already queued on the GenAI repository `main` (fragments in
[`changelog.d`](https://github.com/open-telemetry/semantic-conventions-genai/tree/main/changelog.d)),
not in v0.1.0. The table is a selection as of 2026-12-23 (689 was added on 2026-12-27): the changes that affect this design. Each
one needs a decision when CUGA moves the pin. The last row is an open issue, not a queued change.

| Fragment or issue | Change | Affects in CUGA |
|---|---|---|
| 676 (breaking) | `gen_ai.tool.call.result` becomes an object with `value` and `parts` | Tool result capture on `execute_tool` |
| 776 (breaking) | The inference span must be CLIENT; INTERNAL is no longer allowed | `chat` spans (already planned as CLIENT) |
| 783 (breaking) | The memory span must be CLIENT | Evolve memory spans (already planned as CLIENT) |
| 707 (bug fix) | `gen_ai.provider.name` on the CLIENT `invoke_agent` span is required only under a condition, so an external agent with an unknown provider can omit it | Outbound A2A and ACP spans in Phase 6 |
| 759 (breaking) | MCP spans and metrics set `error.type = _OTHER` when `CallToolResult.isError` is true | MCP spans and metrics in Phase 7 |
| 689 (enhancement) | New attribute `gen_ai.agent.invocation.root` on the internal `invoke_agent` span | Tells main runs from sub-agents; use it after a release |
| 655 (breaking) | New duration histogram bucket boundaries | All duration metrics |
| 678 (breaking) | Finish reason `interrupted` instead of `error` when the caller closes a stream early | Finish reasons on `chat` spans |
| 769 (breaking) | Message parts and tool definitions that the conventions do not document get `type = _OTHER`, with the provider's type in `type_original` | Content capture serialization |
| `+remove-internal-agent-request-params` (breaking) | Model request parameters are removed from the internal `invoke_agent` span; `gen_ai.request.model` stays | `invoke_agent` spans: do not add these attributes |
| 771 (breaking) | Omit properties with no value instead of setting them to null | Content capture serialization |
| `+.breaking.2` (breaking) | Tool definitions (`gen_ai.tool.definitions`) fall under the shared content-capture configuration | `capture_message_content` scope |
| Issue [#33](https://github.com/open-telemetry/semantic-conventions-genai/issues/33) (open) | Spans for evaluation results in addition to events. v0.1.0 has only the event, no evaluation span | `cuga.guard` spans of grading steps |

Also watched:

- [semantic-conventions-genai#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)
  (open): a guardrail client span and a `gen_ai.guardrail.result` event. See "Guards and reflection".
- The Python logs API still lives in the private module `opentelemetry._logs`. A rename to a public
  module changes one function (see "Errors and tool exceptions").

## Telemetry: spans and metrics

Spans use the GenAI conventions where they exist and a small `cuga.*` set where they do not (nodes, guards, hooks,
and some attributes). Every span that CUGA creates, except HTTP SERVER and spans in the registry, carries
`gen_ai.conversation.id`; where the spec does not list it for a span (for example `retrieval`), adding it is CUGA's
choice. On the proposed A2A spans, this attribute holds the A2A `contextId` (see "A2A calls"). v0.1.0 defines
`gen_ai.data_source.id`, but not for `retrieval`; using it there is also CUGA's choice. The Phase 8 plan decides its
value for a search over the agent and session collections together, and for a session collection, whose name
contains the thread ID.

Every tool, node, hook and agent span is opened before the work starts and is the current OpenTelemetry span while
it runs. Node spans come from the LangChain handler, which runs in the task of the node, so the node's code sees
them. A `chat` span takes the current OpenTelemetry span as parent, not the LangChain parent run, so a model call
inside a tool nests under it.

| Span | Kind | Covers | Main attributes | Phase |
|---|---|---|---|---|
| `execute_tool {tool}` | INTERNAL | Every tool call (see "Tool wrapper coverage") | `gen_ai.tool.name`, `gen_ai.agent.name`, and `gen_ai.transfer.*` for delegation (rules below the table); arguments and result only with capture on. The registry records a tool that it does not have as `unknown_tool`, because the requested name can be any text | 2 |
| `execute_tool execute_code` | INTERNAL | Each run of code that the model wrote (CodeAct, supervisor); the tool calls of that code nest under it | `gen_ai.tool.name` (`execute_code`), `gen_ai.tool.type` (`extension`), `cuga.sandbox.kind` (for example `local`, `e2b` or `execd`). Only with capture on: the code as `gen_ai.tool.call.arguments`, an object `{"code": ...}`, and its output as `gen_ai.tool.call.result` | 2 |
| `chat {model}` | CLIENT | Every LangChain model call of a CUGA run, through a callback handler (see "Key decisions") | `gen_ai.provider.name` (rule below the table), request and response model, `gen_ai.response.id` (missing on a streamed OpenAI chat completion, because `langchain-openai` does not pass it on), finish reasons, input, output, cache-read, cache-write and reasoning tokens; temperature, top-p, token limit, seed and reasoning level when the request sets them; for a streamed answer `gen_ai.request.stream = true` and the time to the first chunk; `server.address`, with the `server.port` that v0.1.0 requires next to it; `cuga.tools.bound_count`, because with dynamic binding (#1104) the bound tools can change on each model call; messages, `gen_ai.system_instructions` and `gen_ai.tool.definitions` only with capture on | 2 |
| `cuga.node {name}` | INTERNAL | Every LangGraph node, also CugaLite, ChatAgent and the supervisor's step | `cuga.node.name` | 2 |
| HTTP SERVER | SERVER | `POST /stream`, `/run`, `/extension/agent_query` and inbound A2A; in the registry `POST /functions/call` | Method, route, path, scheme and status code only. Not written when something in the same process already recorded the request. Proposed for inbound A2A, in Phase 6: renamed to the A2A method, with `a2a.*` attributes | 2 |
| `invoke_agent {name}` | INTERNAL | Every real run of a CUGA agent: the one that was asked (agent or supervisor), and each delegated or spawned sub-agent. Never a graph step | `gen_ai.agent.name`, `cuga.agent.id` and `cuga.agent.config.version`, each only when known (see the table below); on an agent that runs inside another agent, its own thread as `cuga.thread.id`; from Phase 5, `cuga.run.outcome` on the top-level run only. Only with capture on: `gen_ai.input.messages` (only the user's turn or the task, not the history, which is CUGA's choice) and `gen_ai.output.messages` (the final answer) | 2 |
| `create_agent` | INTERNAL | Building an ad-hoc agent for `spawn_agent` | `gen_ai.operation.name`, `gen_ai.provider.name` (`cuga`), `gen_ai.request.model` if available; instructions only with capture on. No `gen_ai.agent.name` | Later |
| `plan {agent}` | INTERNAL | The browser planner's model step only, inside its `cuga.node` span | The configured agent name, if any | Later |
| `cuga.guard {kind}` | INTERNAL | Blocking or allowing checks, and grading steps (see below) | Checks: kind, outcome, policy ID and name, and the #427-style fields below; reasoning only with capture on. Grading steps: kind and `gen_ai.evaluation.*` | 5 |
| `cuga.hook {name}` | INTERNAL | Each call of a lifecycle hook that the application implements (see "Lifecycle hooks") | Hook name, hook class, outcome; the hook's input and returned value only with capture on | 5 |
| `invoke_agent {name}` | CLIENT | Outbound A2A and ACP | `gen_ai.agent.name`; `gen_ai.agent.version` when the external agent's version is known; `gen_ai.provider.name` (see below); the Phase 6 plan decides on `gen_ai.agent.id`. The call carries the injected `traceparent` | 6 |
| `SendMessage` (the A2A method) | CLIENT | Proposed: the outbound A2A request, child of the CLIENT `invoke_agent` span | `a2a.method.name`, `a2a.message.id`, task ID and state; `gen_ai.conversation.id` is the A2A `contextId`, left out when there is none | 6 |
| `tools/call {tool}` | CLIENT and SERVER | MCP calls in the registry and CUGA's own MCP servers | `mcp.method.name`, `mcp.session.id`, `mcp.protocol.version`; FastMCP emits these itself | 2 for calls from the registry, 7 for CUGA's own servers |
| `embeddings {model}` | CLIENT | Knowledge base embedding calls | Provider, request model, input tokens | 8 |
| `retrieval` | INTERNAL | Knowledge base search | `gen_ai.data_source.id` (the collection searched), `gen_ai.retrieval.top_k`; query text and documents only with capture on | 8 |
| `search_memory`, `create_memory`, `update_memory`, `upsert_memory`, `delete_memory` | CLIENT | Evolve memory calls. `store_user_facts` maps to `upsert_memory`; the Phase 8 plan maps the others. Evolve runs as a separate service, and v0.1.0 recommends CLIENT for that | `gen_ai.memory.store.id`, `gen_ai.memory.record.count` and, for one record, `gen_ai.memory.record.id`; query text and records only with capture on | 8 |

`cuga.run.outcome` is `answered`, `blocked` (a guard stopped the run), `paused` (waits for the user, also for a
tool approval), `failed` (ended with an error) or `cancelled` (also a stream closed early). A resumed run has
its own value on its own `invoke_agent` span.

Two attributes say how a span ended. `cuga.cancelled = true`: the run was stopped, or the client left before the
answer. `cuga.end_unknown = true`: nobody reported the end, often for a model call that timed out or was cancelled;
the duration of the span is not that of the call, and the metrics do not count it.

Which agent ran, and with which configuration (on `invoke_agent`):

| Agent | `gen_ai.agent.name` | `cuga.agent.id` | `cuga.agent.config.version` |
|---|---|---|---|
| On the server | The name in the agent's stored configuration | Its ID, the same for the draft | The published version that ran, or `draft` |
| Delegated sub-agent | Its key in the supervisor's roster | — | — |
| `CugaSupervisor(name="...")` in the SDK | That name | — | — |
| `CugaAgent` in the SDK, or a spawned agent | — | — | — |

- Without a configured name, the attribute is left out and the span is called `invoke_agent`. CUGA never uses a
  constant such as "CugaAgent" as a name.
- When the graph is replaced during the checks of a turn, the span shows the agent that ran at the end. A
  configuration that cannot be read gives no name and no version.
- CUGA's own version is only in the resource attribute `service.version`.
- `cuga.agent.config.version` may still get another name after talks with the users of the traces.
- No attribute says how an agent was started: the parent span shows it. The unreleased conventions have
  `gen_ai.agent.invocation.root`, which tells main runs from sub-agents. CUGA can use it after a release.

Tool attributes:

- `gen_ai.tool.type` is `extension` for `execute_code` and for calls that the registry records. Other spans have none
  yet, because the shared wrapper does not know the type.
- Delegation carries `gen_ai.transfer.mode = return_to_caller` and `gen_ai.transfer.target.name`.
- Not planned, because each needs code for single tools: exit codes, skill names, the result count of `find_tools`,
  the language of the code, and transfer or mode attributes on `spawn_agent`.

`gen_ai.provider.name` on a `chat` span names the real provider, with the v0.1.0 value if there is one (such as
`ibm.watsonx.ai` or `azure.ai.openai`), never LangChain. If CUGA calls a gateway
and cannot know the provider behind it, it does not guess, for example from the model name. v0.1.0 requires the
attribute, asks for the best knowledge available, and accepts that the actual upstream provider may differ. So
the span names the gateway, as a documented custom value (`openrouter` or `litellm`), and `server.address` holds the
gateway's address. If CUGA is only given another address for a known provider, it cannot tell that this is a
gateway, and the span names the configured provider.

v0.1.0 requires `gen_ai.provider.name` on the CLIENT `invoke_agent` span but defines no value for a
generic A2A or ACP agent. The Phase 6 plan chooses a documented custom value, never CUGA's own model
provider.

Metrics (when `metrics = true`), all with the buckets the pinned spec defines:

| Metric | Covers | Phase |
|---|---|---|
| `gen_ai.client.inference.duration` | Model calls | 2 |
| `gen_ai.client.inference.operation.input_tokens`, `gen_ai.client.inference.operation.output_tokens` | Tokens per model call (histograms) | 2 |
| `gen_ai.client.inference.usage.*` (`input_tokens`, `output_tokens`, `cache_read.input_tokens`, `cache_write.input_tokens`, `reasoning.output_tokens`) | Tokens used (counters); cache and reasoning are subsets of input and output | Later |
| `gen_ai.client.embeddings.duration`, `gen_ai.client.embeddings.operation.input_tokens` | Embedding calls | 8 |
| `gen_ai.execute_tool.duration` | Tool calls and `execute_code` runs, which the tool name tells apart; a run includes the time of the calls inside it | 2 |
| `mcp.client.operation.duration`, `mcp.client.session.duration` | MCP calls in the registry | 7 |

Not emitted: `invoke_workflow` (the spec says not to report a runner internal to an agent), the
`gen_ai.main_agent.*` resource attributes (one CUGA server runs several agents), and the metrics
`gen_ai.invoke_agent.duration`, `gen_ai.client.invoke_agent.duration` and `gen_ai.retrieval.duration`. Any
other v0.1.0 metric that is not in the table is also not planned.

Token rules, for spans and metrics:

- `gen_ai.usage.input_tokens` is the total and includes cache-read and cache-write tokens; output
  tokens include reasoning tokens. Cache and reasoning values are subsets and are never added to the
  totals.
- When a provider reports cache tokens separately from input, CUGA adds them once. When its input
  already includes them, or LangChain has already normalized the usage, it does not.
- `gen_ai.response.model` comes from the response and is omitted when absent, never copied from the
  request.

The events concierge (a routing-decision span, meta-tools with `execute_tool` spans, and
event-triggered runs as roots) is agreed in principle; its phase is not set yet.

### A2A calls

Proposed for Phase 6: the standard spans of the v0.1.0
[A2A conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/a2a.md).
They go together with `invoke_agent`, not instead of it.

- Outbound: the CLIENT `invoke_agent` span gets a child `a2a.client` span, named after the A2A method
  (`SendMessage`), with the `a2a.*` attributes.
- Trace: CUGA passes the `traceparent`, so both sides are in one trace when the other agent supports it.
- Conversation ID: `invoke_agent` keeps CUGA's `gen_ai.conversation.id`, and the A2A span carries the other agent's
  `contextId`, as the standard says. This is the one exception to the rule that spans carry CUGA's conversation ID.
- CUGA does not send its own conversation ID as `contextId`, so today the value comes from the response, and each
  call starts a new conversation at the other agent. Using the returned ID again is
  [#1319](https://github.com/cuga-project/cuga-agent/issues/1319).
- Inbound: the HTTP SERVER span is renamed to the A2A method and gets the A2A attributes. There is no extra span.
  Here `contextId` is already CUGA's own conversation ID.
- CUGA's older A2A fallback (`A2AProtocol`) does not send standard A2A messages, so it gets no A2A span.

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

Each grading step also writes `gen_ai.evaluation.result`, with the same attributes, in two forms. A backend that
reads both must not count the result twice.

- The standard form is a log record. It goes through the same function as the tool exception record (see "Errors
  and tool exceptions"), so it is written only when the host application has set up OTel logging. As the spec asks, it is parented to
  the span of the evaluated operation when that context is available; otherwise it carries
  `gen_ai.response.id` when known.
- A span event with the same name, on the span it grades: the top-level `invoke_agent` for answer grading.
  This is CUGA's choice, for backends that receive only traces. It is not possible once that span has ended.

LLM calls, sub-agents and tools inside a check get their normal spans (`chat`, `invoke_agent`,
`execute_tool`). When planning Phase 5, the architect classifies each CUGA node into one of the
two groups, including the other checks in scope (tool approval and human-in-the-loop waits,
context summarization, NL auto-continue classification, and the filesystem and shell guards).

### Lifecycle hooks

Phase 5 adds one `cuga.hook {name}` span per hook object and call, for the nine hooks in `HOOK_NAMES`
(`src/cuga/backend/hooks/registry.py`). It reuses the existing `_traced` and `_implements` functions, so a
hook that the application does not implement gets no span.

- Parent: for `before_tool_call` and `after_tool_call`, the `execute_tool` span of that call. For the
  others, the span that is current when the hook runs. `after_llm_call` is called from a LangChain
  callback, so the Phase 5 plan checks its parent.
- Always recorded: hook name, hook class and outcome (`observe`, `inject`, `note`, `block`, `followup`,
  `answer` or `rewrite`). The returned value (message, answer, details) and the hook's input are content,
  so they are recorded only with `capture_message_content = true`.
- A hook that fails: its span is ERROR with `error.type` and has no outcome. The run goes on, and no
  other span is marked.
- A hook that blocks a tool call: the hook span has outcome `block` and is not an error. Proposed: the
  `execute_tool` span is ERROR with `error.type = HookBlocked`, because the block is raised through the
  tool wrapper. The tool itself did not run.

### Tool wrapper coverage

Phase 2 adds one line to the existing wrapper `counted_tool_call` (`cuga_lite/tracking/tracker.py`) instead of
adding a second wrapper. It sits where the agent's tools are handed to the code executor and to function calling. A
call that the wrapper itself refuses, when a call budget is spent, gets no `execute_tool` span.

These paths do not pass the wrapper:

- Tools called from an E2B sandbox: the registry records them in the same trace.
- Tools that a ToolGuard check calls, and the chat agent's own tools: the LangChain handler records them. A tool
  that the wrapper already recorded is not recorded again, unless its LangChain name differs from its CUGA name.
- Filesystem and shell tools that run inside a remote kernel (execd): no span of their own, they are part of the
  code run. They only charge the call budget through `counted_tool_call`.
- The events concierge (`src/cuga/backend/events/concierge.py`): later.

Other known limits: a run of the graph itself (`agent.graph.ainvoke`) and model calls outside LangChain give no
spans. In an execd sandbox, a context variable that one tool sets is not visible to the next tool of the block.

### Errors and tool exceptions

Every failed span: ERROR status and `error.type`. The exception message and stack trace are recorded only with
content capture on, so CUGA does not use the SDK's `record_exception()` as is, because it always records both.
`error.type` is the name of the exception class or a fixed word (such as `tool_error`, `agent_error` or `timeout`),
and `_OTHER` for a class that generated code defines. Cancellation, ACP permission pauses and tools paused for a
user interaction are not errors.

Decision for tool exceptions (2026-12-20): both signals. The trace is the main one: it always holds the
tool failure and the evaluation result, also without logs. Phase 2 brings the span part, Phase 5 the log record.

- A tool that raises gives its `execute_tool` span ERROR status, `error.type` and the classic `exception` span
  event (type always; message and stack trace only with capture on). Other failed CUGA spans do the same.
- From Phase 5, CUGA also writes the `gen_ai.execute_tool.exception` log record (severity WARN, number 13).

Both log records, this one and `gen_ai.evaluation.result`, go through the global OpenTelemetry logs
API. CUGA writes them only to a logger provider that the host application has already set up. CUGA sets up
no log provider and no log export, now or later. The logs API call is isolated in one function, because the Python logs API still lives
in `opentelemetry._logs`.

Reason for both signals: core semantic conventions v1.45.0 (the version v0.1.0 builds on) already
deprecate exceptions as span events in favor of log records, but some trace backends may not accept
OTel logs. This departs on purpose from the core
[recording errors](https://github.com/open-telemetry/semantic-conventions/blob/v1.45.0/docs/general/recording-errors.md)
page, which does not recommend recording the same exception more than once. The transition variable
`OTEL_SEMCONV_EXCEPTION_SIGNAL_OPT_IN` is not read.

Out of scope for now, with no decision: the other v0.1.0 exception events, such as
`gen_ai.client.inference.exception` and `gen_ai.invoke_agent.exception`.

### Content at export

CUGA's provider is global, so spans of libraries in the process go through it too. CUGA's own provider exports
all of them and drops none. The filter covers attributes, events, links and status descriptions, not span
names and not metrics.

With content capture off:

- FastMCP, the MCP SDK and the A2A SDK write spans as soon as a provider exists. Their spans keep only the
  attributes on an allowed list, such as tool and method names, error types and the MCP session ID.
  Everything else is held back, numbers too. What the application or LiteLLM writes on a FastMCP span is held
  back too. The cost: a useful new attribute is missing until someone adds it to the list.
- All other spans, also those of tracing products that a developer turns on (LiteLLM, LangSmith, Langfuse),
  lose the known attributes for prompts, answers, tool data, request headers and exception text, and the user
  data that these products write. Under `llm.*`, `langfuse.*` and `langsmith.*`, only names known to be safe
  pass. A new attribute under any other name can pass.
- CUGA's conversation and thread IDs stay, and so do the thread IDs that LangSmith and Langfuse write.
  LiteLLM's call metadata is removed, also a thread ID in it. Spans of the first group keep only the MCP
  session ID.
- Span names always stay, also the resource address that FastMCP puts in a name for a mounted server
  ([#1309](https://github.com/cuga-project/cuga-agent/issues/1309)). The caller can choose some names and IDs,
  so they should not hold private text.

With content capture on:

- All span content passes, up to `max_content_length`. In the messages that CUGA records, the limit cuts the
  text inside each message. In library spans, a JSON text that is cut is no longer valid.
- CUGA records at most 500,000 characters for one value (a result, a parameter list, the messages of one model
  call), less when it has many entries. The start stays, and `...[too large to record]` shows the cut. Of a long
  conversation the newest messages stay.
- In CUGA's own spans, values under a list of credential names (such as `api_key`, `password`, `authorization`),
  bearer tokens and passwords in URLs become `***`. This is best effort: a credential under another name, or as
  plain text, is sent.
- Apart from `max_content_length`, library spans are sent as the library wrote them. LiteLLM's raw request span and
  LangSmith copy the headers that a developer adds with `extra_headers`, not the normal API key. CUGA's own
  spans never hold request headers. A warning at startup says that content is exported.

Tools that analyze runs, for example to judge answers or to group runs by task, need capture on and no length limit
from the setting (`max_content_length = 0`): they read the user's turn, the answer and the complete tool
definitions. This setting sends personal data, and possibly credentials in added headers, to the backend. The
default stays off.

A provider that CUGA reuses, from the host app or from a library that started first, is not filtered: its
owner controls the export.

"One tracing backend at a time" still applies to what CUGA itself starts: `tracing` has one value.

### Tools paused for a user interaction

A tool that pauses the run for a user interaction (#1256, already on `main`) is not an error:

- Its one `execute_tool` span ends at the pause with unset status and `cuga.tool.paused = true`; no result is
  recorded. Phase 4b adds `cuga.interaction.id` and `cuga.interaction.kind`. Today the ID is created only after
  the tool call has ended, so Phase 4b has to create it before the span ends.
- In a delegated or spawned agent, which cannot pause, the interaction is refused after the tool has run. Its
  span shows the pause, and the graph step that refuses it is ERROR.
- The pause is raised as an internal exception (`BlockPause`). It gives no `exception` event and no
  exception log record. An `execute_code` span around the tool also ends without an error.
- The wait has no span, because it can last for hours and outlive the process.
- From Phase 4b, the resumed run has its own `invoke_agent` span in the same trace, with the same
  `gen_ai.conversation.id` and `cuga.interaction.id`, and `cuga.interaction.status` (resolved, cancelled
  or expired). The tool is not called again, so there is no second `execute_tool` span.
- A user interaction is not a check, so it gets no `cuga.guard` span.

How the trace continues (Phase 4b). This is proposed for now, and will be checked again with the users of the traces:
some tools treat a trace as complete when no spans arrive for a while.

- At the pause, CUGA saves the W3C trace context of the paused run's `invoke_agent` span next to the
  pending interaction, which is already in the checkpoint (`hitl_action.additional_data.tool`, written by
  `interaction_action` in `user_interaction.py`).
- On resume, after `check_resume`, CUGA reads the context and opens the resumed `invoke_agent` span as a
  child of the original one. In `stream()` that check runs inside the traced call today, so Phase 4b moves
  it before the span opens, together with the resume claim that stops two resumes from running at once.
- The context includes the sampling flag, so with the default parent-based sampler the resumed part is
  sampled exactly when the paused part was.
- If the saved context is missing (paused by an older version or with native OTel off), the resume starts
  its own trace. The conversation ID and the interaction ID still connect the two.
- If the host has its own active span at resume, the resumed span keeps the original trace and carries a
  span link to the host's span.
- The saved context is a new optional key in a stored JSON value. The Phase 4b pull request must follow the
  schema rule in AGENTS.md: a `Data migration` section and a test with an old checkpoint.
- A tool-approval resume (`action_response`) follows the same rule, so that both kinds of pause behave alike. Over
  HTTP, `invoke_agent` continues the paused trace and links to the SERVER span of the resume request, which stays in
  the trace of its incoming `traceparent`. User interactions resume only through the SDK today.

## Dependencies

Phase 1 adds an optional `cuga[otel]` extra with `opentelemetry-sdk` and
`opentelemetry-exporter-otlp-proto-http`. It installs nothing new today, because `langfuse`, a core
dependency, already requires both. The extra states what native OTel needs and sets the minimum versions.
`opentelemetry-api` is already a direct dependency with a security floor.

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

About 3,300 non-test lines in total. Phase 1 is merged, and Phase 2 is in review as the base for the rest. Proposed:
the remaining phases are built now, on top of #1316, and merge after a test with real users of the traces.

A phase is split into several pull requests where that helps a reviewer understand and verify it, not by a line
limit. Phase 2 is one pull request and includes the former Phases 3 and 4a and the registry part of Phase 7: apart,
they would give split traces. The other phases keep their numbers; 4b is separate because it changes stored data.
Each phase gets its own detailed plan before its code starts, and each is verified with unit tests and with observed
behavior against a real collector. Unit tests go in `tests/unit/otel/` with `@pytest.mark.unit` (CI job `unit-b`). An author may have at most 5 open pull
requests, drafts included (AGENTS.md).

| Phase | Status | Scope | Size (non-test lines) | Gate before merge |
|---|---|---|---|---|
| 1 | Merged (#1303 to #1306) | Foundation: `tracing` with `off` and `otel`, the temporary conflict check (both adapted to #1291, whichever merges first), `[observability.otel]`, provider setup, content policy, name constants with the pinned version, facade, rule for a settings reload, E2B Langfuse fix (merged in #1303), `cuga[otel]` extra, collector CI job, AGENTS.md notes | ~600 (code, settings, docs, CI job) | Nothing exported by default; `tracing = "otel"` starts only native OTel, and an unknown value stops startup; `otel` with an old switch on stops the SDK and the server with a clear error (until #1291); with `tracing = "off"` the old switches work as before; after a reload, the startup value of `tracing` stays and a change is logged; a span and a metric reach a real collector; the resource carries the version and, when set, the tenant and instance IDs; no known content attribute or exception message leaks in spans with capture off, also not in library spans (test with a failing MCP call and with content written onto an active span); spans of other tracing products are exported, without their known private attributes when capture is off; spans of FastMCP, the MCP SDK and the A2A SDK then hold only allowed attributes; a server stopped with SIGTERM sends the waiting data within its limit; the E2B Langfuse change and the service-name change are tested |
| 2 | In review (#1316) | One turn as one trace: `execute_tool` and `execute_code` spans, model calls, graph steps, agents and entry points (SERVER root, `invoke_agent`, conversation ID, nesting of delegation and spawn), the registry and the `traceparent` through E2B, metrics for model and tool calls | ~1,800, of which ~100 outside the `otel` package | See "Phase 2 gates" below |
| 4b | Next, on top of #1316 | Pause and resume (human-in-the-loop): trace context saved in the checkpoint, with a `Data migration` section | ~100 | See "Phase 4b gates" below |
| 5 | Next, on top of #1316 | Guards, evaluation results of grading steps (span attributes, span event and log record), the log record for tool exceptions, `cuga.run.outcome`, and lifecycle hooks | ~200 | Guard spans with outcome; one span per implemented hook call, under the right parent; no hook input or returned value with capture off; a failing hook gives an ERROR hook span and the run goes on; a blocked tool call shows the block on both spans; evaluation results visible on the `cuga.guard` span and as an event on the graded span, without OTel logging; both log records reach a logger provider that the host has set up, and without one CUGA creates none; the explanation only with capture on; one test per value of `cuga.run.outcome`; each node classified as guard or grading step |
| 6 | Next, on top of #1316 | Outbound and inbound A2A and ACP, propagation, ACP stdio setup, the standard A2A client span and A2A attributes on the inbound SERVER span | ~220 | The trace ID survives a hop; one `SendMessage` span under `invoke_agent` per outbound A2A request, with the other agent's `contextId`; CUGA's conversation ID is not sent; no extra span inbound |
| 7 | Next, on top of #1316 | The rest of the registry and MCP: setup in CUGA's own MCP servers, MCP metrics | ~150 | Agent, registry and MCP server spans in one trace |
| 8 | Next, on top of #1316 | Knowledge retrieval and embeddings, Evolve memory spans (CLIENT), docs | ~220 | Retrieval spans with the data source, and memory spans with the store and the record count; query text, documents and records only with capture on |

Phase 2 gates:

- One trace per user turn without a pause, through the server, the registry and code in a sandbox; a caller's trace
  is continued, and a malformed `traceparent` starts a new one.
- One `invoke_agent` span per real agent run and `cuga.node` for every graph step, the same through the server and the
  SDK. One top-level `invoke_agent` span also with lifecycle hooks and with a stream closed early. Afterwards the caller has
  its own current span again.
- No second request span when the host already records the request in the same process.
- Exactly one `execute_tool` span per call for each tool source, also in parallel and through the registry; the
  known limits are listed. A refused call gives no span. A tool call or model call inside a tool nests under it.
- One `execute_code` span per run of the model's code; a function-calling turn gives none.
- Raised and returned errors, and failed and timed-out code, are ERROR; pause and cancel are not.
- `chat` spans with tokens; cached tokens are not added twice; the bound tool count follows dynamic binding; behind a
  gateway the provider is not guessed. A LangChain call of the host app outside a CUGA run gives no span.
- No content unless capture is on. With capture on, the top-level span holds the user's turn without the history, and
  the final answer; planted credentials are replaced; a very long conversation keeps its newest messages.
- The name, ID and configuration version are those of the agent that ran. An agent without a configured name has no
  `gen_ai.agent.name`, and no span of CUGA's own agents has a `gen_ai.agent.id`.
- With tracing off, nothing changes. Only the `otel` package imports OpenTelemetry or asks whether tracing is on
  (except in the existing Langfuse code).

Later, not in Phase 2 and without a phase yet: the `create_agent` span and the span link for background agents;
the `plan` span and the evaluation script; the conversation ID on
registry spans (until then they are found through the trace); `gen_ai.agent.description`; `gen_ai.prompt.name`; `gen_ai.tool.call.id`, only when the model sent it; the other tool
types (`datastore` for `find_tools` and knowledge tools, `function` for Python, LangChain and shell tools); and the
`gen_ai.client.inference.usage.*` counters.

Phase 4b gates:

- A resume after a paused tool, also after a restart, continues the same trace with the interaction ID
  and status and no second `execute_tool` span.
- A resume from an old checkpoint works and starts its own trace.
- A resume after a tool approval does the same. Over HTTP with a new `traceparent`, it keeps the paused trace and
  links to the SERVER span of the resume request.

## Feedback on #1189 and changes since the issue

The issue has a review from CodeRabbit, which called the plan sound and asked for three refinements,
and a comment from roy-tong (2026-12-13):

| Feedback | Where the design stands |
|---|---|
| roy-tong: record the resolved response model, and keep provider cache attributes separate so they never blend into wrong spend numbers | Adopted: `gen_ai.response.model` comes only from the response, and cache tokens are separate subsets of input (see the token rules in "Telemetry: spans and metrics") |
| CodeRabbit: pin the right conventions: GenAI and MCP now live in a separate repository, so core v1.45.0 alone is not a clear pin | Decided: pin GenAI v0.1.0 with a monthly check (see "Semantic conventions version") |
| CodeRabbit: define who owns the tracer and meter providers, including shutdown | Decided. If the host app set a provider, CUGA uses it, adds no exporters and leaves shutdown to the host. Otherwise CUGA creates both, makes them global, and the OTel SDK flushes and shuts them down at process exit. A server stopped with SIGTERM sends the waiting data itself (see "Risks") |
| CodeRabbit: test end to end: async context, no duplicate spans, no content or exception-message leaks with capture off | No leaks with capture off is a Phase 1 gate against a real collector. Duplicate spans and async context are Phase 2 gates |

Where the design now differs from the #1189 text (the issue description is updated after the review):

- Switch: `[observability] tracing = "otel"` instead of `[observability.otel] enabled`. The conflict error with
  OpenLit and Langfuse is only temporary, until #1291 lands.
- Pin: GenAI v0.1.0 instead of core v1.45.0.
- Content length: the issue says each value is truncated to `max_content_length`. The decision is
  unlimited by default (`0`), with a 256-character minimum when a limit is set.
- Protocol: export is `http/protobuf` only. Other protocols log a warning.
- Service name: in native mode the CUGA setting wins over `OTEL_SERVICE_NAME`, if CUGA creates the provider.
- Metric names: the issue lists `gen_ai.client.token.usage` and `gen_ai.client.operation.duration`.
  v0.1.0 removed the first and no longer uses the second for model and embedding calls. See the
  metrics table for the new names.
- New since the issue: evaluation results of grading steps (`gen_ai.evaluation.*` span attributes and
  `gen_ai.evaluation.result` as a span event and a log record), the `gen_ai.execute_tool.exception` log record for
  tool exceptions, the `create_agent` span for ad-hoc agents (later), the `execute_tool execute_code` span,
  `cuga.run.outcome`, `cuga.agent.id` and `cuga.agent.config.version`, the `cuga.hook` spans, and a resumed run that continues the paused run's trace.

## Feedback from a trace analysis tool

A tool that analyzes agent traces also gave feedback. It reads only traces, skips spans without a standard
`gen_ai.operation.name`, and needs the text of the request to recognize the kind of task.

| What it asked for | What this design does | Why |
|---|---|---|
| Sandbox as a tool, scores also on the run, request and answer with capture on, call IDs and tool types, real provider, knowledge and memory sources, run outcome | Adopted, in different phases; call IDs and most tool types come later | See "Telemetry: spans and metrics" and "Content at export" |
| `invoke_agent` for every graph step that does agent work, including the final answer step | Not adopted. Proposed: only real agent runs are `invoke_agent`; every graph step is `cuga.node`, for every entry point | v0.1.0 has no span for a graph step. The steps are parts of one agent run, so the trace would show more agents than ran |
| One fixed name for all spawned agents | Not adopted. A spawned agent has no name; its parent span `execute_tool spawn_agent` shows how it was started | See "Key decisions" |
| `gen_ai.agent.version` on the top-level run, with the version of the agent's configuration | Proposed under another name: `cuga.agent.config.version` | v0.1.0 removed the attribute from internal agent spans. The value itself is useful |
| Names that are not in a release yet, such as `gen_ai.agent.invocation.root` | Not used before a release | They can still change before a release |
| A new, linked trace after a pause, because the tool treats a trace as complete after 30 seconds without spans | Proposed for now: continue the same trace. To be checked again with the users of the traces | A resume belongs to the same user turn (see "Tools paused for a user interaction") |

## Risks

| Risk | Mitigation |
|---|---|
| The GenAI conventions are in Development status and can rename attributes | Tracing stays experimental, with no promise about names. All names live in one module with one pinned version; the monthly check reports new releases; the spec watch list tracks queued breaking changes; the release notes list each change |
| With content capture on and no limit, some collectors or vendors may reject large spans, for example spans with big tool results | `max_content_length`; document it, and that a limit also cuts what analysis tools read |
| Setting the global provider is final for the process; a reused host provider brings its own sampler and exporters | Documented behavior; host apps keep control |
| Context is lost across sync tools, async generators and detached spawned agents | Explicit context passing; a detached agent keeps the context of the tool that started it; covered by phase gates |
| FastMCP, the MCP SDK and the A2A SDK write their own spans, outside CUGA's control and without any opt-in. Their error text can quote the input, for example in a validation error | Accept the spans, nest them under CUGA's, and send only allowed attributes with capture off. Error text is not on the list |
| LiteLLM (its OpenTelemetry callback) and LangSmith (its OTel mode) write their own spans once someone turns them on, and then include content by default. Their switches (`litellm.turn_off_message_logging` or `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT`; `LANGSMITH_HIDE_INPUTS` and `LANGSMITH_HIDE_OUTPUTS`) do not cover error text | The filter at export works independently of these switches. CUGA does not change the libraries' settings |
| With content capture on, a library span can hold a credential that a developer passes in the headers of a model call (`extra_headers`, recorded by LiteLLM and LangSmith) | Accepted. Capture is off by default; the settings text and a warning at startup say so |
| The same model call can appear twice, once from CUGA and once from such a library | Accepted; the instrumentation scope tells them apart |
| With content capture off, a span can still send private text under an attribute name that the filter does not know: from a library outside the allowed-list group that CUGA does not know, or from a newer version of LiteLLM, LangSmith or Langfuse that uses a new name outside `llm.*`, `langfuse.*` and `langsmith.*` | Accepted. Tests run the known libraries against a real collector and search everything that arrives, so a leak shows when CUGA updates the library. Users get the fix with the next release |
| Metrics that a library records through the global meter provider leave as the library wrote them, also with content capture off. They can hold the model provider's response headers, and user and tool data from the call metadata | Accepted. LiteLLM records metrics only when a developer turns them on. The settings text says so |
| With an unreachable collector, the process can take seconds to tens of seconds to exit, because the OTel SDK tries to send the last data | Documented; a shorter `OTEL_EXPORTER_OTLP_TIMEOUT` helps |
| A server stopped with SIGTERM can lose the last data, because the process ends without the SDK's exit handler | At the end of its shutdown, the server sends the waiting data for at most 1.5 s. Known limit: `cuga start` ends the process after 3 s, so when an answer still streams, the data is lost ([#1307](https://github.com/cuga-project/cuga-agent/issues/1307)) |
| Startup cost | The facade imports only the standard library; a test checks that no exporter or metrics SDK loads on import |
| Open PR #1291 adds the same `tracing` setting and can change, be late or not merge | Phase 1 does not wait for it; `tracing` is experimental until then, and Phase 1 follows #1291 if the name or shape changes. If #1291 never merges, the conflict check stays |
| A resumed `invoke_agent` span can start hours after its parent ended. Some backends and tail samplers treat the trace as finished by then, so the span may show late or be sampled separately | Documented; the conversation ID and the interaction ID still find both parts |
| The remaining phases are built before users have worked with the first traces, so some of it may have to change | They merge only after a test with real users of the traces, and #1316 merges first |
| The new CI job needs Docker on GitHub runners | The job fails instead of skipping when the collector cannot start, so a broken setup is visible |
| The Python logs API is private (`opentelemetry._logs`) and may move | The call is isolated in one function |
| Without OTel logging in the host application, there are no log records for tool exceptions and evaluations | Intended; the span always carries the error and the evaluation result |

## Open questions for the reviewers

The rows marked "Proposed" in "Key decisions" are for the review meeting to confirm or change. These points stay open
after it, because they need the users of the traces:

1. Is `cuga.agent.config.version` the right name for the version of an agent's configuration?
2. After a pause, is the same trace easier to use than a new, linked one? This is for user interactions and for tool
   approvals.
3. Which users test the remaining phases before they merge, and what must work for them?

## How to continue

- Where the decision is recorded: after the review meeting, the outcome (the confirmed proposals, answers to the open
  questions and any changed decision) is written as a comment on
  [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), and the #1189 description is
  updated to link this document and the differences listed above. Update this document in the same
  way, so it stays the single current design. Then change the #1189 label to `design-review: done` and
  link the decision comment in the description.
- What a new owner does first:
  1. Read this document and the decision comment on #1189.
  2. Check the spec: a newer GenAI release than v0.1.0, and the state of #427. If either changed,
     update "Semantic conventions version" and the watch list before planning.
  3. Check the state of #1316, the base of the remaining phases. Get a detailed plan for each of them (with
     acceptance criteria and a test plan), approved before its code starts.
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
- [A2A specification, 3.4.1: context identifiers](https://a2a-protocol.org/latest/specification/#341-context-identifier-semantics)
- The design-review rules in `.claude/skills/cuga-contributor-workflows/labels.md`
