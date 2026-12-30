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
- **Agents.** Each agent that runs is one `invoke_agent <name>` span, whether the server or the SDK started it: the agent that the user asked, and each delegated or spawned sub-agent. The important steps of its graph are below it: see [Graph steps](#graph-steps).
- **Name, ID and version of an agent.**

  | Agent | `gen_ai.agent.name` | `cuga.agent.id` | `gen_ai.agent.version` |
  |---|---|---|---|
  | On the server | The name on the Manage page (`agent.name` in the stored configuration) | Its ID, the same for the draft | The published version that answered, or `draft` |
  | Sub-agent of a supervisor | Its key in the roster | Its ID, when it is a stored agent | The stored version, or `draft` |
  | `CugaSupervisor(name="...")` | That name | - | - |
  | Any other agent | The default name | - | - |

  An agent without a name gets a default name: `CugaSupervisor` for a supervisor that your code starts, `CugaAgent` for every other agent. The spans of an agent's tools and `gen_ai.execute_tool.duration` have the name too. CUGA's own version is `service.version`.
- **Conversations.** All spans of the agents in a conversation have the same `gen_ai.conversation.id`: the thread ID of the outermost agent. Search for it to find all turns. Agents that this agent starts (delegated, spawned, or run by a tool) keep it, and have their own thread ID in `cuga.thread.id` on their `invoke_agent` span. The spans of HTTP requests and of the registry process do not have the ID; they are in the same trace.
- **Metrics.** `gen_ai.execute_tool.duration` (tools and code runs), `gen_ai.client.inference.duration` (model calls), and the tokens of model calls: `gen_ai.client.inference.operation.input_tokens` and `gen_ai.client.inference.operation.output_tokens`. `metrics = false` turns them off.
- **`unknown_tool`.** The registry was asked for a tool that it does not have, often because the model invented a name. The requested name is not recorded, because it can be any text.

### Graph steps

CUGA records a step when it can change what the agent does or knows, and its result can differ between runs. Other steps give no span: what runs in them is below the nearest step that has one.

| Span | What it is |
|---|---|
| `cuga.node CugaLite`, `cuga.node CugaSupervisor` | The loop of an agent or a supervisor |
| `prepare_context` | Prepares the tools and the prompt |
| `route` | Chooses which part of CUGA continues |
| `plan` | The planner of the browser agent |
| `prepare_final_answer` | Makes the final answer |

### How it ended

`cuga.outcome` says how a run of an agent or a call ended.

| On `invoke_agent` | Meaning | Error |
|---|---|---|
| `answered` | The agent gave an answer | No |
| `paused` | It waits for the user | No |
| `blocked` | A policy stopped it, or the user denied an approval | No |
| `cancelled` | The run was stopped, or the client left before the answer | No |
| `step_limit` | It used all its steps | Yes |
| `failed` | An error ended it | Yes |
| `unknown` | It ended without an answer, an error or a pause | No |

A tool call or a code run has `cuga.outcome` only when it was `paused`, `cancelled` or `blocked`. None of these is an error. On any call, `unknown` means that nobody reported its end, often a model call that timed out or was cancelled. Its duration is not that of the call, and the metrics do not count it.

Known limit: in the SDK, the user can answer an approval request with a new message instead of a yes or a no. That turn can be recorded as `paused`, although the agent answered.

### Sessions and conversations

- **Send the same thread ID in every turn of a conversation** (`X-Thread-ID` on the server, `thread_id` in the SDK). Otherwise each turn looks like a new conversation.
- **`session.id`** is recorded on the spans of the request and of the agents when the caller gives one: on the server in the W3C `baggage` header (`baggage: session.id=...`), in the SDK in the baggage of the active OpenTelemetry context. An ID with more than 256 characters is not recorded.

### Requests that the server refuses

A request to `/stream`, `/run` or `/extension/agent_query` that fails before its login has passed is one span in a trace of its own, with the method, the route and the status. CUGA records none of the IDs that the sender chose: no trace ID, session ID or conversation ID.

- The same applies to every answer 401 or 403, also for a user who is logged in. An error of the login check counts as a failure before the login, such as a 503 when the identity provider is not configured. An error 5xx has the status ERROR. Any other request that fails after its login has passed stays in the trace of the caller.
- When your application already records the request, CUGA adds no span for a refused request either. The span of your application is as its instrumentation writes it, also with the sender's trace ID.
- When your application instruments an HTTP client, and the login check makes a request, the span of that library has the sender's trace ID.

**Never expose CUGA to the internet with login switched off** (`[auth] enabled = false`, the default). Then every request is accepted, and so are its IDs.

## Prompts, answers and tool data

They are sent only with `capture_message_content = true`, and can hold personal data.

- **Credentials.** In CUGA's own spans, values under a list of credential names (such as `api_key`, `password`, `authorization`, `cookie`), bearer tokens and passwords in URLs become `***`. With CUGA's own exporter, that includes messages that a LiteLLM callback of your application writes on these spans; with a tracer provider of your application, they are sent as LiteLLM wrote them. In running text, a bearer token is found only when it has at least 8 characters and a digit; as the value of a header, always. After a `Cookie:` or `Set-Cookie:` header in a text, the rest of that line is hidden too; in JSON text on one line, that includes the fields after the cookie. After `Authorization:` or `Proxy-Authorization:` in a text, the first word is hidden, whatever the scheme is. What follows is hidden too when it is one word that ends the line or the quoted text (`ApiKey abc`), or a list of parameters separated by commas (`Digest username="bob", response="abc"`). That can also hide an ordinary word, as in "Authorization: ApiKey required", or the fields of a log line (`authorization: basic user=bob, status=200`). In the schema of a tool, the default, the examples and the allowed values of a parameter with a credential name are removed. In the list of write arguments that CUGA shows a model for a check before a run, a hidden value removes the rest of its line. This is best effort. These are sent:
  - a credential under a name that is not on the list, or as plain text without a name
  - a short bearer token, or one without a digit, in running text
  - the credential in an `Authorization:` header in a text, after a scheme other than `Basic`, `Bearer` and `Token`, when more words follow it on the line (`Authorization: ApiKey abc and then`), with `.` or `!` after it, in backticks or `<...>`, on the line below, or with `=` instead of the colon (`Authorization=ApiKey abc`)
  - parameters of such a header in single quotes, with spaces around `=`, separated by a space or a semicolon, or with a backslash in a value; parameters in double quotes inside JSON that is itself in a JSON text; and parameters on the next line in JSON or `repr` output
  - a default in a tool schema that is reached only through a `$ref`
  - a credential that is split over two messages
  - a credential in code or text whose name is not next to it: as a positional argument (`login("...")`), under another argument name, in a pair (`("api_key", "...")`), or in the approval message of a policy that prints an argument (`Send {api_key}?`)
  - a credential that an expression puts together, such as `password = prefix + "..."`
  - a YAML block value: `api_key: |` with the value on the next line
  - a write argument (`login(api_key=) -> "..."`) inside a text that is JSON or `repr` output
- **Large values.** For one value (a result, a parameter list, the messages of one model call), CUGA records at most 500,000 characters, less when it has many entries. The start stays, and `...[too large to record]` shows where something is missing. Of a long conversation the newest messages stay; one message gets at most half of what is left. `max_content_length` is a second, optional limit for each text.
- **Spans of libraries** are sent as the library wrote them. They can hold credentials that a caller passes in the headers of a model call (seen with LiteLLM's `extra_headers`).

With `capture_message_content = false`, CUGA's exporter removes the known attributes for this content from all spans, also from those of libraries. These things stay:

- Span names. One can hold a resource address, when an application reads a resource through a mounted FastMCP server.
- On spans of FastMCP, the MCP SDK and the A2A SDK, an allowed list: names of tools and methods, error types, the MCP session ID.
- The name, the ID and the version of an agent, and the names of tools. The operator chooses them.
- On CUGA's own spans, the thread IDs (`gen_ai.conversation.id`, `cuga.thread.id`) and `session.id`. The caller can choose their values, so put no private text in them.
- On the spans of model calls, the host and the port of the model's address (`server.address`, `server.port`).
- On spans of other libraries, the thread ID (the caller chooses its value), and the `user.id` or `session.id` that Langfuse's `propagate_attributes` puts there alone.
- Metrics. They are not filtered, whatever the setting says. LiteLLM's OTel metrics, if your application turns them on, hold the response headers of the model provider and can hold user data and tool data.

A tracer provider that the host application or a library (such as LangSmith) set before CUGA is used as it is. CUGA does not filter it, so it can send private text of libraries; a warning in the log says so.

## What other services receive

An MCP server that CUGA calls receives the trace ID, also an external one: the MCP client library sends it with each call.

The library also sends the whole OpenTelemetry baggage of the active context:

- **In the SDK,** that is the baggage that your application sets, such as `session.id` or `user.id`. Every MCP server that your process calls directly receives all of it, also an external one. MCP servers behind the registry do not. Put nothing private in it.
- **On the server,** CUGA reads only `session.id` from the caller's baggage and does not pass the baggage on. If your application instruments the server, that instrumentation can take over the caller's baggage, and then the rule for the SDK applies.

## What is not recorded

- Code inside an E2B sandbox. The registry records the tools that the code calls through it.
- A run of the graph itself (`agent.graph.ainvoke`) instead of `CugaAgent.invoke()` or `stream()`.
- The ID of a model's response (`gen_ai.response.id`) when an OpenAI chat completion is streamed: `langchain-openai` does not pass it on. Without streaming, it is recorded.
- Shell and file tools that run inside an execd sandbox. Code in it is recorded, with the tools that it calls below it (tested with `execd` 1.3.1 on one machine, without a `sandbox-api` in front of it).
- Model calls that do not go through a LangChain chat model.
- A tool error that the tool returns as ordinary text: that call looks successful. Two cases of external sub-agents: an A2A agent returns a task with the state `failed`, or an ACP agent fails. An HTTP or JSON-RPC error of an A2A agent is recorded as an error.
- The second call, when a tool calls itself while policies are off and the agent has no hooks. It is not counted either.

In an execd sandbox, a tool call that a hook blocks makes the code run an error when the code does not catch it. The tool call itself is `blocked`.

Spans of other tracing products (Langfuse, LangSmith, LiteLLM) in the same process are exported too, so a model call can appear twice.

## When something looks wrong

- **No data arrives.** When the collector does not accept spans, CUGA writes one error to its log, "Native OTel could not send spans", and another line when it works again. Agents continue to work. The OpenTelemetry library writes lines of its own, more than once, and they hold the address of the collector. When only metrics fail, there are only the lines of the library.
- **The first turn is slow.** The first turn of a process that uses the SDK can show some seconds before the first step. CUGA loads its code then. In one measurement it was 4.4 s of a 4.6 s turn. Later turns do not have this.

## What changes in your application

- `CugaAgent.stream()` runs the agent in an asyncio task of its own (as with Langfuse): a context variable that a tool sets is then not visible in the loop of the caller.
- In an execd sandbox, a context variable that one tool sets is not visible to the next tool of the same code block.

## Stopping the process

- With an unreachable endpoint, the process can take seconds to tens of seconds to exit, because the OTel SDK tries to send the last data. `OTEL_EXPORTER_OTLP_TIMEOUT` (seconds, default 10) makes that shorter.
- A server that is stopped with SIGTERM sends the last data for at most 1.5 s and drops the rest, whatever that variable says.
- After Ctrl+C, the stop can take about 20 s (by default 10 s each for spans and metrics) when the collector accepts the data and never answers.
