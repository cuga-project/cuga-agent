# Native OpenTelemetry (experimental)

CUGA can send traces and metrics to any OpenTelemetry collector. It is off by default.

```bash
pip install "cuga[otel]"
export DYNACONF_OBSERVABILITY__TRACING=otel
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318   # http/protobuf only
```

The settings are in `[observability]` and `[observability.otel]` of `src/cuga/settings.toml`. A change needs a restart. It cannot run together with `openlit` or `advanced_features.langfuse_tracing`: startup stops.

**Using Langfuse?** Set `content_format = "json"` (`export DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT=json`). Otherwise prompts, answers and tool data are hard to read there: see [When a tool shows `kvlistValue`](#when-a-tool-shows-kvlistvalue).

## What you get

One turn is one trace: the HTTP request, agents, graph steps, model calls, code runs and tool calls, also those in the registry process. After a pause for the user, the next turn is a new trace.

- **The caller's trace.** The server and the registry continue the trace of a caller that sends a W3C `traceparent` header. If that header says "not sampled" (it ends with `-00`), CUGA records no spans for the whole turn. The metrics still count it. The `tracestate` of a caller that the server accepts is continued with its trace and reaches the collector, also with `capture_message_content = false`.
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
| `policy_check` | Checks the policies: the question, code before it runs, a tool call that has a guard, and the answer |
| `review <name>` | Judges what the agent did, when a model was asked or the result is not "go on" |
| `run_hook <hook>` | One call of a [lifecycle hook](../../src/cuga/backend/hooks/__init__.py) of your application |

The model calls of a check, a review or a hook are below its span. The agent's own model calls are directly below its loop, so you can tell them apart.

### Policies, reviews and hooks

**Policies.** A `policy_check` has the `cuga.policy.name`, `cuga.policy.id`, `cuga.policy.type` and `cuga.policy.stage` (`input`, `tool` or `output`) of the policy that decided, and what happened in `cuga.outcome`: `matched`, `applied`, `blocked`, `approval_required`, `approved`, `denied`, or `no_match` when no policy applied.

- `cuga.policy.id` tells policies with the same name apart. Where the ID comes from decides how long it stays the same:
  - A policy that your code adds has the `policy_id` that you pass. Without it, the SDK makes a random ID each time the policy is added, so set `policy_id` if the ID must stay the same after a restart.
  - A policy from a file has the `id` at the top of the file. Without it, the ID is made of the type and the file name, such as `playbook_refunds`, and changes when you rename the file.
  - A policy made in the UI gets its ID when it is created, and keeps it when you change its name.
- `cuga.policy.confidence` (0 to 1) says how sure CUGA was that the policy matches. For keywords it is the share of the keywords that were found, and for a model that chose the policy usually the model's own estimate. When that model fails and CUGA takes the first policy, it is a fixed value, not recorded when that is 0. It is not there when CUGA has no such value, for example when the check itself failed. The reason for the match is in `output.value`, only [with content](#input-and-output-of-steps).
- When the check for tool approvals itself fails, the policy ID is `tool_approval_check_failed`, which is CUGA's own and not one of your policies.
- The name and the ID are recorded without content too, so put nothing private in them or in the file name.
- More decisions of the same check are events with the name `cuga.policy.decision` on the span.
- When the user answers an approval request, that is a short `policy_check` of its own, in the trace of that turn.
- **Each check that runs in a turn gives a span.** A normal turn has one for the question, one for each block of code, and one for the answer. On the server, a supervisor has one for its own answer only where it runs as in the SDK (`/run` and A2A); its sub-agents have one for theirs. No span means that nothing was checked: policies are off, the step has no check (for example, code that the user just approved is not checked again), or no guard exists for the tool.
- `no_match` is not an error, and changes nothing for the agent or the tool. It has no policy name or ID. `cuga.policy.type` is there only when the check is for one type of policy: the check of the question is for several.
- A check that failed is an error and never `no_match`. `error.type` is `model_unavailable` when a policy needs a model or embeddings that CUGA does not have.
- A check that is an error can still have another `cuga.outcome`: CUGA decided without the part that failed. When the model that chooses between policies fails, CUGA takes the first one.
- A tool guard is a `policy_check` below the tool. When it stops the call, both are `blocked`, not errors, also when your application wraps its tools in a `ToolGuardingToolProvider` itself. The check has no policy name. When the guard fails or cannot run, the call is blocked too, and the check is an error. `error.type` is `guard_unavailable` when its code is not valid, its files are missing, or a parameter of the tool is named `args`.

**Reviews.** They have the names that the OpenTelemetry conventions use for evaluations. The span links to the model call or the code run that was judged, and has an event `gen_ai.evaluation.result` with the same values.

| `gen_ai.evaluation.name` | What it judges | `gen_ai.evaluation.score.label` |
|---|---|---|
| `pre_execute_verify` | Code, before it runs | `ok`, `revise`, or `unknown` (no clear answer, or the review failed; the code runs) |
| `reflection` | The result of a code run | None: it gives advice, not a verdict |
| `auto_continue` | A text answer of the agent | `finalize`, `continue`, or `retry` (the agent gets a correction) |

- After the user approved the code, its `pre_execute_verify` has no link: the model call that wrote the code is in the trace of the paused turn.
- On the last allowed step, a `retry` is not carried out: CUGA drops the correction and keeps the answer.

The text of a review is `gen_ai.evaluation.explanation`. What was judged is in `input.value`. Both are content: see [below](#prompts-answers-and-tool-data).

**Hooks.** A `run_hook` has the `cuga.hook.name`, the class of your hook in `cuga.hook.class`, and in `cuga.outcome` what it did: `observe`, `inject`, `block`, `note`, `followup`, `answer` or `rewrite`. A hook that fails is an error without `cuga.outcome`; the agent goes on. A hook method that only returns nothing gives no span. Hooks that run outside of a turn give none either.

When a turn is stopped during a check, a review or a hook, that step has the `cuga.outcome` `cancelled`. Only a review that has nothing to show yet gives no span.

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
| `unknown` | It ended without an answer, an error or a pause. An empty answer is none, also when the server sends its client a text in place of it. But when code or a tool ran earlier in the conversation, CUGA takes its last output as the answer, so the outcome is `answered` | No |

Policy checks and hooks have [values of their own](#policies-reviews-and-hooks). A tool call or a code run has `cuga.outcome` only when it was `paused`, `cancelled` or `blocked`. None of these is an error. On any call, `unknown` means that nobody reported its end, often a model call that timed out or was cancelled. Its duration is not that of the call, and the metrics do not count it.

Known limit: in the SDK, the user can answer an approval request with a new message instead of a yes or a no. That turn can be recorded as `paused`, although the agent answered.

### Sessions, conversations and users

- **Send the same thread ID in every turn of a conversation** (`X-Thread-ID` on the server, `thread_id` in the SDK). Otherwise each turn looks like a new conversation.
- **`session.id`** is recorded on the spans of the request and of the agents when the caller gives one: on the server in the W3C `baggage` header (`baggage: session.id=...`), in the SDK in the baggage of the active OpenTelemetry context. An ID with more than 256 characters is not recorded.
- **`user.id`** is recorded only with `capture_message_content = true`. It is on the request span and on all spans of the agents, also of sub-agents. The spans of the registry process do not have it.
  - On the server, it is the ID of the user who is logged in (`sub` in the token of the login). CUGA never takes it from a header, the baggage or the body of a request, also when your application instruments the server. The name and the email address are not recorded.
  - In the SDK, it is `user.id` in the baggage of the active OpenTelemetry context, as with `session.id`: `context.attach(baggage.set_baggage("user.id", "..."))`. A `user_id` that you give to `CugaSupervisor.invoke()` wins. If your application takes over the baggage of its own callers, they choose the value. The same applies when CUGA runs as an ACP agent in the process of your application. The program `cuga-acp` records neither `user.id` nor `session.id`.
  - MCP servers that your process calls directly receive this baggage too: see [What other services receive](#what-other-services-receive).
  - CUGA records no `user.id` when login is switched off, for requests over A2A, and when a service calls `/run` with its token (also when the body has a `user_id`). So the users of channels such as Slack and Telegram are not recorded: their requests come with that token, not with the user's own login.
  - An ID with more than 256 characters is not recorded.
- When a LiteLLM, Langfuse or LangSmith callback also writes on a span of CUGA, CUGA's exporter removes `user.id` and `session.id` from that span.

### Requests that the server refuses

A request to `/stream`, `/run` or `/extension/agent_query` that fails before its login has passed is one span in a trace of its own, with the method, the route and the status. CUGA records none of the IDs that the sender chose: no trace ID, session ID or conversation ID. It records no user ID either.

- The same applies to every answer 401 or 403, also for a user who is logged in. An error of the login check counts as a failure before the login, such as a 503 when the identity provider is not configured. An error 5xx has the status ERROR. Any other request that fails after its login has passed stays in the trace of the caller.
- When your application already records the request, CUGA adds no span for a refused request either. The span of your application is as its instrumentation writes it, also with the sender's trace ID.
- When your application instruments an HTTP client, and the login check makes a request, the span of that library has the sender's trace ID.

**Never expose CUGA to the internet with login switched off** (`[auth] enabled = false`, the default). Then every request is accepted, and so are its IDs.

## Prompts, answers and tool data

They are sent only with `capture_message_content = true`, and can hold personal data. CUGA records the ID of the user (`user.id`) only with this setting too; see [Sessions, conversations and users](#sessions-conversations-and-users).

- **Credentials.** In CUGA's own spans, values under a list of credential names (such as `api_key`, `password`, `authorization`, `cookie`), bearer tokens, passwords in URLs, and keys of the formats in [Known key formats](#known-key-formats) become `***`. Messages that a LiteLLM callback of your application writes on these spans are [dropped](#input-and-output-of-steps). Only on the span of the HTTP request do they stay: CUGA's own exporter hides credentials in them, a tracer provider of your application sends them as LiteLLM wrote them. In running text, a bearer token is found only when it has at least 8 characters and a digit; as the value of a header, always. After a `Cookie:` or `Set-Cookie:` header in a text, the rest of that line is hidden too; in JSON text on one line, that includes the fields after the cookie. After `Authorization:` or `Proxy-Authorization:` in a text, the first word is hidden, whatever the scheme is. What follows is hidden too when it is one word that ends the line or the quoted text (`ApiKey abc`), or a list of parameters separated by commas (`Digest username="bob", response="abc"`). That can also hide an ordinary word, as in "Authorization: ApiKey required", or the fields of a log line (`authorization: basic user=bob, status=200`). In the schema of a tool, the default, the examples and the allowed values of a parameter with a credential name are removed. In the list of write arguments that CUGA shows a model for a check before a run, a hidden value removes the rest of its line. This is best effort. These are sent, unless they are a key of a known format:
  - a credential under a name that is not on the list, or as plain text without a name
  - a short bearer token, or one without a digit, in running text
  - the credential in an `Authorization:` header in a text, after a scheme other than `Basic`, `Bearer` and `Token`, when more words follow it on the line (`Authorization: ApiKey abc and then`), with `.` or `!` after it, in backticks or `<...>`, on the line below, or with `=` instead of the colon (`Authorization=ApiKey abc`)
  - parameters of such a header in single quotes, with spaces around `=`, separated by a space or a semicolon, or with a backslash in a value; parameters in double quotes inside JSON that is itself in a JSON text; and parameters on the next line in JSON or `repr` output
  - a credential in an `Authorization` header with a quote that never closes, such as a line that was cut (`Authorization: Token token="abc123`)
  - a default in a tool schema that is reached only through a `$ref`
  - a credential that is split over two messages
  - a credential in code or text whose name is not next to it: as a positional argument (`login("...")`), under another argument name, in a pair (`("api_key", "...")`), or in the approval message of a policy that prints an argument (`Send {api_key}?`)
  - a value with a sign that Markdown reads as formatting, such as `_` or `*`, in a copy of an approval message without its heading (`## ✋ ...`) and the empty line after it, or in a JSON text that is itself in a JSON text: CUGA writes a backslash before the sign, and removes it from the record only after such a heading, up to the list of tools or the code
  - the start of a key of a known format, when CUGA cut the text in the middle of the key before it recorded it, such as a value of more than 1,000 characters in an approval message
  - a credential that an expression puts together, such as `password = prefix + "..."`
  - a YAML block value: `api_key: |` with the value on the next line
  - a write argument (`login(api_key=) -> "..."`) inside a text that is JSON or `repr` output
- **Messages, instructions and tool data** are in the attributes of the OpenTelemetry conventions, such as `gen_ai.input.messages` and `gen_ai.tool.call.result`. See [When a tool shows `kvlistValue`](#when-a-tool-shows-kvlistvalue).
- **Steps** have their input and output in `input.value` and `output.value`: see [Input and output of steps](#input-and-output-of-steps).
- **Large values.** For one value (a result, a parameter list, the messages of one model call), CUGA records at most 500,000 characters, less when it has many entries. The start stays, and `...[too large to record]` shows where something is missing. Of a long conversation the newest messages stay; one message gets at most half of what is left. `max_content_length` is a second, optional limit for each text.
- **Hooks** store what they get and return (`input.value`, `output.value`). With tool hooks, the arguments and the result of a tool are in the trace more than once.
- **Spans of libraries** are sent as the library wrote them. They can hold credentials that a caller passes in the headers of a model call (seen with LiteLLM's `extra_headers`).

With `capture_message_content = false`, CUGA's exporter removes the known attributes for this content from all spans, also from those of libraries. CUGA's own spans have no `user.id` then. These things stay:

- Span names. One can hold a resource address, when an application reads a resource through a mounted FastMCP server.
- On spans of FastMCP, the MCP SDK and the A2A SDK, an allowed list: names of tools and methods, error types, the MCP session ID.
- The name, the ID and the version of an agent, and the names of tools, policies and hook classes. The operator or the developer chooses them, so put no private text in them.
- On CUGA's own spans, the thread IDs (`gen_ai.conversation.id`, `cuga.thread.id`) and `session.id`. The caller can choose their values, so put no private text in them.
- On the spans of model calls, the host and the port of the model's address (`server.address`, `server.port`).
- On spans of other libraries, the thread ID (the caller chooses its value), and the `user.id` or `session.id` that Langfuse's `propagate_attributes` puts there alone.
- Metrics. They are not filtered, whatever the setting says. LiteLLM's OTel metrics, if your application turns them on, hold the response headers of the model provider and can hold user data and tool data.

A tracer provider that the host application or a library (such as LangSmith) set before CUGA is used as it is. CUGA does not filter it, so it can send private text of libraries; a warning in the log says so.

### Input and output of steps

The OpenTelemetry conventions have no names for the input and output of these steps. CUGA uses `input.value` and `output.value` from [OpenInference](https://github.com/Arize-ai/openinference), which tools such as Langfuse show as input and output. The value is always text. `input.mime_type` and `output.mime_type` say which kind: `text/plain`, or `application/json` for a list or an object.

| Step | Input | Output |
|---|---|---|
| `policy_check` | What was checked: the question, the code, `question` and `answer` (the check of an answer judges both), or a tool with its arguments. For the user's reply to an approval request, the code that it was about | `decision` (as in `cuga.outcome`, or `failed`), `policy` and `policy_id`, `confidence` and `reasoning` (why it matched), and the text of the policy: `guidance`, `message`, `context` or `answer`. When no policy applied, `reasoning` says why, and `candidate_policy` is the policy that the model chose, although it does not apply: `policy`, `policy_id`, `confidence`, and `threshold` when the confidence was too low. Both only if CUGA knows them. Also `error` when a part of the check failed, and `further_decisions` when more policies applied |
| `review <name>` | What was judged. For an `auto_continue` with reasoning of the model: `content` and `reasoning` | `verdict` and `explanation`; only the text for `reflection` |
| `run_hook <hook>` | The arguments of the hook | `decision`, and what the hook returned: `message`, `ephemeral_user_message`, `answer` or `details`. The decision is `allowed` when an `after_plan` or `before_tool_call` did not block, otherwise as in `cuga.outcome` |
| `prepare_context` | The user's question | `tools` (the names of the tools that were prepared at the start) and `prompt`. What a model call really got is in its `gen_ai.system_instructions` and, when tools are bound to the model (function calling), in `gen_ai.tool.definitions`. Only `final_answer` when a policy answered instead |
| `route` | The user's question | The next step |
| `prepare_final_answer` | The raw answer | The answer after cleanup and with its citations. Often the same. With sources: `answer` and `sources`, each with `n` (its number in the answer), `filename`, `page` and `snippet`, and with `support` and `support_quote` when the citation was checked |

- A step that raised an error, was stopped or paused has no output.
- `cuga.node ...` has neither: the agent around it has the same question and answer. `plan` has neither.
- A tool call that a hook blocks has the message of the hook as its `gen_ai.tool.call.result`, as the code of the agent gets it.
- A tool call that waits for the user has there what it asks for, such as `kind` and `data`.
- When a run goes on after a pause, the `gen_ai.input.messages` of its `invoke_agent` are the user's reply: a text, or a part of the type `user_reply` with for example `confirmed`, `selected_values`, or `status` and `result`.
- The `gen_ai.output.messages` of a `chat` also have the thinking of the model (type `reasoning`), a refusal (type `refusal`), and a tool call with arguments that are not valid (with `error`), if the provider gives them to CUGA. `finish_reason` is there only when the provider gave one, and never on an `invoke_agent`: see its `cuga.outcome`.
- Some callbacks of LiteLLM write the messages of a model call on the span that is open, under these names (`arize`) or as `gen_ai.input.messages` and `gen_ai.output.messages` (`otel`). On the spans of agents, steps, model calls and tools, CUGA keeps only its own content. Content that your own application sets there under these names is dropped too. To see such a call, read the next section.
- With a tracer provider of your application, CUGA's exporter does not run, and such a callback leaves more on CUGA's spans. This is the same with `capture_message_content` on and off:
  - **Removed** (the value becomes an empty text): prompts, answers and raw requests. These are the names above, `hidden_params`, `guardrail_response`, `image.url.*`, and every `llm.*` name except known safe ones, such as the model, the token counts and the cost. A name of your own such as `llm.foo` becomes empty too.
  - **Stays**, so filter it in your application if it is private: data about the user and the request (`metadata`, `metadata.*`, `user.id`, `session.id`, `litellm.trace_id`), names of tracing products (`langfuse.*`, `langsmith.*`, `wandb.*`), and the error text of a failed call: in `error.message`, `error.stack_trace`, the description of the span's status and the `exception` event.
  - With a span of your own around the call, the callback writes all of this there, and not on CUGA's span.
- `OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT` can cut the JSON in these values too, also with `content_format = "structured"`. Use `max_content_length` instead.

### Your tool or hook calls a model itself

When a tool or a hook calls a model without LangChain, for example with `litellm.completion(...)`, CUGA has no `chat` span for that call. The best way to see it is a span of your own around the call. A library such as LiteLLM then writes its data there:

```python
from opentelemetry import trace
with trace.get_tracer("my-app").start_as_current_span("summarize"):
    answer = litellm.completion(model=..., messages=...)
```

With LiteLLM's callback `otel`, the environment variable `USE_OTEL_LITELLM_REQUEST_SPAN=true` also gives the call a span of its own, `litellm_request`. That does not help for a callback that sends to its own service, such as `arize`: its span is not in CUGA's trace.

### When a tool shows `kvlistValue`

The conventions require messages and tool data as lists and objects, not as text. Some tools do not support that yet, and show raw `kvlistValue` or `arrayValue`, or nothing. Then set:

```bash
export DYNACONF_OBSERVABILITY__OTEL__CONTENT_FORMAT=json   # default: structured
```

CUGA then records the same content as JSON text, under the same names. A value that is text already stays as it is. The setting also applies in the registry process, and when your application set the tracer provider. It does not change spans of libraries. `max_content_length` applies to each text inside the JSON, so the JSON stays valid. The standard variable `OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT` cuts the whole JSON text, so do not use it with this. Any other value of the setting gives a warning and means `structured`.

### Known key formats

CUGA also hides these keys when no name is next to them, as in `login("ghp_...")`. It finds them by their start and their length.

| Key | How it starts |
|---|---|
| Anthropic, OpenAI, OpenRouter, Langfuse | `sk-ant-`, `sk-proj-`, `sk-svcacct-`, `sk-admin-`, `sk-or-`, `sk-lf-`; also `sk-` with at least 32 letters and digits |
| Groq, Hugging Face | `gsk_`, `hf_` |
| GitHub, GitLab | `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`, `glpat-` |
| AWS access key ID | `AKIA`, `ASIA` |
| Google | `AIza` |
| Slack | `xoxb-` and the other `xox?-` types, `xapp-`, each with a digit after it |
| Stripe | `sk_live_`, `sk_test_`, `rk_live_`, `rk_test_` |
| Private key | `-----BEGIN ... PRIVATE KEY-----`, with the lines of the key after it |
| JWT | `eyJ`, with three parts |

- An example key in a text, such as the one in the documentation of AWS, is hidden too.
- These are sent: a key directly after a letter, a digit, `-` or `_`, such as `%3Dghp_...` in an encoded URL; a private key as a list of lines or in separate quoted strings; a shorter key, such as a `sk-` key of a LiteLLM proxy; and the part of a key that another program cut, when it is too short.
- Many credentials have no format of their own, such as an AWS secret access key or the keys of Azure and IBM Cloud. CUGA finds those only by their name.

## What other services receive

An MCP server that CUGA calls receives the trace ID, also an external one: the MCP client library sends it with each call.

CUGA does not send the ID of the user who is logged in to the server with the trace. The library also sends the whole OpenTelemetry baggage of the active context:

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
