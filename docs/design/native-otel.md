# Native OpenTelemetry for CUGA — Design

Updated: 2026-12-30, after the design review meeting.
Issue: [#1189](https://github.com/cuga-project/cuga-agent/issues/1189), epic
[#1188](https://github.com/cuga-project/cuga-agent/issues/1188).
Decisions of both sides: [review](https://github.com/cuga-project/cuga-agent/issues/1189#issuecomment-8044500531),
[meeting](https://github.com/cuga-project/cuga-agent/issues/1189#issuecomment-8146296766),
[answers after the meeting](https://github.com/cuga-project/cuga-agent/issues/1189#issuecomment-8211866628).
One-page overview: [`docs/design-reviews/native-otel/index.html`](../design-reviews/native-otel/index.html).
GitHub shows only its source, so download it and open it in a browser.

## Summary

CUGA can send traces and metrics to any OpenTelemetry backend. This is off by default and experimental. One turn of a
user is one trace: the request, the agents, their important steps, model calls, tools, checks and errors. All turns of
a conversation have the same conversation ID. The names follow the OpenTelemetry conventions for generative AI (GenAI)
and MCP.

### Status

| # | Part | Status |
|---|---|---|
| 1 | Setup, settings, content off by default, filter for spans of libraries | **Merged**: #1303, #1304, #1305, #1306 |
| 2 | One turn as one trace: requests, agents, steps, model calls, tools, code runs, the registry | **In review**: [#1316](https://github.com/cuga-project/cuga-agent/pull/1316) |
| 3 | Policy checks, reviews, lifecycle hooks; user ID; known key formats | **Built**, not in a pull request |
| 4 | Pause and resume | **Built**, not in a pull request |
| 5 | Outside agents (A2A, ACP), REST tools, the rest of MCP | **Built**, not in a pull request |
| 6 | Knowledge, memory, spawned agents (`create_agent`) | **Planned**, no code |
| 7 | Examples: a local collector and a Helm chart | **Planned**, no code |

The numbers in this document are the parts of this table. "Built" code can still change in its review. The page for
operators, `docs/readme/opentelemetry.md`, comes with #1316. It has all details and known limits; this document has the
design and the reasons.

## Goals

Someone can follow a turn from its start to the answer, see which agent and which configuration ran, what it did, and
how it ended. The trace continues in other processes and other agents.

Out of scope: dashboards, a migration for Langfuse users, cost attributes, audit logs for compliance (#254, #381), and
the removal of OpenLit or Langfuse.

## How it fits together

An example of a turn on the server. The number is the part that adds the span.

```text
POST /stream                                                                 SERVER   2
└── invoke_agent {agent}                                                              2
    ├── route                                                                         2
    ├── cuga.node CugaLite                        the loop of the agent               2
    │   ├── prepare_context                       tools and prompt                    2
    │   │   └── policy_check                      the question                        3
    │   ├── chat {model}                                                     CLIENT   2
    │   ├── policy_check                          the code, before it runs            3
    │   ├── review pre_execute_verify                                                 3
    │   │   └── chat {model}                                                 CLIENT   2
    │   └── execute_tool execute_code                                                 2
    │       ├── execute_tool {tool}                                                   2
    │       │   ├── run_hook before_tool_call                                         3
    │       │   └── POST /functions/call          the registry process       SERVER   2
    │       │       └── tools/call {tool}         written by FastMCP         CLIENT   2
    │       └── execute_tool delegate_to_{agent}                                      2
    │           ├── invoke_agent {agent}          a sub-agent                         2
    │           └── invoke_agent {agent}          or an outside agent        CLIENT   5
    │               └── SendMessage               only for A2A               CLIENT   5
    ├── policy_check                              the answer                          3
    └── prepare_final_answer                                                          2
```

- **Entry points.** On the server, `invoke_agent` is below the span of the request. In the SDK and in ACP over stdio,
  it is the first span of CUGA.
- **The caller's trace.** CUGA continues the trace of a caller that sends a W3C `traceparent`. If the caller did not
  sample the trace, the turn has no spans.
- **A request that is already recorded.** When the application around CUGA records the request, CUGA uses that span and
  adds none.
- **Function calling.** The model chose the tools, not code, so there is no `execute_code` span. The tools are directly
  below the loop.
- **The registry** continues the trace. It writes an `execute_tool` span only when the caller has none, so a call is
  recorded once. An E2B sandbox sends no spans, because that would need the credentials of the collector next to code
  that the model wrote. The registry records its tool calls.
- **Hooks that send the agent back to work** do not add a second `invoke_agent` span.

## What is recorded

### Steps

CUGA records only listed steps. The rule: record a step if it can change the agent's behavior, information, context or
flow, and its result can differ between runs. Do not record a wrapper whose content is already recorded. Every other
graph step gives no span, and its children are below the nearest recorded step.

| Span | What it is | Part |
|---|---|---|
| `cuga.node CugaLite`, `cuga.node CugaSupervisor` | The loop of an agent or a supervisor | 2 |
| `prepare_context` | Prepares the tools and the prompt | 2 |
| `route` | Chooses which part of CUGA continues | 2 |
| `plan {agent}` | The planner of the browser agent | 2 |
| `prepare_final_answer` | Makes the final answer | 2 |
| `policy_check` | Checks the policies | 3 |
| `review {name}` | Judges what the agent did | 3 |
| `run_hook {hook}` | One call of a lifecycle hook of the application | 3 |

These spans have the kind INTERNAL. All except `cuga.node` have the name of the step in `gen_ai.operation.name`. The
standard defines only `plan`; it allows own values for the others. Steps of the graph also have `cuga.node.name`.

### Agents

One `invoke_agent` span is one real run of an agent: the agent that was asked, and each delegated or spawned
sub-agent. A step of a graph is never an `invoke_agent` span, on the server and in the SDK alike. So counting these spans
counts agent runs. To count turns of users, take only the outermost ones and leave out those with the outcome `paused`.
One known exception: a user who sends a new message instead of answering an approval request. That turn can be `paused`
although the agent answered ([#1333](https://github.com/cuga-project/cuga-agent/issues/1333)).

| Agent | `gen_ai.agent.name` | `cuga.agent.id` | `gen_ai.agent.version` |
|---|---|---|---|
| On the server | The name in its stored configuration | Its ID, the same for the draft | The published version that ran, or `draft` |
| Sub-agent of a supervisor | Its key in the supervisor's roster | Its ID, if it is a stored agent | The stored version, or `draft` |
| `CugaSupervisor(name="...")` in the SDK | That name | — | — |
| Any other agent, also a spawned one | The default name | — | — |

The default name is `CugaSupervisor` for a supervisor that the application starts, and `CugaAgent` for every other
agent. CUGA's own version is only in `service.version`. No attribute says how an agent was started: its parent span
shows it.

### How it ended

`cuga.outcome` is the one attribute for how something ended. It never holds the answer or the reason of a block.

| On `invoke_agent` | Meaning | Error |
|---|---|---|
| `answered` | The agent gave an answer | No |
| `paused` | It waits for the user | No |
| `blocked` | A policy stopped it, or the user denied an approval | No |
| `cancelled` | It was stopped, or the client left before the answer | No |
| `step_limit` | It used all its steps | **Yes** |
| `failed` | An error ended it | **Yes** |
| `unknown` | Nobody reported an answer, an error or a pause | No |

- An error has the status ERROR and `error.type`.
- A tool call or a code run has `cuga.outcome` only when it was `paused`, `cancelled` or `blocked`. None of these is an
  error.
- A policy check, a review or a hook that is stopped has the outcome `cancelled`, if it has a span.
- On a call that LangChain reports, such as a model call, `unknown` means that nobody reported its end, often because it
  timed out. Its duration is not that of the call, and the metrics do not count it. For an outside agent, `unknown`
  means a state that is not an end.

### Tools and code

Every tool call that passes the shared wrapper `counted_tool_call` is one `execute_tool {tool}` span, for all kinds of
tools and without code in the tool. Each run of code that the model wrote is `execute_tool execute_code`, with
`cuga.sandbox.kind` (`local`, `e2b` or `execd`).

- A tool fails when it raises, or returns `{"error": ...}` or `{"status": "exception"}`. An error that a tool returns as
  ordinary text looks successful.
- `gen_ai.tool.type` is `extension` for code runs and for calls that the registry records. Other spans have none.
- A delegation has `gen_ai.transfer.mode` and `gen_ai.transfer.target.name`.
- The registry records a tool that it does not have as `unknown_tool`, because the requested name can be any text.

### Model calls

Each LangChain model call of a CUGA run is one `chat {model}` span of the kind CLIENT.

- It has the provider, the requested and the answering model, tokens, finish reasons, request parameters and the server
  address, each when it is known. `cuga.tools.bound_count` is the number of tools that the model was offered.
- `gen_ai.provider.name` is LangChain's name for the provider, changed to the standard value. For the gateways that
  CUGA knows, it does not guess the provider behind them: the value is `openrouter` or `litellm`. When a known provider
  only gets another address, CUGA cannot tell that this is a gateway. The span then names the configured provider, and
  `server.address` shows the address. The exception is MiniMax: CUGA knows its address and records `minimax`.
- `gen_ai.response.model` comes only from the response.
- The output message has the thinking of the model too. CUGA reads it from the content blocks `thinking`, `reasoning`
  (also OpenAI's summary) and `reasoning_content` (Bedrock Converse), and from the fields `reasoning_content`,
  `reasoning` and `thinking_blocks` beside the content. A refusal is read from the block or the field `refusal`, a tool
  call that is not valid from LangChain's `invalid_tool_calls`. Of any other block without a text, only the type is
  recorded. The next calls do not repeat what is not in the content. `finish_reason` is optional in the conventions, so
  it is missing when the provider gives none, and in the answer of an agent.
- Input tokens include cached tokens, and output tokens include reasoning tokens. The separate counts of these are
  subsets and are never added again.
- The agent's own model calls are directly below its loop. Those of a check, a review or a hook are below that span.
  Until part 3 is there, the model calls of a review look like the agent's own. So parts 2 and 3 belong in the same
  release.

### Policy checks, reviews and hooks (part 3)

**Policy checks.** Every check that ran gives a `policy_check` span, also when nothing applied. A normal turn has one for
the question, one for each block of code, and one for the answer. A tool that has a guard has one below its call. No span
means that nothing was checked, for example because policies are off.

- Attributes: `cuga.policy.name`, `cuga.policy.id`, `cuga.policy.type`, `cuga.policy.stage` (`input`, `tool` or
  `output`). The ID tells policies with the same name apart. It comes from the `policy_id` in the SDK, the `id` in a policy
  file, or the UI, which sets it once. Without `policy_id`, the SDK makes a random ID each time the policy is added;
  without `id`, the ID is made of the type and the file name. A check in which no policy applied has no name and no ID,
  with one exception: a failed check for tool approvals pauses for the user as `Tool approval check failed`
  (`tool_approval_check_failed`).
- `cuga.policy.confidence`: how sure the match is. It is only a number, so it is recorded without content too. The
  reasoning can hold text of the user, so it is only in `output.value`, with content on.
- `cuga.outcome`: `matched`, `applied`, `blocked`, `approval_required`, `approved`, `denied`, or `no_match`.
- More decisions of the same check are events with the name `cuga.policy.decision`. The user's answer to an approval
  request is a short check of its own.
- A check that failed is an error and never `no_match`.
- A tool call that a policy, a guard or a hook blocks is `blocked`, not an error.

**Reviews** use the standard names for evaluations.

| `gen_ai.evaluation.name` | What it judges | `gen_ai.evaluation.score.label` |
|---|---|---|
| `pre_execute_verify` | Code, before it runs | `ok`, `revise` or `unknown` |
| `reflection` | The result of a code run | None: it gives advice, not a verdict |
| `auto_continue` | A text answer of the agent | `finalize`, `continue` or `retry` |

- The result is on the review's own span: as attributes and as the standard event `gen_ai.evaluation.result`. The span
  has a link to the model call or the code run that was judged. The standard puts the event on the judged span, but that
  span has already ended and takes no more events.
- After the user approved the code, its `pre_execute_verify` has no link: the model call that wrote the code is in the
  trace of the paused run.
- There is no `gen_ai.evaluation.score.value`, because no review gives a number.
- A review that asked no model and says "go on" gives no span.

**Hooks.** Each call of a hook is one `run_hook` span with `cuga.hook.name`, `cuga.hook.class` and `cuga.outcome`
(`observe`, `inject`, `block`, `note`, `followup`, `answer` or `rewrite`). A hook method that is not implemented gives no
span. A hook that fails is an error without an outcome, and the agent goes on.

**Input and output.** The conventions have no field for the input and output of these steps. So checks, reviews, hooks,
`prepare_context`, `route` and `prepare_final_answer` have them in `input.value` and `output.value`, with
`input.mime_type` and `output.mime_type`. These names are from OpenInference, which defines the values as strings: a list
or an object is JSON text there, whatever `content_format` says. A callback of a library can write these names on the
current span, so CUGA writes its own values again when the span ends. The policy that the model chose, although it does
not apply, is only in `output.value`, as `candidate_policy`: an attribute such as `cuga.policy.name` would say that it
applied. The internal state of a graph is never recorded: it would bury what matters. The [page for
operators](../readme/opentelemetry.md#input-and-output-of-steps) lists the values.

### Pause and resume (part 4)

A run can stop and wait for the user: for an approval, or for a tool that asks a question. The run that waits is
`paused`. The run that continues after the answer is a **new trace**, unless the caller sends the same trace ID. Its
`invoke_agent` span has a link to the one that asked, and the same conversation ID. The wait itself has no span.

With content on, the tool call that waits has what it asks for as its result, and the next run has the user's reply as
its input message. A reply that is not text is a part of the type `user_reply`, because the conventions have no type for
it. The IDs and the client data that come with a reply are not recorded.

**What is stored.** While a run waits, CUGA saves its trace ID, span ID and trace flags with the conversation: the key
`paused_trace` in the field `service_scope` of the graph state. It holds no text of the user, and a request cannot set
it. CUGA removes it from the current state when the user answers. A checkpointer that keeps older states has it there
until the conversation is deleted. With tracing off, or when the paused run was not sampled, nothing is stored.

This changes the format of stored data, so part 4 is a pull request of its own with a `Data migration` section. The key
is optional: conversations that an older version paused resume as before, without a link. An older version ignores the
key.

### Outside agents and tools (part 5)

With tracing on, **every tool service and every outside agent that CUGA calls gets the trace ID**, also one of another
company. The trace ID holds no private data, but the receiver can use it to connect the requests of one turn. A setting
to turn this off for one service is a follow-up
([#1334](https://github.com/cuga-project/cuga-agent/issues/1334)).

| Who | What it gets |
|---|---|
| MCP server | `traceparent` in the `_meta` of each call, and the baggage of the active context; both from the MCP library, already with part 2 |
| REST API of a tool (OpenAPI or TRM) | The HTTP header `traceparent` |
| A2A agent | The HTTP header `traceparent`; over WebSocket, in the header of the connection |
| ACP agent | `traceparent` in the `_meta` of the prompt, as the [ACP standard](https://agentclientprotocol.com/protocol/extensibility) says, and the environment variable `TRACEPARENT` |

Tracing never adds CUGA's conversation ID, session ID or user ID to these requests. The MCP library sends the whole
OpenTelemetry baggage. In the SDK, that is what the application put there, so it should hold nothing private. The server
does not pass a caller's baggage on. An application that instruments its HTTP client or the server can change this.

**Outside agents.** The call is one `invoke_agent {name}` span of the kind CLIENT.

- It has `gen_ai.agent.version` when the other agent says its version.
- `gen_ai.provider.name` is `a2a` or `acp`. The standard requires a provider and has no value for these.
- `cuga.outcome` says how the call ended. The A2A states `failed` and `rejected` are `failed`; `input-required` and
  `auth-required` are `paused`. For a state that is not an end, such as `working`, it is `unknown`.
- For A2A, the request is a `SendMessage` span below it, with `a2a.*` attributes. There, `gen_ai.conversation.id` is the
  ID that the other agent gave. Sending that ID again in the next call is
  [#1319](https://github.com/cuga-project/cuga-agent/issues/1319).

**Calls to CUGA.** The request span of an A2A call has the name of the method, `SendMessage` or `SendStreamingMessage`,
and there is no extra span. It has no conversation ID; the agent below it has one. `cuga-acp` continues the trace from
`_meta`, or else from `TRACEPARENT`.

**CUGA's own MCP servers.** The registry passes `OTEL_*` and `DYNACONF_OBSERVABILITY__*` to a server that it starts as
`python -m cuga.<module>`, such as the knowledge server. These variables can hold the access key of the collector, so no
other server gets them.

FastMCP and the MCP SDK each write a span for one MCP call. Both stay, because the span of the server is below the
second one.

### Knowledge, memory and spawned agents (part 6, planned)

Nothing of this is built. The plan:

| Span | Kind | Covers |
|---|---|---|
| `retrieval` | INTERNAL | A search in the knowledge base, with `gen_ai.data_source.id` and `gen_ai.retrieval.top_k` |
| `embeddings {model}` | CLIENT | Embedding calls of the knowledge base |
| `search_memory`, `create_memory`, `update_memory`, `upsert_memory`, `delete_memory` | CLIENT | Calls of the Evolve memory service, with `gen_ai.memory.store.id` and `gen_ai.memory.record.count` |
| `create_agent` | INTERNAL | CUGA builds an agent for `spawn_agent`, with its configuration. It comes before the `invoke_agent` span of the run |

Queries, documents, memory records and instructions are content. Agents that the developer or the configuration defines
get no `create_agent` span.

### Metrics

| Metric | Covers | Status |
|---|---|---|
| `gen_ai.client.inference.duration` | Model calls | Part 2 |
| `gen_ai.client.inference.operation.input_tokens`, `gen_ai.client.inference.operation.output_tokens` | Tokens of each model call | Part 2 |
| `gen_ai.execute_tool.duration` | Tool calls and code runs; a code run includes the calls in it | Part 2 |
| `mcp.client.operation.duration` | Calls of MCP tools from the registry | Part 5 |
| `gen_ai.client.embeddings.duration`, `gen_ai.client.embeddings.operation.input_tokens` | Embedding calls | Part 6, planned |

There is no metric for the length of an MCP session (`mcp.client.session.duration`). The registry opens a session for
each call, so it would say nearly the same as the duration of the call.

## IDs and who may set them

| Attribute | Where it comes from | On which spans |
|---|---|---|
| `gen_ai.conversation.id` | The thread ID of the outermost agent. On the server, only after the check that the caller may use this conversation | All spans of the agents, except `SendMessage`. Not on requests and not in the registry |
| `cuga.thread.id` | The own thread of an agent inside another agent | Its `invoke_agent` span |
| `session.id` | The caller: the W3C `baggage` header on the server, the baggage of the OpenTelemetry context in the SDK | The request span and the `invoke_agent` spans of CUGA's own agents, not that of an outside agent |
| `user.id` (part 3) | See below. **Only with content recording on** | The request and all spans of the agents |

A client must send the same thread ID in every turn: the header `X-Thread-ID` on the server, `thread_id` in the SDK.
Otherwise each turn looks like a new conversation. An ID with more than 256 characters is not recorded.

**User ID.** On the server, it is the ID of the user who is logged in. CUGA never takes it from a header, the baggage or
the body of a request. In the SDK, it is `user.id` in the application's baggage, or the `user_id` that the application
gives to `CugaSupervisor.invoke()`. Users of channels such as Slack and Telegram are not recorded: their requests come
with the token of a service, not with the login of the user.

**Refused requests.** A request to `/stream`, `/run` or `/extension/agent_query` that fails before its login has passed,
or is answered with 401 or 403, is one span in a **trace of its own**. It has only the method, the route and the status.
CUGA records no trace ID, session ID, conversation ID or user ID of the sender. An accepted request continues the
caller's trace.

When login is switched off, every request is accepted, and so are its IDs. Never expose such a server to the internet.

## Content and credentials

Content is prompts, answers, tool data, code and its output, tool definitions, the input and output of steps and hooks,
texts of reviews, and texts of errors. It is sent only with `capture_message_content = true`. The default is off.

**With content off,** CUGA's exporter also filters the spans of libraries:

- FastMCP, the MCP SDK and the A2A SDK write spans as soon as a provider exists. Their spans keep only the attributes on
  an allowed list.
- All other spans, also those of LiteLLM, LangSmith and Langfuse, lose the known attributes for content. Under `llm.*`,
  `langfuse.*` and `langsmith.*`, only names that are known to be safe pass.
- Names always stay: of spans, agents, tools, policies and hook classes. So do the conversation, thread and session IDs.
  They should hold no private text.
- So do the address of a model service or an outside agent, and what an outside agent says about itself: its name,
  version and description, and the IDs and state of an A2A task.

**With content on,** CUGA hides credentials in its own spans, as **best effort**:

- by name: values under names such as `api_key`, `password` or `authorization`, bearer tokens, and passwords in URLs
- by format (part 3): keys that begin in a known way, such as `ghp_`, `sk-ant-` or `AKIA`, private keys and JWTs

A credential without a known name or format is sent. The page for operators lists the known gaps. No more rules are
planned: new cases are documented there. Spans of libraries are sent as the library wrote them, also with headers that a
developer adds to a model call. A warning at startup says so.

**Size.** CUGA records at most 500,000 characters for one value, for example a result or the messages of one model call.
Of a long conversation, the newest messages stay. `max_content_length` is a second, optional limit for each text. Tools
that analyze traces usually need the full text, so its default is no limit.

**Form.** With `content_format = "structured"`, messages and tool data are lists and objects, as the conventions
require. With `"json"`, they are the same as JSON text under the same names, for tools that cannot show structured values.
CUGA hides credentials first, then cuts long texts, then makes the JSON text, so the text is always valid JSON. This
happens when the value is recorded, so it also works with the provider of an application.

**Not filtered:** metrics, and everything that goes through a tracer provider that the application or a library set
before CUGA. CUGA still hides credentials in its own spans there.

## Settings

```toml
[observability]
tracing = "otel"                 # "off" (default) or "otel"

[observability.otel]
service_name = "cuga"            # wins over OTEL_SERVICE_NAME, when CUGA creates the provider
metrics = true
capture_message_content = false  # content, and the ID of the user
max_content_length = 0           # 0 = no limit from this setting; 1 to 255 are raised to 256
content_format = "structured"    # or "json": messages and tool data as JSON text
```

- Install the packages with `cuga[otel]`. Each setting also has its usual `DYNACONF_...` variable. A change needs a
  restart.
- **One tracing tool at a time.** Startup stops with a clear error when `otel` is on together with `openlit` or
  `langfuse_tracing`, or when the value is unknown. [#1291](https://github.com/cuga-project/cuga-agent/pull/1291) plans
  to add `openlit` and `langfuse` as values of `tracing`. Then the old switches and this check go.
- **Standard variables** apply where CUGA has no setting: `OTEL_EXPORTER_OTLP_*` for the address, headers and timeout,
  `OTEL_TRACES_SAMPLER`, `OTEL_RESOURCE_ATTRIBUTES` and `OTEL_SDK_DISABLED`. Only `http/protobuf` is supported. The
  standard variable for content is not read.
- **Changes for users without native OpenTelemetry**, both merged: E2B calls are traced in Langfuse only when Langfuse
  tracing is on (#1303), and an `OTEL_SERVICE_NAME` in `.env` now works.

The Python API gets no new parameter.

## How it is built

- All logic is in `src/cuga/backend/observability/otel/`. Other code has only hooks of one line: a decorator, a `with`
  line, one call, or a fact such as "this code failed". It never asks whether tracing is on. Nothing is patched.
- Model calls and graph steps come from a LangChain callback handler of CUGA's own, which is active only in CUGA's runs.
- `init_otel()` sets up the providers in each process that records spans: the SDK, the server, the registry, and with
  part 5 `cuga-acp` and CUGA's own MCP servers. If the application already set a provider, CUGA uses it and leaves the
  export and the shutdown to it.
- With tracing off, nothing changes, and CUGA does not load the OpenTelemetry SDK for it.
- With tracing on, `CugaAgent.stream()` runs the agent in an asyncio task of its own, as with Langfuse. A context
  variable that a tool sets is then not visible to the caller.
- **Dependencies.** `cuga[otel]` needs `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` (both
  Apache-2.0). Langfuse, a core dependency, already installs both. The later parts add no dependency.
- **Tests.** Unit tests are in `tests/unit/otel/`. A required CI job sends real data to an OpenTelemetry Collector in
  Docker and searches everything that arrives for private text.

## Key decisions

| Decision | Why | Rejected alternative |
|---|---|---|
| One value of one tracing setting | Two tracing tools record the same work twice and compete for the global provider | A separate switch; Langfuse and OpenTelemetry together |
| Use the provider of the application, if there is one | CUGA's spans join the trace of the application | A private provider |
| Content is off by default, with one setting for CUGA and the libraries | It can hold personal data | The standard variable as a second control |
| Library spans are filtered, not dropped; metrics of libraries are sent unchanged | Losing data of the application is worse than a duplicate. The developer turned the metrics on | Dropping spans of other tracing products |
| A LangChain handler of CUGA's own | It covers only CUGA's runs and patches nothing | `opentelemetry-instrumentation-genai-langchain`, which patches the whole process |
| Only listed steps give spans | A trace shows what matters, without wrappers and internal hand-overs | A span for every graph step |
| `invoke_agent` only for a real agent run | Counting these spans counts agent runs. The server and the SDK give the same trace | `invoke_agent` for each step that does agent work |
| One attribute, `cuga.outcome`, for how something ended | The standard has none. One name is easy to search | A separate attribute for each case; an event; an extra span |
| Only `failed` and `step_limit` are errors | A pause, a block or a cancelled run is not a fault | ERROR for a blocked tool |
| Default names `CugaAgent` and `CugaSupervisor` | Every agent run can be found by name. The standard advises against default names, so this is a documented exception | No name; a name parameter in the SDK |
| `gen_ai.agent.version` for the version of the configuration | Users can compare results before and after a change. It is a standard name, although v0.1.0 does not list it for an agent in the same process | A name of our own |
| Every policy check gives a span | The trace shows that the check ran, and its result | A span only when a policy applied |
| The result of a review is on its own span, with a link | The judged span has already ended | The event on the judged span |
| A resumed run is a new, linked trace | The user can answer hours later, and some tools treat a trace as complete after seconds without spans | One trace over the pause |
| The trace of a paused run is stored with the conversation | The link then works after a restart and in another process, if the conversation is stored | Memory only; an ID that the caller must send back |
| Every tool service and outside agent gets the trace ID | One trace shows both sides, and CUGA cannot know who owns a service | Only services of the own organization |
| CUGA's conversation ID is not sent to outside agents | The [A2A specification](https://a2a-protocol.org/latest/specification/#341-context-identifier-semantics) advises against an ID that the client made up | Sending it as `contextId` |
| A refused request has a trace of its own | A sender without a valid login cannot write into the traces of others | Continuing the sender's trace |
| Structured messages and tool data by default, JSON text as an option | The conventions require structured values, but not every tool can show them | JSON text only; both at the same time |
| `input.value` and `output.value` for steps | The conventions have no names for these, and common tools read these ones | Names of our own, such as `cuga.hook.input` |
| `user.id` only with content on | It is personal data | Recording it like the session ID |
| Own names start with `cuga.` | OpenTelemetry reserves `gen_ai.*` | New `gen_ai.*` names |
| Names are constants in one module, tested against the pinned release | The names in the official Python package can change in any release | Importing them from the private `_incubating` module |

## Version of the conventions

CUGA uses release
[v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0) of the GenAI conventions.
They are still in development. So there is no promise about names while tracing is experimental. Each change is agreed
with the users of the traces and listed in the release notes. Old and new names are not sent together. We remove
"experimental" when the names are stable.

A monthly check looks for a new release. These changes are queued after v0.1.0 (fragments in
[`changelog.d`](https://github.com/open-telemetry/semantic-conventions-genai/tree/main/changelog.d), seen on
2026-12-30) and affect CUGA. Each needs a decision when CUGA moves to a newer release:

| Fragment | Change | Affects |
|---|---|---|
| 676 (breaking) | `gen_ai.tool.call.result` becomes an object | Results of tools |
| 655 (breaking) | New buckets for durations | All duration metrics |
| 678 (breaking) | Finish reason `interrupted` when the caller closes a stream | `chat` |
| 759 (breaking) | `error.type` is `_OTHER`, not `tool_error`, when an MCP tool reports an error | `mcp.client.operation.duration`, MCP spans |
| 769, 771 (breaking) | New rules for message parts without a documented type, and for empty values | Recorded messages |
| `+.breaking.2` | Tool definitions belong to the shared content setting | `capture_message_content` |
| 776, 783 (breaking) | The spans of model calls and of memory must be CLIENT | None: they are CLIENT already, or planned so |
| 707 (fix) | The provider of an outside agent may be left out | `invoke_agent` of outside agents |
| 689 (new) | `gen_ai.agent.invocation.root` tells main runs from sub-agents | `invoke_agent`; use it after a release |

Also watched: a proposed span and event for guardrails
([#427](https://github.com/open-telemetry/semantic-conventions-genai/pull/427)), which could replace parts of
`policy_check`, spans for evaluations
([#33](https://github.com/open-telemetry/semantic-conventions-genai/issues/33)), and agent hooks
([#320](https://github.com/open-telemetry/semantic-conventions-genai/issues/320)).

## Delivery

The pull requests are stacked in the order of the [status table](#status): each branch contains the ones before it. So
one branch can hold everything for a test, and nothing waits for a merge. #1316 merges first, before #1291. The first
release is marked as experimental. The team that analyzes traces tests first; other users wait until all parts are
complete.

| Part | What must be true before the merge |
|---|---|
| 2 | One trace for each turn, the same on the server and in the SDK. Only listed steps. One test for each outcome. One span for each tool call. No content with content off |
| 3 | Every check that ran is visible. Reviews and their model calls can be told from the agent's own. No hook data and no user ID with content off |
| 4 | The link works after a restart. A conversation that an older version paused still resumes |
| 5 | The trace ID arrives at each kind of service, and none of CUGA's own IDs does. A failed outside agent is visible as failed |
| 6 | One span for each search, memory call and spawned agent. No queries or records with content off |
| 7 | A user can start the local example and see a trace. The Helm example turns native OpenTelemetry on |

Later, without a date: a trace that shows why an event, such as a Slack message, started an agent; log records for tool
errors and evaluations, for applications that set up OpenTelemetry logs; a CI test with a real execd sandbox
([#1318](https://github.com/cuga-project/cuga-agent/issues/1318)).

## Risks

| Risk | What we do |
|---|---|
| The conventions rename attributes | One pinned version, one module of names, a monthly check |
| A newer version of a library writes private text under a name that the filter does not know | Tests run the known libraries against a real collector. A fix comes with the next release |
| Metrics of libraries can hold private data; the filter does not cover them | Documented. LiteLLM sends metrics only when a developer turns them on |
| A credential without a known name or format is sent, with content on | Documented as best effort. Content is off by default |
| The same model call appears twice, from CUGA and from a library | Accepted. The instrumentation scope tells them apart |
| Backends reject very large spans, with content on | `max_content_length` |
| Another company can connect the requests of one turn through the trace ID | Documented. A setting for one service is a follow-up (#1334) |
| An ACP agent that uses the Python ACP library, and whose `prompt()` does not accept extra keyword arguments, fails when it gets `_meta` | The library's own interface has `**kwargs`. Documented, with the fix for the agent |
| An agent that was spawned in the background ends after its parent span | Accepted. It keeps the trace of the tool that started it |
| The collector is down | CUGA continues to work and writes one clear error to its log. The process can need seconds to tens of seconds to exit |
| The server stops while an answer is streaming, and the last data is lost | The server sends waiting data for at most 1.5 seconds. Known limit: [#1307](https://github.com/cuga-project/cuga-agent/issues/1307) |
| #1291 changes the setting `tracing` | The setting is experimental until then, and we follow #1291 |

## Open points

1. Which 3 to 5 questions must a trace answer? The proposal: the test passes when each can be answered from the trace
   alone, without the log.
2. Can the cost of each agent be calculated from the model, the tokens and the agent of each model call? The team that
   analyzes traces will say if this is enough.

## Related

- #382: policy decisions as OpenTelemetry spans; part 3 covers this.
- [`docs/design/sdk-tool-observation-ownership.md`](sdk-tool-observation-ownership.md): who writes the Langfuse
  observations of tools in the SDK.
- The conventions, v0.1.0:
  [model calls](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/client-inference.md),
  [agents](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-agent-spans.md),
  [outside agents](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/client-invoke-agent.md),
  [tools](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/execute-tool.md),
  [evaluations](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-events.md#event-gen_aievaluationresult),
  [retrieval](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/retrieval.md),
  [embeddings](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/client-embeddings.md),
  [memory](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-spans.md#memory),
  [MCP](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/mcp.md),
  [A2A](https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/a2a.md).
