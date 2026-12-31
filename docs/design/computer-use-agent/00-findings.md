# Computer-use agent: what CUGA provides today

Status: verified baseline at `053afb67` (origin/main, v0.4.5-19, 2026-11-19). Read-only review.

## 1. Scope

- Read: the CugaLite loop, `src/cuga/sdk.py`, hooks, policies, human-in-the-loop nodes, the
  server stream loop and thread lease, the browser path, `pyproject.toml`, `uv.lock`, Dockerfiles,
  Helm, `.github/workflows`, `conftest.py`, the tests named below, both `AGENTS.md` files.
- Nothing was executed (no tests, imports or installs). A conclusion drawn by following code
  paths is marked "(read, not run)".
- Outside sources studied by this design set, read from local clones, not installed or run:
  browser-use 1.0.6 at `ccbdb809` (2026-11-17), browser-use tag 0.13.14 at `2cc71890`
  (2026-10-26), browser-harness 0.1.14 at `fe4a2cd3` (2026-11-18).
- Paths are relative to the repository root. `N/` = `src/cuga/backend/cuga_graph/nodes/`,
  `L/` = `N/cuga_lite/`.

## 2. How a CugaLite turn runs today

SDK graph: `START → CugaLiteSubgraph → SDKCallback → (SuggestHumanActions → WaitForResponse) |
FinalAnswerAgent → END`, compiled with a checkpointer and `interrupt_before=["WaitForResponse"]`
(`src/cuga/sdk.py:2594-2617`, `:2757-2767`). The subgraph is the shared three-node loop
`START → prepare → call_model ↔ sandbox` (`N/cuga_agent_core/graph/shared_graph.py:30-74`,
`L/cuga_lite_graph.py:181-240`).

| Step | In | Out | Where |
|---|---|---|---|
| `prepare` | state, `config["configurable"]` | `Command(goto="call_model")` with `prepared_prompt`, `step_count=0`, `tool_calls_used_run=0`, VERIFY counters 0; fills `adapter._tools_context` | `L/adapter/prepare_node.py:86-892` |
| — policy match | intent guard, playbook, tool guide | block → END, or guidance in metadata; skipped when `user_approved` | `L/adapter/prepare_node.py:147-174` |
| — tools | provider listing on every entry; `find_tools` above 35 tools; raw `coroutine`/`func` of each tool into `_tools_context`; skills, runtime filesystem/shell, spawn tools | namespace for the block | `L/adapter/prepare_node.py:180-278`, `:422-457`, `:461-536` |
| — prompt | `cuga_lite_execution_mode` | FC prompt or CodeAct prompt | `L/adapter/prepare_node.py:786`, `:804` |
| `call_model`, CodeAct | history, prompt, variables | code → `sandbox`; text → END (or auto-continue) | `N/cuga_agent_core/graph/shared_nodes.py:73-445` |
| — order | approval resume (`:81-82`), system content + hook text (`:89`), variables addendum outbound only (`:92-105`, `:184-185`), summarisation (`:127-137`), budget-exhausted pass (`:228-234`), bind tools (`:236-240`), FC seam (`:252-266`), model call (`:268`), code extraction (`:278-280`), step limit (`:296-308`), approval check (`:311-317`), route (`:330-339`), empty retry (`:342-379`), auto-continue (`:381-410`), END (`:411-443`) | | |
| `call_model`, function calling | same, tools bound natively | translated block + plan → `sandbox`; all calls answered at planning → `call_model`; no calls → END | `L/adapter/graph_adapter.py:585-854` |
| — order | no-op in CodeAct (`:620-621`), refuse when nothing is bound (`:630-635`), replay-safe outbound messages (`:637-651`), provider recovery (`:653-661`), plan (`:723-736`), answered-at-planning turn (`:737-760`), approval on the block (`:762-774`), to sandbox with `fc_pending` (`:776-784`), empty retry (`:786-804`), Python fence = one correction (`:806-830`), END (`:832-854`) | | |
| `sandbox` | `state.script`, variables, `_tools_context` | `Execution output:` text, or one `ToolMessage` per call id; variables; budget counters; a dict loops to `call_model` | `L/adapter/sandbox_node.py:129-597`, `N/cuga_agent_core/graph/shared_graph.py:60-66` |
| — order | deny → END (`:134-138`), namespace = variables + tools (`:163-172`), FC overlay (`:178-182`), `after_plan` hook (`:211-238`), VERIFY (`:244-303`), one-tool cap (`:322-332`), execute, local when FC (`:334-348`), FC replies (`:365-376`), keep variables (`:393-401`), reflection, CodeAct only (`:406`), messages (`:477-504`) | | |
| `SDKCallback` | subgraph's final state | `tool_approval` → `SuggestHumanActions`; else output formatter, then `FinalAnswerAgent` | `src/cuga/sdk.py:2525-2586` |
| `SuggestHumanActions`, `WaitForResponse` | `hitl_action` | action JSON appended to `messages`; graph stops before `WaitForResponse`; on resume `interrupt()` returns the response, `hitl_action` is cleared, control returns to the sender | `N/human_in_the_loop/suggest_actions.py:23-27`, `N/human_in_the_loop/wait_for_response.py:26-39` |
| `FinalAnswerAgent` | `final_answer`, sender `CugaLite` | passed through (answer function, citations), no new model call | `N/answer/final_answer.py:74-94`, `:187-197` |

Approval pause and resume:

1. Pause. `ToolApprovalHandler.check_and_create_approval_interrupt` runs on the block. A matched
   policy, or a failed check, returns `Command(goto=END)` with `final_answer` = a Markdown banner,
   `hitl_action` = `FollowUpAction(action_id="tool_approval")`, `script` = the block
   (`N/cuga_agent_core/policy/tool_approval_handler.py:124-213`, `:249-310`).
2. `SDKCallback` routes to `SuggestHumanActions`, the graph stops before `WaitForResponse`, and
   `invoke` returns the banner as `answer` (`src/cuga/sdk.py:2563-2570`, `:3368-3426`) (read, not run).
3. Resume. `invoke(None, thread_id, action_response=...)` sends `Command(resume=...)`
   (`src/cuga/sdk.py:3135-3182`). `SDKCallback` reads only `confirmed`: truthy sets `user_approved`
   and re-enters `CugaLiteSubgraph`; falsy ends with "Execution Cancelled" (`src/cuga/sdk.py:2533-2560`).
4. Re-entry starts at `prepare` (policy skipped, counters reset, FC plan kept); `call_model` sends
   the stored `script` to `sandbox` (`N/cuga_agent_core/graph/shared_nodes.py:81-82`, `tool_approval_handler.py:92-121`).

Function-calling path (`cuga_lite_execution_mode = "function_calling"`; default `codeact`,
`src/cuga/settings.toml:113`):

- `plan_tool_calls` turns a turn's `tool_calls` into one Python block. Per call:
  `try: tool_result_<id> = _fc_keep(await <tool>(**{json})); _fc_ok(id, var)` /
  `except Exception: _fc_failed(id, e)`; a non-identifier name goes through `_fc_tools`. A call
  with no name, an unknown tool, unparsable or non-JSON arguments, or a provider-invalid call gets
  its error reply at planning and emits no code (`L/adapter/fc_actions.py:189-295`).
- The same `sandbox` step runs the block, with `_fc_keep`, `_fc_ok`, `_fc_failed` injected
  (`L/adapter/fc_actions.py:309-349`), on the local executor whatever the Python backend
  (`L/adapter/sandbox_node.py:344`).
- `replies_from_execution` returns one `ToolMessage` per issued id, in order: the value as text
  (batch-trimmed), an error text, or a timeout / not-run text (`L/adapter/fc_actions.py:352-421`).
- `one_tool_per_step`: in FC, calls at index > 0 get "Deferred: step discipline is on..." and do
  not run (`L/adapter/fc_actions.py:55-58`, `:227-230`). In both modes the block's tool-call cap is
  1, so a second call raises "One tool call per step..." (`L/adapter/sandbox_node.py:322-332`,
  `L/tracking/tracker.py:408-416`). Default `off` (`src/cuga/settings.toml:117`).

## 3. Where the guarantees live

| Guarantee | Enforced at | Default | What the model or caller sees when it trips |
|---|---|---|---|
| Tool approval | per block: `N/cuga_agent_core/graph/shared_nodes.py:311-317`, FC `L/adapter/graph_adapter.py:762-774`; matcher `src/cuga/backend/cuga_graph/policy/agent.py:1357-1469` | needs a `ToolApproval` policy; `policy.enabled = true` (`src/cuga/settings.toml:277`) | caller: banner as `answer`, `hitl_action` on the thread; model: nothing until resume |
| Pre-execute VERIFY | `L/adapter/sandbox_node.py:244-303`, `L/reflection/pre_execute.py:129-175` | off (`src/cuga/settings.toml:30`); skipped for read-only blocks, after 2 revises in a row or 5 per run (`L/reflection/pre_execute.py:33`, `:38`) | block not run; "VERIFY ..." rewrite message (`L/reflection/pre_execute.py:269-285`); in FC every id gets it |
| Tool-call budgets | every coroutine in the block namespace is wrapped (`L/executors/code_executor.py:155-172`, `L/tracking/tracker.py:452-497`); checks `L/tracking/tracker.py:358-430` | run 256, block 100, thread 2000 (`src/cuga/settings.toml:126-128`) | the call raises "Tool call limit reached: ..."; a spent run or thread budget makes the next model call tool-less with "write the final answer now" (`N/cuga_agent_core/graph/shared_nodes.py:51-56`, `:228-240`) |
| Step limit | `N/cuga_agent_core/graph/graph_nodes.py:232-256`, `:294-326` | 70 (`src/cuga/settings.toml:97`) | turn ends: `answer` and `error` = "Maximum step limit (70) reached..."; FC pending ids get "Not executed: the step limit..." (`L/adapter/graph_adapter.py:99`, `:701-718`) |
| Block timeout | `L/executors/local/local_executor.py:119-160`, value from `L/executors/code_executor.py:296-303` | 30 s (`src/cuga/settings.toml:98`) | CodeAct: "Execution timed out after 30 seconds", calls started, kept variables, partial stdout; FC: unreached ids get "Tool 'x' timed out after 30s..." (`L/adapter/fc_actions.py:362-368`) |
| Per-call timeout | registry and combined providers, `call_api` helper, execd only (`L/providers/registry.py:75-97`, `L/providers/combined.py:133-141`, `L/executors/common/call_api_helper.py:72`, `:167`) | 30 s (`src/cuga/settings.toml:125`) | `TimeoutError`; FC reply "Tool 'x' failed: Tool call 'x' timed out after 30 seconds" (`L/adapter/fc_actions.py:352-359`) |
| Output trimming | CodeAct `L/executors/code_executor.py:39-58`; FC per batch `L/adapter/fc_actions.py:111-129` | 70 000 chars (`src/cuga/settings.toml:138`) | "[Output trimmed to N chars]" / "[result truncated: N characters of output remain for this batch]" |
| Variables | kept by the executor (`L/executors/code_executor.py:322-349`), stored whole (`src/cuga/backend/cuga_graph/state/agent_state.py:878-903`); summary outbound only (`N/cuga_agent_core/graph/shared_nodes.py:92-105`, `:176-185`) | keep all (`src/cuga/settings.toml:96`); summary 12 000 chars (`:139`), 5 000 per preview (`agent_state.py:292-296`) | values never trimmed; the summary is cut |
| Tool-call tracking | `L/tracking/tracker.py:204-268`, `L/adapter/sandbox_node.py:509-513` | off unless `invoke(track_tool_calls=True)` | `InvokeResult.tool_calls`: name, arguments, result, app, operation id, timestamp, duration, error, succeeded, pagination |
| Run receipt | `src/cuga/sdk.py:3109-3124`, `src/cuga/backend/cuga_graph/utils/run_receipt.py:25-46` | off (`src/cuga/settings.toml:18`); `invoke()` only | `InvokeResult.receipt`: tokens, call counts, timings; no cost |
| Lifecycle hooks | section 4.7 | none | per hook; `InvokeResult.hook_events` |
| Tool guard | provider-tool wrapper `L/providers/toolguard.py:250-296` | needs policy storage and guard code for the tool | the tool returns `{"error": "Tool call blocked by policy: ...", "blocked_by_policy": True, ...}`; code continues |
| Context summarisation | `N/cuga_agent_core/graph/shared_nodes.py:127-137`, `src/cuga/backend/cuga_graph/utils/context_management_utils.py:400-481` | on, at 70 % of the window, keeps the last 10 messages (`src/cuga/settings.toml:358-367`) | older messages replaced by one summary in the stored history; on summariser failure only the last 10 are kept (`src/cuga/backend/cuga_graph/utils/context_summarizer.py:327-348`) |
| Empty-reply retry | `N/cuga_agent_core/graph/shared_nodes.py:342-379`, `L/adapter/graph_adapter.py:786-804` | once per turn | one user message "Your last reply was empty..." (`N/cuga_agent_core/graph/graph_nodes.py:26-29`) |
| Malformed calls | CodeAct `N/cuga_agent_core/execution/code_extraction.py:23-52`; FC `L/adapter/fc_actions.py:222-292`, `L/adapter/graph_adapter.py:806-830` | — | CodeAct: no extractable code → the text is the answer; FC: an error `ToolMessage` per bad call; a Python fence gets one correction, a second is delivered as the answer |
| Provider recovery | CodeAct `L/adapter/graph_adapter.py:356-373`, `:431-446`; FC `:522-583` | — | CodeAct: a rejected native call, or an empty reply with `tool_calls`, becomes a code block; FC: `failed_generation` becomes a call, a retryable rejection is retried once, a second failure ends the turn with "The model provider rejected the request twice..." (`:94-97`, `:653-661`) |

## 4. Seams a new agent type can use

### 4.1 `CoreGraphAdapter` (`N/cuga_agent_core/graph/graph_nodes.py:33-229`)

- Attributes: `messages_key` (required), `metadata_key = "cuga_lite_metadata"`,
  `execute_node_name = "sandbox"`, `sender_name = "CugaLite"` (`:41-47`). Abstract:
  `get_messages`, `resolve_max_steps` (`:49-55`).
- Hooks and defaults (`:57-229`): `get_variable_manager` (`state.variables_manager`),
  `get_metadata`/`set_metadata`, `get_few_shot_messages` (`[]`), `get_pi` (`None`),
  `prepare_system_content` (prompt unchanged), `get_variables_storage`, `get_tracker` (`None`),
  `get_invoke_config` (`{}`, never called, section 9), `resolve_bind_tools` (`None`),
  `ainvoke_model` (`bound.ainvoke`), `execute_call_model_fc` (`None`), `normalize_response`,
  `get_tools_needing_probing` (empty), `on_response_processed` (no-op), `build_metadata_update`,
  `classify_auto_continue` (`False`).
- Can: own the message key, step limit, per-call system text, tool binding, the model call (the
  place to attach an image to outbound messages) and, through `execute_call_model_fc`, the whole
  model turn. Cannot: add a node, or change what `SDKCallback` reads; it writes `user_approved`
  into `cuga_lite_metadata` by name (`src/cuga/sdk.py:2543-2547`).
- Precedent: the supervisor implements the two abstract methods and five hooks and brings its own
  prepare and execute nodes (`N/cuga_supervisor/supervisor_graph_adapter.py:34-150`,
  `N/cuga_supervisor/cuga_supervisor_graph.py:100-110`): adapter 150 lines, state 107, prepare
  390, execute 481.

### 4.2 `build_agent_graph` and the shared `call_model`

- `build_agent_graph` (`N/cuga_agent_core/graph/shared_graph.py:30-74`) wires `START → prepare`;
  nodes route by `Command`; an execute node's dict result loops to `call_model` (`:60-66`); the
  graph is returned uncompiled. With no fourth node, observation after an action happens inside
  the execute node or the tool.
- `create_call_model_node` (`N/cuga_agent_core/graph/shared_nodes.py:59-445`) gives a new graph
  approval resume, summarisation, budget-exhausted synthesis, step limit, approval check, empty
  retry and auto-continue (order in section 2). Its CodeAct path sends dict messages with string
  content and renders a stored tool result as `Tool result (name):` text (`:140-209`).

### 4.3 Function-calling seam (`execute_call_model_fc`)

- Default `None` (`N/cuga_agent_core/graph/graph_nodes.py:136-163`); CugaLite's override is the
  native loop of section 2 (`L/adapter/graph_adapter.py:585-854`). Can: native calls with approval,
  VERIFY, budgets, block timeout, replay-safe history. Cannot: reply with anything but text.

### 4.4 `ToolApprovalHandler` (`N/cuga_agent_core/policy/tool_approval_handler.py:33-367`)

- Static methods keyed on the adapter's `metadata_key`, `messages_key`, `sender_name`,
  `execute_node_name`: `check_and_create_approval_interrupt(adapter, state, code, content, config,
  ai_message=...)` (`:124-213`), `handle_approval_resumption` (`:92-121`), `handle_denial` (`:347-367`).
- Can: pause before an action. Cannot: see arguments as data or the page, approve one call of a batch, ask a question.

### 4.5 `ToolProviderInterface` and wrappers (`L/providers/base.py:23-64`)

- Interface: `get_apps`, `get_tools(app_name)`, `get_all_tools`, `initialize`. Nothing else.
- `DirectLangChainToolsProvider` (`L/providers/langchain.py:18`; SDK `tools=` become app
  `runtime_tools`, `src/cuga/sdk.py:2188`), `ToolRegistryProvider` (`L/providers/registry.py:325`),
  `CombinedToolProvider` (`L/providers/combined.py:200`), `ToolGuardingToolProvider`
  (`L/providers/toolguard.py:36`, installed by `CugaAgent`, `src/cuga/sdk.py:2194-2199`), the hooks
  wrapper (`src/cuga/backend/hooks/registry.py:484-520`).
- `prepare` lists tools on every entry (`L/adapter/prepare_node.py:180-238`). Can: supply UI
  tools. Cannot: open or close anything per run or per thread (section 5, item 1).

### 4.6 Policy system

- Types: playbook, intent guard, tool guide, tool approval, output formatter; `custom` exists but
  no matcher asks for it (`src/cuga/backend/cuga_graph/policy/models.py:9-17`). Triggers: natural
  language, keyword, app, state, tool, always (`policy/models.py:54-126`); `ToolApproval` has none
  (`policy/models.py:279-307`).
- Where: intent guard, playbook and tool guide once per `prepare` entry
  (`L/adapter/prepare_node.py:147-174`); tool approval per block (section 3); output formatter in
  `SDKCallback` (`src/cuga/sdk.py:2573-2576`). An intent guard ends the turn with its response
  (`src/cuga/backend/cuga_graph/policy/enactment.py:332-383`); an error while matching means "no
  policy" (`enactment.py:231-233`).
- Can: block a request, add guidance once, edit tool descriptions, require approval, reformat the
  answer. Cannot: react to the page within a turn (section 5, item 14).

### 4.7 Lifecycle hooks (`CugaAgent(hooks=[...])`, `src/cuga/sdk.py:2006`, `src/cuga/backend/hooks/__init__.py:6-16`)

| Hook | Called | What it can change |
|---|---|---|
| `session_start` | first message of a thread | observe |
| `on_user_message` | each user message (`invoke` only) | an `answer` is returned without running the agent (`src/cuga/sdk.py:2955-2962`) |
| `before_llm_call` | each model call | text appended to this call's system prompt (`L/adapter/graph_adapter.py:337-343`) |
| `after_llm_call` | each model output | observe (`src/cuga/backend/hooks/registry.py:560-573`) |
| `after_plan` | before a block runs; in FC, the translated block | a message blocks the block; the model sees it (`L/adapter/sandbox_node.py:211-238`) |
| `before_tool_call` | before each hooked tool call, with name and arguments | a message raises `HookBlocked`; FC turns it into an error reply, CodeAct into a block error (`src/cuga/backend/hooks/registry.py:276-285`, `:380-388`) |
| `after_tool_call` | after each hooked tool call | a note appended to a string result, a `hook_note` key on a dict, else carried to the next model call (`registry.py:300-322`) |
| `before_reply` | before `invoke()` returns | a message sends the agent back (a new user turn, at most twice); an `answer` replaces the reply (`src/cuga/sdk.py:2963-2977`) |
| `on_task_end` | after the final answer | observe |

- Hooked tools: `tools=`, `tool_provider=`, `add_tool()`, injected knowledge tools
  (`src/cuga/sdk.py:2089-2098`, `:2428-2439`, `:3726-3734`). Tools that `prepare` injects
  (`find_tools`, todos, skills, runtime filesystem/shell, spawn) are not hooked
  (`L/adapter/prepare_node.py:273`, `:490`, `:528`).
- `stream()` runs only the model, plan and tool hooks (`src/cuga/sdk.py:3544-3545`); a run paused
  for approval gets no `before_reply` or `on_task_end` (`:2966-2968`).
- Can: a per-call veto that sees arguments, per-step reminders, notes on observations. Cannot:
  pause for a human, read graph state, or see the page.

### 4.8 Human in the loop (`N/human_in_the_loop/followup_model.py`)

- `ActionType` (`:10-19`): `natural_language`, `button`, `multi_select`, `single_select`,
  `select`, `text_input`, `confirmation`.
- `FollowUpAction` (`:35-68`): required `action_id`, `action_name`, `description`, `type`,
  `callback_url`; optional data, options, input-validation fields, `timeout_seconds`, `return_to`.
- `ActionResponse` (`:205-237`): required `action_id`, `response_type`, `timestamp`; optional
  `text_response`, `selected_values`, `selected_options`, `button_clicked`, `confirmed`, and more.

| Action id (`src/cuga/backend/cuga_graph/utils/nodes_names.py:22-30`) | Producer | On the `CugaAgent` path |
|---|---|---|
| `tool_approval` | `ToolApprovalHandler` (`tool_approval_handler.py:275-282`); supervisor ACP permission (`N/cuga_supervisor/nodes/execute_agent_tool.py:172`) | yes, the only one |
| `agent_approval` | supervisor plan approval (`execute_agent_tool.py:120-157`), from server config (`src/cuga/backend/server/main.py:3348`) | no |
| `flow_approve`, `new_flow_approve` | factories with no caller (`followup_model.py:71-94`) | no |
| `consult_with_human` | none; a constant | no |

## 5. Facts that constrain a computer-use design

1. Providers have no lifecycle: the interface is listing plus `initialize` (`L/providers/base.py:23-64`),
   and `CugaAgent.aclose()` closes only the knowledge client (`src/cuga/sdk.py:2684-2701`). A
   browser session must be opened and closed outside the provider and the loop.
2. The tool namespace belongs to the compiled graph: `_tools_context` is one dict per graph
   (`L/cuga_lite_graph.py:206`), written by every `prepare` (`L/adapter/prepare_node.py:457`, `:490`,
   `:528`), never cleared except knowledge tools (`:609-610`), copied into each block
   (`L/adapter/sandbox_node.py:172`). A per-conversation browser handle must be resolved per call
   from a trusted thread key, not bound there by name.
3. An approval resume re-enters through `prepare`, which on every entry resets `step_count`,
   `tool_calls_used_run` and both VERIFY counters (`L/adapter/prepare_node.py:855-890`) and lists
   tools again (`:180-238`); only the policy match is skipped (`:147`). Each approval gives the
   turn a fresh step and tool budget, and per-turn UI state must not be created in `prepare`.
4. Tool approval is a text scan of the block: a named tool matches as a substring anywhere
   (`policy/agent.py:1456-1458`), `"*"` matches any `name(` (`:1447-1451`), `required_apps` only
   `<app>_x(` (`:1461-1467`), and the context argument is unused (`:1357-1428`). One check covers
   one model turn (`N/cuga_agent_core/graph/shared_nodes.py:311-317`); a failing check pauses
   instead of running (`tool_approval_handler.py:158-186`). Approval cannot depend on an argument
   value, the page, or the step's place in the task.
5. Only `tool_approval` reaches the pause nodes, and the resume reads only `confirmed`
   (`src/cuga/sdk.py:2533-2563`). "Confirm before submitting this form" must be a tool approval.
6. No node can ask a free-text question mid-run and resume with the typed answer: no node reads
   `text_response` (`followup_model.py:224`; only `src/cuga/backend/server/agent_protocol/simple_runner.py:394`
   writes it). The model can only end the turn with a question (`L/prompts/mcp_prompt.jinja2:140`);
   the reply is a new turn through `prepare`. Asking the user for a one-time code ends the turn.
7. A paused `invoke` is not marked: `InvokeResult` has no pause field (`src/cuga/sdk.py:126-176`),
   the answer is the banner, and the "paused" text appears only when `final_answer` is empty
   (`:3415-3426`). Callers must check `graph.aget_state(...).next` themselves.
8. In function-calling mode every successful result is also kept as `tool_result_<id>`
   (`L/adapter/fc_actions.py:52`, `:136-150`, `:268-272`); only a `find_tools` listing is dropped
   (`:387-390`). Variables are stored whole (`agent_state.py:878-903`) while replies are trimmed
   (`fc_actions.py:111-129`). A page dump or encoded screenshot returned by a tool is written, in
   full, into every later checkpoint.
9. Replies are text only: a `ToolMessage` carries `_stringify(value)` (`L/adapter/fc_actions.py:102-108`,
   `:391`), CodeAct output is a text `HumanMessage` (`L/adapter/sandbox_node.py:471-504`), and the
   summariser converts non-string content with `str()` and cuts it at 100 000 chars
   (`context_summarizer.py:350-366`, `:380-399`). An image needs its own path into the model call.
10. Context summarisation is persisted: the summarised list becomes the stored history
    (`N/cuga_agent_core/graph/shared_nodes.py:127-137`, `:285`; `L/adapter/graph_adapter.py:628`,
    `:677`). Earlier observations are replaced for good.
11. The per-call timeout does not apply to in-process tools: only registry, combined, `call_api` and
    execd paths use it (section 3); `tools=` get only the 30 s block deadline
    (`L/executors/code_executor.py:296-303`). A sync tool runs in a thread pool
    (`N/cuga_agent_core/execution/code_extraction.py:149-151`) that the deadline does not stop, so a
    sync driver call can outlive its block.
12. `InjectedToolArg` is not honoured in general: `prepare` stores each tool's raw `coroutine`/`func`
    (`L/adapter/prepare_node.py:422-433`), so LangChain injection never runs. Only knowledge tools
    get `thread_id`, through a closure (`L/helpers/knowledge.py:85-133`, `L/adapter/prepare_node.py:628`);
    `InjectedToolCallId` and `InjectedState` are unused in `src/cuga`. `AGENTS.md:15-18` prescribes
    `InjectedToolArg`; a UI tool needs a closure or a context variable instead.
13. The supervisor and `spawn_agent` do not surface a child's pause: delegation returns
    `result.answer` as a string and leaves the child parked (`N/cuga_supervisor/delegation.py:154-190`);
    `spawn_agent` runs a fresh `CugaAgent` through `stream()` and returns its last `final_answer`
    (`src/cuga/backend/agent_spawn/runtime.py:213-252`). A computer-use child cannot get approval
    through its parent.
14. App, state and tool triggers never create a match in `match_policy`: candidates come only from
    keyword and natural-language triggers, plus `always` formatters when nothing else matched
    (`policy/agent.py:1039-1056`); other triggers are AND-ed (`:328-366`). Tool triggers read
    `state.tools`, which no state class has; app triggers read `apps_list` or `state.apps`, unset on
    the SDK path (`policy/configurable.py:414-419`). Tool guides use a separate all-triggers pass,
    so a state-only guide can match (`policy/agent.py:1302-1355`). Natural-language triggers are
    one model vote over all candidates; a model or parse error selects the first candidate
    (`policy/agent.py:539-698`, `:867-869`). No policy reacts to the page within a turn.
15. The tool guard's refusal is a returned dict (`L/providers/toolguard.py:283-291`), and only
    provider tools are guarded (`:108-121`). A CodeAct block that ignores the dict goes on to its
    next action.
16. `stream()` has no `user_context`, `track_tool_calls` or `variables` (`src/cuga/sdk.py:3527-3536`)
    and builds its input from the new messages only (`:3652-3659`), while `invoke()` merges the
    thread history (`:3268-3286`); `chat_messages` has no reducer (`agent_state.py:1025`). A
    streaming client does not get `invoke()` semantics (read, not run).
17. A new state class needs an entry in `CUGA_ALLOWED_MSGPACK_TYPES`
    (`src/cuga/backend/storage/checkpoint/serde.py:30-52`); an unlisted type reloads as a dict
    (`serde.py:3-9`). Tests run strict (`conftest.py:14`), and the reachability test lists its
    states by hand (`tests/unit/storage/test_checkpoint_serde.py:30-34`).
18. The thread lease is server-only and partial: web `/stream` (`src/cuga/backend/server/main.py:3538-3571`),
    conversation deletion (`main.py:4046-4048`) and the retention sweep (`src/cuga/backend/server/retention.py:61-67`)
    take it; preview chats (`main.py:3535-3536`), `/run`, A2A and the extension do not
    (`src/cuga/backend/server/thread_lease.py:12-15`). Writes are not fenced (`thread_lease.py:8-10`), the key is the
    conversation (`main.py:3541-3544`), `sdk.py` has none. Nothing stops two turns from driving one browser.
19. Each model call and each sandbox run is one step (`N/cuga_agent_core/graph/shared_nodes.py:286`,
    `L/adapter/sandbox_node.py:545`), so the default limit of 70 allows about 35 actions per turn;
    every tool call, observation tools included, is charged to the run and thread budgets
    (`L/executors/code_executor.py:155-172`). Long UI tasks need raised limits or several turns.
20. Function-calling blocks always run in the CUGA process (`L/adapter/sandbox_node.py:344`), so a
    tool may hold a live page object in a closure.
21. Above 35 tools, or with web search on, the model sees only `find_tools`
    (`L/adapter/prepare_node.py:240-278`, `src/cuga/settings.toml:26`). UI tools mixed into a large
    API catalogue sit behind a search step.

## 6. The existing browser path

| Aspect | Today | Where |
|---|---|---|
| Selected by | `advanced_features.mode` (default `api`): `web` sends every request to the browser; `hybrid` by phase; also `sub_task_type == "web"`, or `current_app` and `url` both set | `N/entry_router/entry_router.py:16-28`, `src/cuga/settings.toml:24` |
| Reachable from | server `CugaEntryGraph` only; the SDK graph has no browser node | `src/cuga/backend/cuga_graph/entry_graph.py:109-123`, `src/cuga/sdk.py:2594-2606` |
| Graph | `CugaBrowser → BrowserPlannerAgent → ActionAgent / QaAgent / MemorizeAgent (back to planner) / ConcludeTaskAgent → CugaBrowserCallback → FinalAnswerAgent`; compiled with `interrupt_after=[ActionAgent, InterruptToolNode]` | `N/cuga_browser/cuga_browser_node.py:19-34`, `N/browser/browser_planner.py:64-89`, `entry_graph.py:116-122`, `:327-339` |
| Where the loop closes | outside the graph, in the server stream loop: read the tool calls, run them, step the environment, re-observe, write the whole state back with `aupdate_state`, resume | `src/cuga/backend/server/main.py:2626-2668` |
| Model calls per action | planner: one structured `NextAgentPlan` call, retried up to 3 times on most providers; action agent: one call with tools bound; QA: one call per question | `N/browser/browser_planner_agent/browser_planner_agent.py:61`, `N/shared/base_agent.py:191-292`, `N/browser/action_agent/action_agent.py:21-23`, `N/browser/qa_agent/qa_agent.py:38-39` |
| Bound tools | `click`, `type`, `select_option`, `go_back`; defined, not bound: `open_app`, `memorize`, `human_in_the_loop`, `scroll` | `N/browser/action_agent/tools/tools.py:39-194` |
| Observation | accessibility tree as `[bid] role 'name'` text, visible elements only; URL; one viewport screenshot to the planner when `use_vision` (default true) and the model accepts images; page body as Markdown for QA; no size cap in the transform | `main.py:2651-2659`, `src/cuga/backend/browser_env/page_understanding/pu_transform.py:22-37`, `.../extractor_utils/extract_async.py:323`, `.../pu_extractor.py:63`, `browser_planner_agent.py:79-117` |
| Element ids | a script stamps a `bid` attribute on each marked element; Playwright resolves `get_by_test_id(bid)`, descending frames | `.../extractor_utils/javascript/frame_mark_elements.js:109-138`, `src/cuga/backend/browser_env/browser/gym_env_async.py:258`, `src/cuga/backend/browser_env/tools/playwright_commands.py:29-50` |
| Settling | 4 s sleep after each successful tool call; Playwright `slow_mo` 1000 ms, default timeout 5000 ms; each step waits 0.5 s, then `domcontentloaded` (15 s) on every page and frame; click 5 s, fill 1 s, select 0.5 s | `N/cuga_browser/action_agent_event_processor.py:210`, `.../browser/open_ended_async.py:28-30`, `gym_env_async.py:485-488`, `:552-565`, `playwright_commands.py:242`, `:266`, `:288` |
| Action result | appended to `state.feedback`; no prompt template reads `feedback` | `main.py:2648` |
| Past seen by the planner | earlier planner instructions as text lines, last thoughts, URL, current elements | `N/browser/browser_planner_agent/prompts/user.jinja2:8-33` |
| Step limit | none in the server loop; LangGraph `recursion_limit=135` per resume; the evaluation driver stops at 55 | `main.py:2426`, `src/cuga/backend/cuga_graph/utils/agent_loop.py:593`, `src/cuga/backend/cuga_graph/utils/controller.py:235`, `src/cuga/settings.toml:6` |
| Policies, special instructions | none in the browser nodes | no match for `policy` or `special_instructions` under `N/browser`, `N/cuga_browser` |
| Human in the loop | none; `human_in_the_loop` is not bound | `tools.py:136-158`, `:182-194` |
| Browser lifecycle | one environment per server process, created and reset at startup, never closed by the server; in `api` mode no browser starts | `main.py:1270-1299`, `gym_env_async.py:121-122`, `:201-216` |
| Sharing between conversations | the environment, its page, the Playwright instance and the activity tracker are process-wide; no per-conversation isolation or lock | `main.py:1281-1295`, `src/cuga/backend/browser_env/browser/utils_async.py:7-21` |
| Tests | routing and prompt rendering: `tests/unit/test_entry_router.py`, `test_cuga_browser_node.py`, `test_browser_planner_missing_img.py`, `test_browser_planner_task_analyzer.py`; none drives a browser | — |

Modules under `src/cuga/backend/browser_env/`. Anything that imports `cuga.backend.utils.consts`
also loads `cuga.config` settings at import (`src/cuga/backend/utils/consts.py:3`).

| Module | Does | Third-party imports | Stand-alone |
|---|---|---|---|
| `page_understanding/extractor_utils/extract_async.py` + `javascript/*.js` | stamp ids, DOM and accessibility snapshot, focused id, viewport screenshot | playwright, numpy, PIL, loguru; `consts` | yes, given a Playwright page |
| `page_understanding/pu_extractor.py` | one call → tree, DOM, screenshot, page Markdown | playwright, markdownify, pydantic, yaml (optional analyser) | yes |
| `page_understanding/tranformer_utils/transform_utils.py` | tree → indented `[bid]` text, visibility filter | stdlib | yes, pure |
| `page_understanding/pu_transform.py`, `pu_processor.py` | transform; the processor loads the transformer named in settings | pydantic; the processor needs `cuga.config` | transform yes |
| `tools/providers.py` | tool-implementation protocol, Playwright and extension providers | none (lazy) | yes |
| `tools/playwright_commands.py` | click, type, select, open app, go back by id; draws overlays on the page | playwright, langchain_core; the browser node's `Alert` model | mostly; `go_back` broken (section 9) |
| `browser/gym_env_async.py` | persistent-context launch, step, observation | playwright, browsergym-core, gymnasium, numpy | no |
| `browser/utils_async.py`, `browser/open_ended_async.py` | process-wide Playwright; task base (viewport 1280x720) | playwright, numpy | yes, small |
| `browser/gym_obs/http_stream_comm.py` | extension command channel | stdlib | yes |

## 7. Packaging, platforms and images

- Package `cuga` 0.4.5, Python `>=3.11.5, <3.15` (`pyproject.toml:3`, `:8`).
- Hard dependencies that matter: `playwright>=1.59.0`, `browsergym-core==0.13.0` (`pyproject.toml:41-42`);
  the document and deep-learning stack `langchain-docling`, `easyocr`, `torch>=2.13.0`,
  `torchvision` (`:86-97`); embeddings `fastembed>=0.6.0`, `sqlite-vec`, `pgvector` (`:70-73`);
  `langgraph` with both durable savers (`:26`, `:32-33`); `langchain[mcp]>=1.4.6,<1.5` (`:14`).
  There is no "core only" install.
- Extras: `acp`, `evaluation`, `e2b`, `knowledge` (empty), `health`, `opensandbox`, `evolve`, `wxo`,
  `observability` (`openlit`), `profiling` (`pyproject.toml:125-138`).
- In `uv.lock`, `playwright`, `onnxruntime`, `sqlite-vec` and `torchvision` publish Linux wheels
  for only some architectures and no source distribution.
- Shipped non-Python files: `configurations/**/*.toml`, `configurations/**/*.md`, `settings.toml`,
  `backend/**/*.jinja2`, `backend/cuga_graph/nodes/cuga_lite/prompts/*.json`, `backend/**/*.js`,
  `backend/server/demo_setup_utils/*.json`, `backend/observability/assets/*.json`,
  `frontend/dist/**`, `demo_tools/**` (`pyproject.toml:279-291`). Any other data file under
  `backend/` (`.json`, `.yaml`, `.txt`, `.md`) is not in the wheel.
- `Dockerfile`: `python:3.12-slim-trixie`, `uv sync`, `cuga start demo_crm`, no browser (`Dockerfile:1`, `:27`, `:48`).
- `Dockerfile.ubi`: multi-stage, Python 3.12 minimal base, `--extra observability --extra evolve
  --group evolve-image`, headless-shell Chromium, user 1001, port 7860 (`Dockerfile.ubi:2`, `:29`,
  `:46`, `:131`, `:133`).
- `Dockerfile.ubi.slim`: removes the document and deep-learning stack and the Evolve memory
  subsystem with a `--no-install-package` list; keeps the observability extra, fastembed/ONNX
  embeddings and headless-shell Chromium (`Dockerfile.ubi.slim:1-21`, `:43-82`, `:88`).
- The server launches Chromium headed (`src/cuga/backend/server/main.py:1281-1295`); the images
  install only the headless shell (section 10). Helm: `replicas: {{ .Values.replicaCount }}`,
  default 1 (`deployment/helm/cuga/templates/deployment.yaml:8`, `deployment/helm/cuga/values.yaml:1`).

## 8. Tests and CI

- Markers `e2e`, `slow`, `unit`, `pgvector`, `load`, `stability`, `windows_smoke`, `manual`;
  `--strict-markers`, default `-m "not manual and not pgvector"`, `asyncio_mode = "auto"`
  (`pyproject.toml:374-386`). `testpaths`: `tests`, `src/cuga/backend`, `src/cuga/sdk_core`,
  `src/system_tests` (`:366-371`). CI installs `uv sync --all-extras --dev --frozen` on Python
  3.12 (`.github/actions/setup-cuga/action.yml:7`, `:17`).
- `tests.yml`: `lint` (`:36-50`), `unit-a` (`:52-72`), `unit-b` = `tests/unit tests/integration`
  minus `manual`, `pgvector`, `load`, `e2e`, `stability` (`:74-87`), `events` (`:89-104`),
  `policy-a` = `policy/tests/test_e2e_*.py` (`:108-119`), `policy-b` = the rest (`:121-134`),
  `sdk` (`:136-149`), `extras` = `tests/system src/system_tests/load/tests/` (`:151-163`), `load`
  (`:165-175`); the `unit-tests` aggregator needs all of these except `events` (`:177-182`);
  `pgvector-integration` sits outside it (`:203-238`).
- `unit-a`, one pytest process per directory (`tests.yml:66-72`), all under `src/cuga/backend/`:
  `tools_env/registry/tests/`, `tools_env/registry/mcp_manager/tests/`,
  `cuga_graph/nodes/cuga_lite/executors/tests/`, `tools_env/code_sandbox/tests/`,
  `cuga_graph/nodes/cuga_agent_core/tests/`, `cuga_graph/nodes/cuga_lite/tests/`,
  `cuga_graph/nodes/cuga_supervisor/tests/`.
- `external-fork-tests.yml`: one 35-minute job behind the `external-testing` environment, Python
  3.12 (`:37-53`); omits `tools_env/code_sandbox/tests` (`:63-68`); all policy tests in one run
  (`:71`); no `events` or `pgvector` job.
- Lint job: `ruff check`, `ruff format --check`, `scripts/checks/no_exc_in_responses.py`,
  `scripts/checks/no_sync_graph_state.py` (`tests.yml:46-50`). Every test runs with
  `LANGGRAPH_STRICT_MSGPACK=true`, set before LangGraph is imported (`conftest.py:9-14`).
- Feature-off snapshot: `src/cuga/backend/cuga_graph/nodes/cuga_lite/tests/test_feature_off_snapshot.py`
  compares a scripted CodeAct run (tool calls, final state, outbound turns) with
  `src/cuga/backend/cuga_graph/nodes/cuga_lite/tests/snapshots/codeact_feature_off.json`
  (`:1-11`, `:32`). `prepared_prompt` is excluded and system turns are replaced by a marker
  (`:113`, `:138`), so the prompt text is not pinned. Re-record with `CUGA_SNAPSHOT_WRITE=1`
  (`:145`). Any new key on `CugaLiteState` changes it.
- Fake-model patterns (no shared fixture):

| File | Fake | Drives |
|---|---|---|
| `src/cuga/backend/cuga_graph/nodes/cuga_lite/tests/test_tool_call_budget_e2e.py` | `_ScriptedModel` (`:37-58`) | `create_cuga_lite_graph(...).compile(MemorySaver())` (`:119-121`) |
| `tests/unit/test_fc_sdk_two_turn.py` | `_ScriptedModel` + `_Bound` returning `tool_calls` (`:26-48`) | `CugaAgent(..., execution_mode="function_calling")` (`:97`) |
| `tests/unit/hooks/test_agent_loop.py` | `ScriptedModel(BaseChatModel)`, `RecordingHooks` (`:36-100`) | `CugaAgent(hooks=[...])`, asserts `hook_events` (`:108`) |
| `src/cuga/backend/cuga_graph/nodes/cuga_lite/tests/test_run_receipt_integration.py` | `_UsageChatModel(BaseChatModel)` (`:19`) | `CugaAgent`, asserts `receipt` (unmarked) |
| `src/cuga/backend/cuga_graph/nodes/cuga_agent_core/tests/graph/test_shared_call_model.py` | `_TestAdapter(CoreGraphAdapter)` (`:35`) | `create_call_model_node` directly (unmarked) |
| `src/cuga/backend/cuga_graph/nodes/cuga_agent_core/tests/policy/test_tool_approval_adapter.py` | `LiteLikeAdapter`, `SupLikeAdapter` (`:24-50`) | `ToolApprovalHandler` per adapter |
| `src/cuga/backend/cuga_graph/policy/tests/test_policy_observability.py` | stub policy agent + fake model | `CugaAgent(policy_system=...)` (`:388`, `:454`) |
| `src/cuga/backend/llm/load_test_mock.py` | `LoadTestMockChatModel` when `CUGA_MOCK_LLM` is set (`:18-19`, `:139`) | a started server stack, `-m load` |

- Nothing in CI drives a browser: no workflow runs `playwright install`, and no test imports
  `browser_env`, `playwright` or `browsergym` (`tests/unit/test_preload_models.py` only reads the
  Dockerfiles as text). The Python packages are installed as hard dependencies.

## 9. Defects found while reading, not fixed here

1. `src/cuga/backend/browser_env/tools/playwright_commands.py:323-334`: `go_back_impl` is sync,
   reads `page` from the top of the config and does not await `page.go_back()`, while the bound
   tool awaits it (`N/browser/action_agent/tools/tools.py:39-47`). Back navigation cannot work on
   the Playwright backend.
2. `src/cuga/backend/server/mcp_servers/cuga.py:14-21`: every call after the first closes the
   environment and runs the task on it without a reset, and ignores `start_url`. Later tasks fail
   (read, not run).
3. `src/cuga/sdk.py:3279-3286` with `:2563`: a new message on a paused thread keeps the old
   `hitl_action`, so the turn ends paused on the stale approval; the server clears it
   (`src/cuga/backend/server/main.py:1959-1977`), the SDK does not (read, not run).
4. `src/cuga/sdk.py:52-53`: the module example tests `"Execution paused for approval" in result`;
   a real pause returns the banner (section 5, item 7), so the example never resumes.
5. `docs/design/fc-through-sandbox.md:35` names `tests/snapshots/codeact_feature_off.json` (real
   path in section 8), and `:42-43` says approval fails open; it fails closed
   (`tool_approval_handler.py:158-186`).
6. `AGENTS.md:50` lists `tools_env/code_sandbox/tests` as running in no job; `tests.yml:69` runs
   it, the fork workflow does not.
7. `N/cuga_agent_core/graph/graph_nodes.py:106-109`: `get_invoke_config` is never called; the
   shared loop passes the node config (`shared_nodes.py:245`). Overriding it has no effect.
8. `src/cuga/backend/cuga_graph/policy/models.py:300-302`: `ToolApproval.auto_approve_after`, also
   accepted by `agent.policies.add_tool_approval` (`src/cuga/sdk.py:886-941`), is stored and never
   enforced; so is `FollowUpAction.timeout_seconds` (`followup_model.py:54`).
9. `tool_approval_handler.py:267`, `:275-282`, `:333-339`: `show_code_preview=False` blanks only
   `full_code` in metadata; the banner and the action still carry the whole block.
10. `src/cuga/backend/server/thread_lease.py:12-15`: the header omits the retention sweep, which
    also takes the lease (`retention.py:61-67`).
11. `src/cuga/backend/browser_env/tools/extension_commands.py:44`: the fallback imports
    `server.main`, absent from the installed package; it fails silently.
12. Two fake-model test files in section 8 carry no type marker, against `AGENTS.md:20-33`.
13. `deployment/helm/cuga/Chart.yaml:6`: `appVersion "0.2.9"` while the package is 0.4.5.

## 10. Not verified

- Whether the images' headless-shell Chromium can run the server's headed launch.
- LangGraph behaviour relied on (resume of a static `interrupt_before`, new input on a thread with
  a pending interrupt, last-value channels): from repository code and comments only.
- The banner-as-answer outcome of a real pause through `CugaAgent.invoke`: the unit test covers
  only the subgraph update (`tests/unit/test_tool_approval_fail_closed.py:750`).
- Remote Python backends (e2b, execd), reflection, `find_tools`, the shortlister, knowledge
  awareness and the ToolGuard runtime beyond the lines cited.
- Concurrency claims (thread-pool calls outliving the deadline, two turns on one browser).
