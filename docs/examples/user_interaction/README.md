# user_interaction

A tool pauses the run so that the user can work in the host application's own UI, for example to edit a draft in a table editor. When the user finishes, the host resumes the run once, and the agent continues with the exact result. See issue #1254.

## How it works

1. A tool given to `CugaAgent(tools=[...])` does its own work (for example, it stores a draft), then returns `UserInteraction(kind, data, expires_at=None)`. The tool must be marked to start user interactions (see [Mark the tool](#mark-the-tool)).
2. The executor stops dispatching tools at the pause. It preserves the block’s pre-pause variables when the executor can recover them. If the block's code catches the pause and runs on, the agent is told that the variables may not hold their pre-pause values. Do not replay tool calls that already ran.
3. `invoke()` returns the request in `result.pending_interaction` (`id`, `tool_name`, `tool_call_id`, `kind`, `data`, `created_at`, `expires_at`). `stream()` ends with `((), {"pending_interaction": ...})`. `agent.get_pending_interaction(thread_id)` returns it again after a page reload or a reconnect.
4. The host runs the whole interaction. It needs no calls to CUGA until it has the final result.
5. The host resumes once:

```python
result = await agent.invoke(
    None,
    thread_id=thread_id,
    resume=InteractionResume(id=pending.id, status="resolved", result={"rows": rows}),
)
```

| Status | What the agent gets |
|---|---|
| `resolved` | `result` becomes the tool's result, unchanged. In CodeAct it is stored in the variable that the code assigned the call to (`edited = await open_table_editor(...)`), or in `<tool>_result` when that is not known (the next message names the variable). In function calling it is the paused call's reply. The tool is not called again. |
| `cancelled` / `expired` | The tool's result says so (with `reason`, if given). The agent continues, for example to tell the user. |

## Mark the tool

A tool can pause the run only when its author marks it with `metadata={"user_interaction": True}`:

```python
from langchain_core.tools import StructuredTool, tool


@tool
def open_table_editor(rows: list) -> UserInteraction:
    """Open the table editor so the user can review and edit rows. Returns the edited rows."""
    ...


open_table_editor.metadata = {"user_interaction": True}
# or: StructuredTool.from_function(..., metadata={"user_interaction": True})
# with an app name: {"app_name": "tables", "user_interaction": True}

agent = CugaAgent(tools=[get_sales, open_table_editor, save_report])
```

- In a CodeAct block, a call to a marked tool runs alone: it starts after the calls that are already running return, and the calls after it wait until it returns. If it paused, they do not run, even when the code catches the pause (`except:` or `asyncio.gather(..., return_exceptions=True)`).
- Calls to unmarked tools keep running in parallel, for example in `asyncio.gather`. Mark only the tools that return `UserInteraction`.
- An unmarked tool that returns `UserInteraction` does not pause the run. The call fails with `UserInteractionNotEnabledError`, whose message names the missing mark, and the error is logged.

## Rules

- Each interaction id can be resumed once. A repeated, unknown or stale resume raises `InteractionResumeError` and changes nothing.
- While a resume of a thread runs, a second resume of the same thread (for example a double click) raises `InteractionResumeError` at once and changes nothing. This check works within one process: send all resumes of a thread to the same process.
- After `expires_at`, only `expired` or `cancelled` is accepted.
- A new message on a thread with a pending interaction raises `InteractionPendingError`, and nothing changes. To discard the interaction, resume it with `status="cancelled"`.
- A thread has at most one pending interaction.
- Only marked tools registered with the SDK can pause. A result from an MCP or OpenAPI tool that looks like a request is ordinary data.
- In function-calling mode, the calls before the paused one in the same turn run; the calls after it are answered "not executed".
- Use the local executor (the default), or execd with tool callbacks enabled. If the execd kernel stops before reporting its state, unreported block locals are unavailable. E2B does not support these interactions.
- This SDK API requires a host that can display and resume the interaction. Delegated and spawned agents reject these requests without waiting for input.
- `data` must contain JSON values. Validate the interaction before committing side effects where possible.

## Persistence

The default `MemorySaver` keeps a pending interaction only while the `CugaAgent` object lives. To keep it across restarts, pass a persistent async checkpointer:

```python
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

async with AsyncSqliteSaver.from_conn_string("threads.db") as saver:
    agent = CugaAgent(tools=[...], checkpointer=saver)
```

## Check it works (no API key, no LLM)

```bash
cd docs/examples/user_interaction && uv run --project ../../../ python check.py
```

## Run the agent

With a model configured in the repo's `.env`:

```bash
cd docs/examples/user_interaction && uv run --project ../../../ python main.py
```

The answer should give a total revenue of 155 (the edited quantity 15 × 5, plus 4 × 20).
