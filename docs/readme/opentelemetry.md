# Native OpenTelemetry (experimental)

CUGA can send traces and metrics to any OpenTelemetry collector. It is off by default.

```bash
pip install "cuga[otel]"
export DYNACONF_OBSERVABILITY__TRACING=otel
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318   # http/protobuf only
```

The settings are in `[observability]` and `[observability.otel]` of `src/cuga/settings.toml`. A change needs a restart. It cannot run together with `openlit` or `advanced_features.langfuse_tracing`: startup stops.

## What you get

One turn is one trace: the HTTP request, agents, graph steps, model calls, code runs and tool calls, also those in the registry process. After a pause for the user, the next turn is a new trace.

- **The caller's trace.** The server and the registry continue the trace of a caller that sends a W3C `traceparent` header. If that header says "not sampled" (it ends with `-00`), CUGA records no spans for the whole turn. The metrics still count it.
- **Requests.** When your application already records the request (OpenTelemetry's FastAPI or ASGI instrumentation, or an application that mounts CUGA), the agent is directly below that span, and CUGA adds no span for the request.
- **Agents.** Each agent that runs is one `invoke_agent <name>` span, whether the server or the SDK started it: the agent that the user asked, and each delegated or spawned sub-agent. The steps of its graph are `cuga.node` spans below it.
- **Name, ID and version of an agent.** CUGA never makes up a name. Without one, the span is called `invoke_agent` and there is no `gen_ai.agent.name`.

  | Agent | `gen_ai.agent.name` | `cuga.agent.id` | `cuga.agent.config.version` |
  |---|---|---|---|
  | On the server | The name on the Manage page (`agent.name` in the stored configuration) | Its ID, the same for the draft | The published version that answered, or `draft` |
  | Sub-agent of a supervisor | Its key in the roster | - | - |
  | `CugaSupervisor(name="...")` | That name | - | - |
  | `CugaAgent` in your code, spawned agent | None | - | - |

  The spans of an agent's tools and `gen_ai.execute_tool.duration` have the name too. CUGA's own version is `service.version`.
- **Conversations.** All spans of the agents in a conversation have the same `gen_ai.conversation.id`: the thread ID of the outermost agent. Search for it to find all turns. Agents that this agent starts (delegated, spawned, or run by a tool) keep it, and have their own thread ID in `cuga.thread.id` on their `invoke_agent` span. The spans of HTTP requests and of the registry process do not have the ID; they are in the same trace.
- **Metrics.** `gen_ai.execute_tool.duration` (tools and code runs), `gen_ai.client.inference.duration` (model calls), and the tokens of model calls: `gen_ai.client.inference.operation.input_tokens` and `gen_ai.client.inference.operation.output_tokens`. `metrics = false` turns them off.
- **`unknown_tool`.** The registry was asked for a tool that it does not have, often because the model invented a name. The requested name is not recorded, because it can be any text.
- **`cuga.end_unknown = true`.** Nobody reported the end of that call, often a model call that timed out or was cancelled. Its duration is not that of the call, and the metrics do not count it.
- **`cuga.cancelled = true`.** The run was stopped, or the client left before the answer. It is not an error.

## Prompts, answers and tool data

They are sent only with `capture_message_content = true`, and can hold personal data.

- **Credentials.** In CUGA's own spans, values under a list of credential names (such as `api_key`, `password`, `authorization`, `cookie`), bearer tokens and passwords in URLs become `***`. With CUGA's own exporter, that includes messages that a LiteLLM callback of your application writes on these spans; with a tracer provider of your application, they are sent as LiteLLM wrote them. In running text, a bearer token is found only when it has at least 8 characters and a digit; as the value of a header, always. After a `Cookie:` or `Set-Cookie:` header in a text, the rest of that line is hidden too. This is best effort: a credential under another name, or as plain text, is sent.
- **Large values.** For one value (a result, a parameter list, the messages of one model call), CUGA records at most 500,000 characters, less when it has many entries. The start stays, and `...[too large to record]` shows where something is missing. Of a long conversation the newest messages stay; one message gets at most half of what is left. `max_content_length` is a second, optional limit for each text.
- **Spans of libraries** are sent as the library wrote them. They can hold credentials that a caller passes in the headers of a model call (seen with LiteLLM's `extra_headers`).

With `capture_message_content = false`, CUGA's exporter removes the known attributes for this content from all spans, also from those of libraries. These things stay:

- Span names. One can hold a resource address, when an application reads a resource through a mounted FastMCP server.
- On spans of FastMCP, the MCP SDK and the A2A SDK, an allowed list: names of tools and methods, error types, the MCP session ID.
- The name, the ID and the version of an agent, and the names of tools. The operator chooses them.
- On CUGA's own spans, the thread IDs (`gen_ai.conversation.id`, `cuga.thread.id`). The caller can choose their values, so put no private text in them.
- On spans of other libraries, the thread ID (the caller chooses its value), and the `user.id` or `session.id` that Langfuse's `propagate_attributes` puts there alone.
- Metrics. They are not filtered, whatever the setting says. LiteLLM's OTel metrics, if your application turns them on, hold the response headers of the model provider and can hold user data and tool data.

A tracer provider that the host application or a library (such as LangSmith) set before CUGA is used as it is. CUGA does not filter it, so it can send private text of libraries; a warning in the log says so.

## What is not recorded

- Code inside an E2B sandbox. The registry records the tools that the code calls through it.
- A run of the graph itself (`agent.graph.ainvoke`) instead of `CugaAgent.invoke()` or `stream()`.
- The ID of a model's response (`gen_ai.response.id`) when an OpenAI chat completion is streamed: `langchain-openai` does not pass it on. Without streaming, it is recorded.
- Shell and file tools that run inside an execd sandbox.
- Model calls that do not go through a LangChain chat model.
- A tool error that the tool returns as ordinary text: that call looks successful.

Spans of other tracing products (Langfuse, LangSmith, LiteLLM) in the same process are exported too, so a model call can appear twice.

## What changes in your application

- `CugaAgent.stream()` runs the agent in an asyncio task of its own (as with Langfuse): a context variable that a tool sets is then not visible in the loop of the caller.
- In an execd sandbox, a context variable that one tool sets is not visible to the next tool of the same code block.

## Stopping the process

- With an unreachable endpoint, the process can take seconds to tens of seconds to exit, because the OTel SDK tries to send the last data. `OTEL_EXPORTER_OTLP_TIMEOUT` (seconds, default 10) makes that shorter.
- A server that is stopped with SIGTERM sends the last data for at most 1.5 s and drops the rest, whatever that variable says.
- After Ctrl+C, the stop can take about 20 s (by default 10 s each for spans and metrics) when the collector accepts the data and never answers.
