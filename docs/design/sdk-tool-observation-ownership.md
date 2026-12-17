# SDK tool observation ownership

This contract is separate from #1133 metadata/privacy changes.

## Decision

Separate trace ancestry from who writes **tool** observations. For strict complete
tool outcomes, recommend an explicitly constructed CUGA-managed Langfuse handler.
Do not silently convert, mutate, or substitute an existing caller handler.

| Mode | Root / chain / generation owner | Tool observation owner | Terminal contract |
|---|---|---|---|
| Existing SDK tracing | SDK root + SDK Langfuse callbacks | CUGA recorder | One completed tool observation for each completed/interrupted known CUGA tool invocation |
| Existing supplied stock handler | Caller | Caller callbacks, with existing CUGA fallback for unrepresented routes. For a LangChain tool that CUGA calls inside its own wrapper (MCP and runtime tools through `ActivityTracker.invoke_tool`, ToolGuard), CUGA does not record the call only when the caller's handler received both the start and the end (result or error) of the inner `tool.ainvoke`. Argument errors before the call, timeouts and cancellation are recorded by CUGA. An inner `tool.ainvoke` after an outer one does not reach the handler again | Compatibility unchanged; returned provider errors may look successful, cancellation may be unfinished |
| Explicit `create_sdk_tool_handler()` | Caller root; inherited public chain/generation callbacks | CUGA recorder only | Same CUGA terminal contract without a duplicate callback tool span |

## Explicit opt-in API

```python
from cuga.backend.observability.langfuse_sdk import create_sdk_tool_handler

# trace_id is required with langfuse_trace_id: it must be the same id. Without it, the
# handler writes chain and model observations to a new trace and CUGA writes tool
# observations to known_trace_id, so one run becomes two traces. CUGA logs a warning
# when the two ids differ.
handler = create_sdk_tool_handler(trace_id=known_trace_id)
# Supply to CugaAgent(callbacks=[handler]) or this invocation only.
result = await agent.invoke(
    message,
    config={
        "callbacks": [handler],
        "configurable": {"langfuse_trace_id": known_trace_id},
    },
)
```

Alternatively invoke within a caller-owned active Langfuse root. Root ownership
is not transferred to CUGA. A configured trace ID is an ancestry link, not proof
that a backend has stored a root. The new tool writer does not inspect private
handler context/run maps to discover tool ancestry. Existing callback-reuse
logic is unchanged; this is not a claim that all legacy callback code avoids
private fields. The factory's `trace_id` alone is not tool ancestry: pass the
same id as `configurable.langfuse_trace_id`, or run inside an active root.

The factory uses only public `on_tool_start`, `on_tool_end`, `on_tool_error`
overrides. All chain/model methods behave as inherited: the chain methods forward
every argument and return value unchanged, and only remember the chain's span
(see "Parents of tool and hook observations"). It creates a **new**
handler, not an adapter around arbitrary live callback state. `ignore_agent` is
a read-only, broader LangChain property, not a mutable per-run tool switch in
Langfuse4.5.1, and is not used.

## Compatibility and preconditions

- Existing configurations and original handler objects are untouched by default.
- Use exactly one Langfuse tool ownership policy in a run. A stock handler beside
  a managed handler violates the strict guarantee; CUGA emits a fixed
  diagnostic at the start of `invoke`, the supervisor and `stream` (SDK-owned and
  caller-owned) and preserves supplied callbacks rather than silently deleting one.
- A managed handler suppresses all its tool callbacks, including non-CUGA tools.
  Dedicate it to CUGA-managed runs; do not reuse it as the sole callback for
  arbitrary LangChain tools outside CUGA instrumentation.
- Tracing requires enabled settings and keys. No keys means no tool observations,
  never a hidden remote-client creation. Missing active root and explicit trace
  ID emits a diagnostic at that same boundary (invoke, supervisor and both stream
  paths); never fabricate a new unrelated trace.
- Preserve original tool returns, exceptions, denial payloads, arguments, prompt
  messages, callback objects, and invocation result shape. Do not raise a fake
  exception to make telemetry appear failed.
- Guarantee is scoped to instrumented direct, ToolGuard, registry and MCP routes,
  not arbitrary third-party code that bypasses CUGA's recording boundary.

## Parents of tool and hook observations

With the SDK's handler or a `create_sdk_tool_handler()` handler:

```
cuga.invoke
└─ CugaLiteSubgraph … sandbox            (chain, LangChain handler)
   ├─ get_order                          (tool, opened before the hooks)
   │  ├─ hook.before_tool_call           (span: input = tool and args, output = decision)
   │  │  ├─ policy.verdict               (event that the hook records)
   │  │  ├─ policy model call            (generation that the hook records)
   │  │  └─ lookup_account               (a tool or step that the hook records)
   │  └─ hook.after_tool_call
   ├─ find_tools                         (tool)
   └─ hook.before_llm_call               (a hook outside a tool call)
```

- **Step.** LangChain calls a handler in a task of its own, so the chain span that
  the handler makes current is not current in the step's code. The CUGA handler
  class therefore remembers the span of each running chain by run id: after the
  base `on_chain_start` returns it reads the current span with the public
  OpenTelemetry API. It reads no private field of the base handler. A tool or
  hook observation takes the span of the run in `ensure_config()` as its parent,
  when that span is in the trace the observation belongs to (the current
  observation's trace, else `configurable.langfuse_trace_id`). In every other case
  the parent is chosen as before.
- **Tool.** A call that CUGA wraps (a direct LangChain tool, any tool with
  lifecycle hooks) opens its `tool` observation before the call and its
  `before_tool_call` hooks, keeps it current, and closes it after the
  `after_tool_call` hooks. `record_tool_call` fills that observation in instead of
  making a second one. Registry and MCP tool calls with no hooks are still
  recorded when they end (start time moved back by the duration); they get the
  step as parent too, but nothing can nest under them.
- **Hook.** Each call of a hook method that a hook implements is one `span`
  named `hook.<name> (<hook class>)`, with the arguments as input and the decision
  (outcome, message, answer, details) as output. A method whose body only returns
  `None` (the default of `AgentHooks`, or of a host library's own base class) gets none. A
  hook that raises is marked as an error. The span is current while the hook
  runs, so Langfuse observations that the hook makes (events, generations,
  `observation(...)` steps, tool calls recorded with `ToolCallTracker`) are its
  children. A LangChain model call inside a hook keeps the callbacks of the step
  and so stays a child of the step, not of the hook.
- **Caller's stock handler.** No tool observation is opened early: that handler
  owns the tool observations. Hook observations are still made, under the current
  observation.
- `find_tools` gets a `tool` observation. It is not added to the tracked tool
  calls. With a caller's stock handler, which does not see this call, it is
  recorded when it ends.
- **Same tool name inside a call.** An open tool observation is filled in only by
  the record of its own call. A tool that calls another tool of the same name
  keeps its observation, and the inner call gets one of its own under it.

## Terminal state

Observation ownership is decided before execution. The authoritative recorder
captures success, exception, real guard denial or provider error, timeout and
cancellation. Tracked aliases are matched by exact delegated callable. Guard
fallback coverage still uses tool names; arbitrary same-name nesting is not
guaranteed to have invocation-identity deduplication. Arbitrary returned `error`
dictionaries are not reinterpreted as failure verdicts. The public callback tool span never starts in managed mode,
so cancellation cannot leave an orphan of that kind.

Cancellation is cooperative. SDK-owned stream cleanup grants a bounded caller
wait (500ms, or immediate on second cancel), not forced thread/task termination.
A cancellation-suppressing worker can outlive the caller and delay process exit.
When it does, the SDK keeps a strong reference to the detached driver task until
it finishes and ends the root `cuga.stream` observation at once with
`level=ERROR`, so the trace does not stay open while the worker runs.
Normal close waits. Caller-owned stream context stays in the calling task.

## Validation and remaining scope

Synthetic Mac tests use Langfuse4.5.1 and langchain-core1.6.12, real SDK preparation
and real OTLP export to loopback. Models and registry/MCP transport are stubs.
No credentials, external endpoints, live provider or production data are used.
Real Langfuse backend readback is unavailable (container daemons not running).
Explicit flush only after run/context closure; no per-run network flush.

The original four stock-handler failure probes remain strict expected failures,
while corresponding managed-handler probes must pass. No diagnostic-event
machinery or new outcome metadata is introduced.
