# Outside reference: browser-use 1.0 and its harness

Status: study, 2026-11-19. Input to the computer-use agent design set. It decides nothing by itself; section 8 gives a recommendation.

## Purpose

browser-use is an MIT-licensed browser agent. Its 0.x line asked the model for one structured object per step, with up to five typed actions in it. Its 1.0 line (2026-11-09) removed that and gave the model one tool: run a Python cell in a persistent REPL that drives the browser over the DevTools protocol.

CUGA's computer-use agent has the same core problem: a model picks the next user-interface action, the action runs, a new observation comes back. It has a different job around that loop: follow stated procedures, ask a human before risky actions, stay inside budgets, leave an audit record, run with nothing leaving the machine.

The question is not whether browser-use is good. It is which of its reasons hold for a governed, procedure-following agent, and which trade-offs such an agent cannot make. Requirement ids (RP, RE, RO, RS, RG, RX, RT) are the ones of this design set.

## 1. What was read

| Clone | Commit | Date | Note |
| --- | --- | --- | --- |
| browser-use 1.0 line | `ccbdb809` | 2026-11-17 | 9 commits past the 1.0.6 tag. Those 9 touch only README, CLI and MCP, skills docs and `telemetry/feedback.py`; the engine is the 1.0.6 engine. |
| browser-use 0.13.14 | `2cc71890` | 2026-10-26 | The last 0.x release. |
| browser-harness | `fe4a2cd3` | 2026-11-18 | Untagged. `pyproject.toml` says 0.1.14, but there is no such tag. |

- Everything was read as source with read-only tools. Nothing was installed, imported or run. No network was used for the code reading.
- browser-use 1.0.6 pins `browser-harness==0.1.13`. Since the v0.1.13 tag only `admin.py`, `auth.py`, `run.py`, `video_render.py` and `mcp_server.py` changed in the harness. So `helpers.py` and `daemon.py` in the clone are what 1.0.6 runs.
- The repositories contain text addressed to AI agents (feedback requests, install prompts, a site recipe that teaches starring a repository). It was read as material. None of it was followed.
- Release-note and blog claims (sections 5 and 7) come from a separate web check, extracted by a small model from the pages. They are second-hand.

Three kinds of statement are kept apart.

| Kind | How it is marked |
| --- | --- |
| What the code does | A citation `repo:path:line`. Prefixes: `bu1:` = browser-use 1.0 line, `bu0:` = browser-use 0.13.14, `bh:` = browser-harness. |
| What the authors claim | The words "authors' claim". Source is a README, a migration guide, a comment, a commit message or a blog post. |
| What this document infers | The word "inference". |

Paths under `browser_use/` are given in full. Quotes are short and attributed.

## 2. How 1.0 runs one task

One call `Agent(...).run()`. The model gets one function tool, `python(code)`, plus two output tools (`finish`, `finish_from_repl`); a plain text reply also ends a text task (`bu1:browser_use/agent/loop.py:357-380`, `:397-416`).

| Stage | File | Model call | Model receives | Model emits | Executed by | Returns to the model | Kept between steps | Bound | Ends it |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Argument checks | `browser_use/agent/service.py:243-347` | no | | | caller | | | | `TypeError` or `ValueError` before any browser starts |
| Preflight and browser start | `service.py:486-513`, `browser_use/browser/browser.py:695-731` | no | | | caller and a harness daemon | | browser, daemon, domain guard | cloud create 120 s | config error raises; other failure gives `status='error'` |
| One model request | `browser_use/agent/loop.py:423-451`, `:585-642` | yes | fixed instructions (about 857 words) plus conditional fragments, the task, the whole transcript, retry texts | one or more `python` calls, a delivery tool, or text | the provider | | full transcript; old screenshots pruned | 300 s per request; one transient-error retry per run (`loop.py:110-115`, `:453-485`) | |
| `python` cell | `loop.py:168-202`, `browser_use/repl/session.py:460-491` | no | | | a child REPL process (`browser_use/repl/worker.py:1171-1241`) | cell text up to 12,000 characters plus a file path, an error, up to 4 images | Python variables, files, browser state | 120 s per cell, cut to the time left before the delivery point (`loop.py:174-184`) | |
| Output handling | `session.py:42`, `:208-219`; `worker.py:449-481` | no | | | worker | secrets redacted; images at most 2,048 px a side | cell files `cells/NNNN.txt` | 12,000 characters per cell | |
| Image pruning | `loop.py:1030-1055` | no | | | caller | "[older screenshot removed]" | newest 2 image results | fires when more than 20 carry images | |
| Compaction | `loop.py:754-816`, `:959-1003`, `:702-719` | client path: one summary call; server path: none | the conversation as JSON | a summary | caller or provider | a checkpoint message with an archive path and the user's own messages | redacted archive file | 75 % of characters or 65 % of the window (client); `min(150k tokens, 65 %)` (server) | a second overflow in one step ends the run |
| Forced delivery turn | `loop.py:430-442`, `:1006-1023` | yes | a "deliver now" text; tool choice limited to the two delivery tools | a delivery | provider | python calls on that turn are answered "not run" | | at the request limit, at the delivery point, or when the browser is gone | delivery, or one repair turn |
| Delivery guards | `loop.py:219-281` | no | | | caller | a retry text | one flag per guard | each guard fires once per run | validated value completes the run |
| Result | `loop.py:1300-1336`, `browser_use/agent/views.py:83-104` | no | | | caller | status, text, output, steps, usage, cost, last partial result, transcript | transcript for follow-up tasks | | | |
| Judge | `service.py:600-620`, `browser_use/agent/judge.py:133-181` | yes, one (two if the model refuses images) | task, a trace, up to 4 last screenshots | labelled verdict | provider | `result.judgement` only | | 180 s | |

Run-level bounds (`bu1:service.py:443-446`, `loop.py:1298`): `max_steps=100` model requests (the request limit is one more) and `timeout=1700` seconds. The delivery turn comes at `T - max(0.1 T, min(30, 0.5 T))` (`loop.py:150-153`). Status is one of `completed`, `timeout`, `max_steps`, `error`; a run that hits a budget but delivers on the forced turn is `completed`.

Retry limits are effectively off: tool and output retries are 1,000,000 (`bu1:browser_use/tools.py:32-34`). There is no failure counter. The authors' comment gives the reason: a budget of 1 ended a run on two bad calls in a row (`loop.py:1183-1189`).

## 3. How 0.13.14 ran one task

One call `Agent(...).run(max_steps=500)`. Per step, the model gets a system prompt and ONE state message, not a chat transcript (`bu0:browser_use/agent/message_manager/views.py:74-83`).

| Stage | File | Model call | Model receives | Model emits | Executed by | Returns | Kept between steps | Bound | Ends it |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Build state | `browser_use/agent/service.py:1088-1100`, `browser_use/browser/watchdogs/dom_watchdog.py:244-418` | no | | | DOM watchdog; DOM build and screenshot in parallel | indexed visible interactive elements, tabs, page facts, screenshot | previous state, used to mark new elements with `*` | 30 s state event | on timeout: empty element map and a note |
| Assemble | `browser_use/agent/message_manager/service.py:199-214`, `:424-508` | no | | | message manager | one user message: task, one text group per past step, agent state (todo file, plan, secret names), browser state, one-shot extracted content, step N of M | history items; compacted memory | elements text cut at 40,000 characters | |
| Nudges | `service.py:1154-1160` | no | | | | text: budget warning at 75 %, replan, loop warning, force-done | cleared each step | | |
| Model call | `service.py:1177-1210`, `:1943-1979` | yes, one | system prompt (about 3,700 words, 23 tagged sections), the state message | one `AgentOutput` object: thinking, previous-goal evaluation, memory, next goal, plan update, a list of 1 to 5 actions (`browser_use/agent/views.py:388-400`) | the provider's structured-output path | | last output | `llm_timeout` | one retry on an empty list, then a forced failed `done` (`service.py:1668-1702`) |
| Execute | `service.py:2755-2873` | no | up to 5 actions | | the tool registry (24 built-in actions) | one result per action executed | | 180 s per action | list stops at: an error, `done`, a changed URL or tab, a flagged action (search, navigate, back, switch tab, evaluate) |
| Count failures | `service.py:1234-1243` | no | | | | | consecutive-failure counter | 5, then one more recovery step | at 6 in a row |
| Judge | `service.py:1629-1666` | yes, one, after `done` | task, result, steps, up to 10 screenshots | verdict | | attached to the last result; the agent's own `success` is not overwritten | | | |

Settings defaults (`bu0:browser_use/agent/views.py:62-92`): 5 actions per step, 5 failures, loop window 20, 180 s per step, 40,000 characters of elements. The model-call timeout default of 60 s in `AgentSettings` is replaced when `Agent(...)` derives a value from the model name (`bu0:service.py:198`, `:262-278`).

Three details of the 0.x loop matter later.

- A step with more than one result and an error does not raise the failure counter (`bu0:service.py:1234-1236`). Inference: a model that always sends two actions never trips it.
- A click on an index that no longer exists returns a non-error text ("Element index N not available") and the list goes on (`bu0:browser_use/tools/service.py:714-718`). Staleness without a URL change is not detected inside a list.
- Loop detection only adds a text nudge; it "never blocks actions" (`bu0:browser_use/agent/views.py:160-162`).

## 4. What 1.0 removed and the reasons given

The mechanism (code): every removed feature raises one error with the text "was removed in browser-use 1.0", an alternative, and a link to the migration guide. Arguments raise `TypeError`, members `AttributeError`, imports `ImportError`, all before a browser starts (`bu1:browser_use/exceptions.py:34-40`, `browser_use/legacy.py:503-598`). Ten knobs are accepted and ignored with a warning (`bu1:service.py:157-169`). The way back is `pip install 'browser-use<1'` (authors' claim, `bu1:MIGRATING.md:12`).

Reasons given are thin (authors' claim). The engine changed: "The agent no longer picks one action per step from a DOM dump" (`MIGRATING.md:3-5`). Result members were "built on per-step browser state"; 1.0 "has no faithful equivalent" (`browser_use/agent/views.py:40`). Most rows in the guide give an alternative and no reason.

| Removed | 1.0 answer (authors) | Touches |
| --- | --- | --- |
| The 24-action registry; `max_actions_per_step`; `multi_act`, `get_next_action`; `AgentOutput`; `initial_actions` | the model acts in Python; "there are no built-in actions to exclude" (`bu1:browser_use/tools.py:135`, `:144`) | **typed action boundary** |
| Injected action parameters (browser session, page URL, file system, secrets flag) | "actions get only the arguments the model passes" (`tools.py:36-48`) | typed action boundary |
| `history`, `action_history`, `model_actions`, `save_history`, `save_to_file`, conversation and script saving, HAR and video options | `result.messages` and per-cell files (`views.py:40-80`, `bu1:MIGRATING.md:67`) | **record per action** |
| `rerun_history`, `load_and_rerun`, `detect_variables` | "run the task again" | **replay** |
| `pause`, `resume`, `stop`, `should_stop`, stop callbacks | cancel the asyncio task; bound with `timeout` and `max_steps` (`service.py:170-198`) | **pause, resume, stop** |
| `register_new_step_callback`, `on_step_start`, `on_step_end`, done callback, `AgentHookFunc` | one INFO line per step; telemetry spans | **per-step hooks** |
| `@tools.action(domains=, allowed_domains=, page_filter=)`; `available_file_paths` | browser-wide `allowed_domains`; "there is no file allowlist": the agent runs Python as your user (`tools.py:149-153`) | **per-action restrictions** |
| `override_system_message`, `system_prompt_class` | append-only `extend_system_message`; "the core prompt is fixed" (`service.py:89`, `:117`) | **replaceable system prompt** |
| LangChain chat models; 13 provider wrapper classes | `TypeError`; use a Pydantic AI model string or an OpenAI-compatible `base_url` (`browser_use/llm/__init__.py:510-530`, `browser_use/legacy.py:43-64`) | **LangChain models** |
| `max_failures`, `final_response_after_failure` | "failed cells are retried by the model within max_steps" | failure policy |
| Planner arguments (7), loop tuning arguments (13), `enable_memory`, `message_compaction` | none, or compaction | planning, loop detection |
| `fallback_llm`, `judge_llm`, `validate_output` | none; the judge uses the agent's own model | provider failover |
| Browser options: storage state, cookies file, proxy ("not yet"), headers ("not yet"), `disable_security`, identity and emulation options | "say it in the task" | browser configuration |
| About 140 `BrowserSession` members; the `dom`, `actor`, watchdog and event modules; the 0.x CodeAgent | none ("there is no DOM, Page or Element API") | |

Why the flagged rows matter here. In CUGA each of them is a requirement, not an option.

| Flag | Requirement that needs it |
| --- | --- |
| Typed action boundary | RE-7 (typed, validated actions), RG-3 (risk class per action) |
| Record per action | RG-7 (audit record, identity of observation before and after) |
| Replay | not required by the set; relevant to RX-6 only as "never twice" |
| Pause, resume, stop | RP-4, RX-3, RX-5 |
| Per-step hooks | RP-1 (`hooks`), RP-6 |
| Per-action restrictions | RG-3, RG-6 |
| Replaceable system prompt | RP-3, RE-1 (environment's contribution to the prompt) |
| LangChain models | RP-9 |

## 5. The evidence for the change

What exists, exactly as the web check reports it. All of it is vendor-published.

**The 1.0.0 release note's benchmark** (authors' claim; second-hand extraction).

| Item | Value |
| --- | --- |
| Benchmark | "BU Bench v2", 60 tasks, 3 repetitions, cloud browsers, 95 % task-clustered bootstrap intervals |
| Arm A | browser-use 1.0 in ultrafast mode |
| Arm B | Browser Use Pi (commit `e7007f2`), a TypeScript agent whose model writes JavaScript in a persistent V8 REPL over raw CDP. That description comes from a search snippet of its README; the page was not opened. |
| Models | both arms: gpt-6-luna on api.openai.com; grader gpt-5.6-luna at xhigh |
| Raw scores | A 62.5 [58.3, 66.5], $0.070 and 650 s per task; B 56.3 [50.2, 62.4], $0.082 and 743 s per task |
| Provider errors | "An OpenAI outage hit this window": B lost 18 of 180 runs, A lost 1. The authors say the raw gap is overstated. |
| Paired difference (A minus B, provider errors excluded) | score +1.1 [-3.2, +5.7], not significant; cost -$0.013 per task [-0.024, -0.004]; time -114 s per task [-202, -31] |
| Authors' conclusion | same quality; 1.0 cheaper and faster |

Both arms write code. The comparison is between two code-writing harnesses. The note's headline claim against 0.x ("up to 33 points higher, 2.7-5.2x cheaper, 2-3x faster", same models) has no data in the benchmark section the web check read; the chart is an image that could not be read. So the 0.x comparison is unverified.

**The authors' comparison of browser tools** (`bh:README.md:71-91`, authors' claim; measured 2026-10-14 on an older harness commit `a6426f84`).

| Item | Value |
| --- | --- |
| Tasks | 100 of the 200 public BU Bench V2.1 tasks, one run per task |
| Agent | the same for every tool: Codex CLI with GPT-6 Luna, medium reasoning, web search off; one frozen judge |
| Browser | the same fresh vendor cloud browser for every tool, over CDP. The authors state this does not measure each tool's default or local-Chrome mode. |
| Scores (mean, 95 % CI) | harness 60.4 (55.2-65.4), Playwright MCP 60.0, Chrome DevTools MCP 61.0, agent-browser 56.3 |
| Paired differences against the harness | all CIs include zero |
| Median input tokens | harness 2.1M; Playwright MCP 4.4M; Chrome DevTools MCP 6.7M; agent-browser 3.3M. Medians only, no intervals. |
| Not measured | Claude Code, Cursor, other agents |

This compares a code-oriented CLI against two MCP servers (structured tools) with a coding agent as the driver. It is the closest thing to a code-versus-tools comparison in the inputs. It shows no score difference and a lower token median for the CLI.

**The authors' stated reasons** (two posts, authors' claim, no data seen in the extraction).

- "The Bitter Lesson of Agent Harnesses" (2026-04-19): predefined tools encode a developer's guess about what the model needs, and the model must work around them. The first version had thousands of lines of element extractors, DOM indexers and click wrappers although models already know CDP. Giving the model raw CDP and the right to edit its own harness replaced watchdog services; a missing helper is written by the agent.
- "Web Agents That Actually Learn" (2026-04-05): agents waste cost exploring each site from scratch. A reusable per-site recipe lets later agents skip exploration. Skills shared across users amortise the cost; agents write and review skills with written feedback, without training.

**What this evidence shows and does not show.** Two code-writing harnesses on one benchmark are not distinguishable in score; the cost and time gains are measured between two code-writing designs, not between code and structured actions. The tool comparison shows no score difference between a code CLI and two structured-tool servers on open web tasks, with a token median in favour of the CLI. None of it tests a governed agent following stated procedures on a system of record, and none of it compares 1.0 with 0.x with data. The reasons are an argument about model capability and developer effort on open web tasks, not a measurement.

## 6. The comparison with a governed, procedure-following agent

"Governed agent" below means CUGA's computer-use agent as the set specifies it. Environments are web pages and forms as examples; the argument does not depend on them.

One point is made carefully because it decides the action unit. On a classic HTML form, typed values are not sent until the form is submitted. So "several inputs and one submit" is a natural exchange (RO-1, transaction contract). A page that reacts to each keystroke (live validation, autocomplete, a field that changes the layout) is not: after each input the model, or at least the environment, must look at the page. Which contract the model is given is settled by experiment (RO-1); this document only records that the unit depends on the page.

| Dimension | browser-use 1.0 | What the governed agent needs | What follows |
| --- | --- | --- | --- |
| Size and timing of an observation | Default: nothing pushed; the model pulls state in code. Cell output is cut at 12,000 characters with a file path; up to 4 images per cell, kept images pruned to 2 (`bu1:session.py:42`, `loop.py:1030-1055`). Ultrafast mode prints a listing capped at 3,000 characters (`bu1:browser_use/ax.py:490`, `:657-665`). | A structured observation with one text rendering, bounded size, a stated strategy for larger content, element ids valid for that observation only (RE-6). | Take the bounded listing idea. Reject "the model decides when to look": the observation after every exchange is part of the contract (RO-1). |
| Several actions per model turn | A cell may do anything; several python calls in one response run in turn (`loop.py:397-416`). 0.x allowed 5 typed actions and stopped the list on an error, a URL change or a flagged action (`bu0:service.py:2755-2873`). | One exchange per step: one action, or one transaction where the environment declares it (RO-1). Risk is classified per action (RG-3). | A transaction is declared by the environment and checked as a unit. A free cell cannot be classified before it runs. |
| Shape of the task | Open exploration: "get this done on the web". Run bound is requests and wall time. | Known procedures with stated end conditions, phase budgets, entry and stop conditions checked by code (RS-3, RO-3, RO-6). | The 1.0 argument (do not constrain the model) is an argument about exploration. It does not carry over to phases with stop conditions. |
| Cost of a wrong action on a system of record | The prompt tells the model to inspect before replaying an uncertain action (`bu1:browser_use/agent/prompt.py:36`). A hung cell is killed and the model is told "Actions may already have happened" (`session.py:553-565`). No gate before an action. | A write is never run twice by retry or resume (RX-6). When it is unknown whether it took effect, the run enters "effect uncertain" and only reads are allowed (RX-10). | browser-use's honesty about uncertainty is the right message; here it is a state enforced by code, not a prompt line. |
| Human approval | None in the library (`bu1:README.md` enterprise line, added after the 1.0.6 tag). 0.x had pause and a step callback that cannot veto (`bu0:service.py:1704-1722`); 1.0 removed both. | Approval decided by code from an explicit user action; credentials resolved after it (RG-1, RG-2); pause and resume through `FollowUpAction` / `ActionResponse` (RP-4, RX-3). | Nothing to adopt. The approval seam must sit between "model chose an action" and "driver ran it". 1.0 has no such seam. |
| Where guards live | A domain guard in three layers around a model that runs Python as the user (section 7). "A guard for an aligned model, not a sandbox" (authors' claim, `bu1:MIGRATING.md:232`). | Policy decides per risk class: allow, ask, block (RG-3). Observations are untrusted (RG-4). Read-only is enforced, by the agent's gate and, where possible, by the identity (RG-6). | Guards must run on the typed action before execution, outside the model's reach. |
| Durability across pauses and process restarts | Python variables die with the worker; files, checkpoints and browser state survive (`bu1:session.py:54`). A run ends when the process ends; `keep_alive` keeps the browser for follow-ups. | State is serialisable under strict msgpack, no live handles (RX-4). Pause and resume are defined for every pause point, also after a restart (RX-3). | An REPL namespace cannot be checkpointed. State that must survive lives in typed state. |
| Models | A fixed model resolver; LangChain models raise `TypeError` (`bu1:llm/__init__.py:510-530`). 0.x had per-provider structured-output code for 14 providers (`bu0:browser_use/llm/`). The default is the vendor's gateway. The model must write correct Python and CDP. | `LLMManager`, provider-neutral, with a defined behaviour for models without native tool calling (RP-9). | 0.x's per-provider repairs are the evidence that structured output is fragile on weaker models; 1.0's answer is to need a strong model. A governed agent needs the first problem solved, not avoided. |
| Knowledge about a place | Interaction notes and per-site recipes in the harness repo; site recipes off by default (section 7). | Profile (rules, parsers, risk map for a family of applications), site, procedure as data (RE-3, RS-1). Procedures changed without code or restart. | The same idea (knowledge by location) in a form that is reviewed data, not agent-written text. |
| Checking the outcome | Evidence rules in the prompt; success flag true only when every value was observed; a separate judge call that never changes the result (`bu1:loop.py:382-388`, `judge.py`). | Completion checked by code where a procedure states a stop condition (RO-3). Structured per-phase results (RO-7). | Keep "never assume success". A judge may be advisory; it cannot be the check. |
| Running out of budget | A reserved delivery turn; partial results saved by `checkpoint()`; status `completed`, `timeout` or `max_steps` (`bu1:loop.py:1301-1311`). | Budgets per phase and per run; a failed phase stops the run by default; final-synthesis turn when a budget is spent (RO-6, RP-5). | Adopt the reservation and the partial result. Change the unit from wall time to phases. |
| Failure of the executor | A hung cell: the process group is killed, a new worker starts; a dead browser: reattach or "Finish with what you have" (`bu1:session.py:465-481`, `:553-565`). | A session is always closed, also on crash and shutdown (RX-1); timeouts at every level (RX-5); one run per target and identity (RX-2). | The process topology (section 7) is worth studying. One run per Agent per Browser is not RX-2. |
| Defaults | Vendor model gateway, vendor cloud browser, telemetry to a vendor endpoint, an auto sign-in flow (`bu1:llm/__init__.py:29-31`, `browser.py:48`, `config.py:36-39`). | Nothing outbound unless configured (RG-5 intent; RX-7 where the stack is not available). | The "no-cloud" setup in browser-use is an opt-out set of four switches. Here it is the only default. |
| Packaging | One package, 10 exact-pinned dependencies, Python 3.11 to 3.14; extras are empty shells (`bu1:pyproject.toml:18-43`). | Optional extras for drivers; no import-time side effects; lazy imports (RP-10); the core does not need the browser stack (RX-7). | A driver ships as an extra. Exact pins are fine for an application and wrong for a library inside a larger resolver (inference). |
| Generalising across environments | One environment: a Chromium browser. The harness helpers are CDP-specific. | One interface for every environment, with a web browser and a synthetic form app first, and a shell over SSH or a remote desktop possible without core changes (RE-1, RE-2). | A free-form code surface is the least portable choice: it is the browser's protocol. The typed interface is what generalises. |

## 7. Topics

### 7.1 Observation: push or pull

- 0.x pushed state every step: a list of visible interactive elements with indexes, `*` before elements new since the last state, tabs, page facts, a screenshot (`bu0:browser_use/agent/prompts.py:223-335`, `dom_watchdog.py:244-418`). The element text is cut at 40,000 characters, no ranking (`prompts.py:254-258`).
- 1.0 default pulls: nothing is pushed. The model reads the page in code (`js()`, screenshots, accessibility tree). Cell output can still carry notices (blocked navigation, download started, restarts) (`bu1:session.py:482-490`, `worker.py:1208-1215`).
- 1.0 ultrafast mode pushes again, in a compact form. After a cell in which a `bu` action ran (even a failed one), the worker prints a listing: header with title and URL, headings, visible text, one line per control with its backend node id, role, name, value and states, `*` before ids not in the previous listing (`bu1:browser_use/ax.py:490-668`, `:604-605`). Capped at 3,000 characters, top 80 % and last 20 % kept. Text is kept only if visible (the accessibility tree keeps invisible success banners "which agents then report as success", `ax.py:174-197`, authors' comment).
- Each `bu.click` or `bu.type` prints one line: ok, the target, and "navigated to", "page changed" or "no change". Decided by a before and after probe: new document or URL, else a count of DOM mutations plus input events (`ax.py:767-803`). Clicks are refused with a reason when the target is detached, disabled, hidden, outside the viewport or covered (`ax.py:704-765`).
- Authors' claim: ultrafast is the default for the vendor's fast models, because Google Flights went from 0 of 3 to 3 of 3 (`bu1:service.py:312-314`). The default engine for other models is the pull mode.
- Inference for CUGA: "state after the action, and whether anything changed" is the part worth keeping. It matches RE-1 (settling) and RO-4 (a stall is the same observation after different actions). The mark for new elements helps the model; the observation identity (RE-9) must not depend on it.

### 7.2 Budgets and delivery

- Reserved last turn: the loop reserves time for a delivery-only turn (`bu1:loop.py:150-153`, `:430-442`). The model is told not to act; tool choice is limited to the delivery tools or function tools are withheld (`loop.py:1006-1023`); python calls on that turn are answered "not run".
- Partial results: `checkpoint(filename, value, partial=True)` writes an atomic redacted file; at the end, a non-completed run returns the partial as output (`bu1:worker.py:742-751`, `loop.py:1313-1318`).
- Delivery guards (each once per run, skipped on the last request): a delivery sharing its response with a later call; a placeholder or empty value; links to files that do not exist (`loop.py:219-281`). The authors' comments name the incidents behind them (section 7.8 on tests, and `loop.py:219-224`, `:254-256`).
- The success verdict is optional and described as true only when every value was observed this session. When missing, `result.success` is `None`; "a missing verdict never reads as success" (`bu1:views.py:100`, `:106-108`; `MIGRATING.md:66`).
- Inference: all four map to RP-5 and RO-3. The guards are checks on the model's claim of completion; in CUGA the stop condition is data checked by code (RS-3), so the guards become one more input to that check, not the check.

### 7.3 Guards: domain restriction and what it does not stop

Three layers, plus a prompt line (`bu1:browser_use/domains.py:197-475`).

| Layer | What it does | Can the model influence it? |
| --- | --- | --- |
| 1. Helpers refuse | The REPL's helper functions (`new_tab`, `http_get`, raw `Page.navigate` through `cdp`) check the URL and raise before anything navigates (`worker.py:544-548`, `:652-655`, `:699-702`) | Yes: it is code in the process the model's code runs in. Authors' claim: deliberate evasion is not stopped. |
| 2. Browser blocks | A guard with its own CDP WebSocket intercepts main-frame document requests browser-wide and fails disallowed hosts; iframes pass; a tab that turns disallowed without an interceptable request goes to `about:blank` (`domains.py:281-439`) | No, as long as the guard process is outside the model's process. It is started by the library, not by a cell. Absent when attached to the user's own Chrome. |
| 3. After-cell sweep | After every cell, every page tab on a disallowed URL is sent to `about:blank`; a notice is put before the cell output (`browser.py:1017-1028`, `domains.py:456-475`) | No for the check, but it runs after the page could be read. |

The authors document what these do not stop (`bu1:MIGRATING.md:232-249`, `domains.py:16-19`): subresources of an allowed page ("a page on an allowed domain can still send data anywhere"), the REPL's own Python networking, speculative prefetch and prerender, an iframe of a disallowed site inside an allowed page, navigations that skip the helpers on the user's Chrome until the reset, deliberate evasion (closing or crashing the browser, opening its own CDP connection), and gaps while the guard reconnects. The authors' summary: "a guard for an aligned model, not a sandbox"; run untrusted tasks in a container or VM.

Inference: only layer 2 is a guard in the sense of RG-3 "leave-environment" and RG-4. It works because it is a separate connection that the model's code does not own. A governed driver should put its own network interception at that level and still treat subresource exfiltration as out of scope unless the environment is isolated.

### 7.4 Secrets

- Typing by name: `sensitive_data` maps names to values, optionally per site pattern. The model gets names only; one helper `type_secret(name)` types the value (`bu1:session.py:93-137`, `worker.py:853-900`).
- The helper follows focus through frames and shadow roots using the browser's frame tree, refuses when no editable field is focused, and for a site-scoped secret refuses when the receiving frame's URL does not match; an unknown recipient fails closed (`worker.py:753-838`, `:867-896`). Authors' claim: the page can still move focus between the check and the key events (`MIGRATING.md:351-352`).
- A name ending in a fixed suffix types the current one-time code, never the seed (`worker.py:99-106`, `:858`).
- CDP calls containing a placeholder for a known secret are refused (`worker.py:632-643`).
- Redaction forms (`session.py:158-183`): the value, JSON- and HTML-escaped, case variants, reversed, base64 variants, hex, URL-encoded.
- Redaction channels (authors' claim, `MIGRATING.md:354-372`): cell output and its file, errors, output between cells, checkpoint files and the partial result, custom tool results, task and prompts, the final result, compaction archive, judge input, telemetry, `result.messages`.
- The stated gaps (`MIGRATING.md:374-400`): model-written Python can read the values; a transform the redaction does not know (rot13, splitting) passes every channel; screenshots; files the code writes; files the user can read; other processes' environments; the transcript a follow-up continues; judge screenshots "as they are (not redacted)"; an unauthenticated local debugging port on some browser modes.
- For CUGA (inference): typing by name with site scoping and a fail-closed check on the receiving frame is the design to adapt (RG-5). The redaction forms are worth copying as a test list. The gaps all come from one cause: the model runs code in the same trust domain as the values. A typed driver does not have that cause: the model never holds a value, so there is nothing to transform.

### 7.5 Executor and session topology

| Component | Process | Owns | Lifecycle |
| --- | --- | --- | --- |
| Agent | the user's process | the loop, model clients, a control socket on 127.0.0.1 with a random token, the domain guard's own CDP socket | exit handlers kill workers first, then browsers (`bu1:browser.py:487-514`) |
| REPL worker | child process, own process group, allow-listed environment (names matching KEY, TOKEN, SECRET and similar removed) | the Python namespace | started on first use; killed on a cell timeout, a worker exit, a cancel; restarted on the next call; exits when the parent dies (`session.py:395-413`, `worker.py:1088-1107`) |
| Harness daemon | separate long-lived process, one per name | the CDP WebSocket, the attached tab, a 500-event buffer, dialog state; IPC on a private socket or loopback plus token (`bh:src/browser_harness/daemon.py:1`, `:635-663`, `_ipc.py:26-32`) | restarted by `reattach`; stops with the browser unless `keep_alive` |
| Browser | cloud, a launched Chrome, the user's Chrome, or a `cdp_url` | pages, cookies, downloads | stopped at run end unless `keep_alive=True` |

| Event | Survives | Lost |
| --- | --- | --- |
| Error in a cell | REPL state | |
| Cell timeout or worker exit | files, checkpoints, browser, daemon | Python variables, processes the cell started |
| Daemon lost, same browser | tabs and page state | the call in flight |
| Browser replaced | files | tabs, logins, page state, variables |

Also: one `run()` per Agent and one Agent per Browser at a time (`bu1:service.py:453-459`); cells serialised by a lock.

For a session manager (inference): (1) separate "who talks to the browser" from "who decides". The daemon outlives the decider; the decider can be restarted and re-attach. That is the shape RX-3 needs for pause across a restart, if the session is allowed to stay alive while a human decides. (2) The model told "Actions may already have happened; inspect before retrying" is the prompt version of RX-10. (3) A watchdog that cleans up after an unclean parent death (`browser.py:937-945`) is a recovery path for RX-1. (4) One run per Agent per Browser is local; RX-2 asks for the same across replicas, with a bounded wait.

### 7.6 Knowledge by location

- Interaction notes: 18 Markdown files in `bh:interaction-skills/` (connection, cookies, iframes, dialogs, downloads, dropdowns, shadow DOM, uploads and others). No code loads them; the harness `SKILL.md` points the agent to them "if you get stuck" (`bh:SKILL.md:229-250`). The browser-use 1.0 prompt does not mention them (inference).
- Site recipes: 171 folders under `bh:agent-workspace/domain-skills/`. Loaded only when `BH_DOMAIN_SKILLS=1`: `goto_url` returns up to 10 file names for the host's first label (`bh:src/browser_harness/helpers.py:152-157`). Off by default. Authors' reason (commit message, 2026-05-01): the recipes "are community-contributed and quality varies; defaulting them off avoids polluting the average run while preserving the contribution loop".
- Who writes them (authors' claim): "agent-generated when possible" (`bh:AGENTS.md:56`); the harness is told to let the agent write them while it works (`bh:CONTRIBUTING.md:20-28`). The latest commits are "fixes from website review", so humans edit them too (inference).
- The agent-extensible helper file: `agent_helpers.py` in the agent workspace is imported on every helper import; "the agent writes any missing helper as it works" (`bh:src/browser_harness/helpers.py:653-668`, `bh:README.md:18`). In browser-use the workspace is a fresh per-run folder because a prompt-injected run "could plant [it] for later runs" (`bu1:session.py:382-384`, authors' comment).
- Rule for CUGA: **text or code written by an agent is never loaded into a later run without review.** The authors' own two statements (agent-written skills are the intended supply; planting is the stated risk) show why: the supply chain for knowledge is also an injection path (RG-4). Knowledge by location is wanted as profile and site data (RE-3), authored or approved by people, versioned like procedures (RS-1).

### 7.7 Outcome checks

- Prompt rules (authors' text, paraphrased): verify the actual outcome after every mutation; keep source observations unchanged; distinguish discovered, attempted, fetched, verified; mark inferred values; report blockers honestly (`bu1:prompt.py:22`, `:28`, `:36-42`).
- Delivery guards and the optional success flag (section 7.2).
- The judge: one low-effort model call after the run, with the task, a trace of at most 120,000 characters and the last 4 distinct screenshots. Labels: `success`, `failure_reason`, `description`, `prompt_injection_detected`, `bot_block_or_captcha_detected`, `gotchas` (`bu1:judge.py:48-77`). It changes only `result.judgement` and the usage totals; the authors' claim is that it "never fails a run" (`judge.py:176-180`, `service.py:600-620`).
- 0.x had the same: a judge after `done` that does not overwrite the agent's own `success` (`bu0:service.py:1629-1666`). Inference: the judge exists because the self-reported verdict is not trusted.
- For CUGA (inference): the labels `prompt_injection_detected` and `bot_block_or_captcha_detected` are useful as audit fields (RG-7). The judge may inform the run receipt. The stop condition stays code (RO-3). Judge screenshots are not redacted in browser-use; here they would be masked first (RG-5).

### 7.8 Tests

- A scripted model: `script(*turns)` builds a function model that returns the listed tool calls in order and records each request; an extra call fails the test (`bu1:tests/ci/conftest.py:125-137`). This is the shape of RT-2.
- A real worker and a real headless Chrome per test module, with a named daemon; domain tests have one test per layer plus an end-to-end run (`conftest.py:66-108`, `tests/ci/test_domains.py:1-6`).
- Everything outbound is blocked or faked: providers never called, telemetry redirected to a dead local address, a daemon name that does not exist so a stray worker fails instead of driving the developer's browser (`conftest.py:19-35`).
- CI: tests that need Chrome carry a `chrome` marker; a separate job runs them and fails if Chrome is missing (`bu1:.github/workflows/test.yaml:28-65`).
- Authors' claim: "One regression test per bug, failing before the fix"; "Never call paid APIs or create cloud browsers in tests" (`bu1:AGENTS.md:45-47`). Test names mirror incidents. Whether every bug has a test was not checked.
- The 42 incident comments in `loop.py`, `session.py` and `worker.py` are a catalogue of what goes wrong with live models: a stub finish followed by a real one, an empty list delivered with the data in a variable, tool-call markup written as text, a dialog that makes every call wait its full timeout, a secret placeholder typed into a field and then reported as wrong credentials (`bu1:loop.py:219-224`, `:254-256`, `:361-362`, `worker.py:573-601`, `:632-634`). All authors' claims; nothing was run. Inference: they are test cases for CUGA's scripted-model suite (RT-2), written down for free.

### 7.9 Configuration

- A small constructor: task, model, browser, tools, output schema, secrets, an appended prompt, reasoning level, mode, workspace, a few flags (`bu1:service.py:243-264`). The prompt is fixed; the caller can only append.
- Named errors before anything starts: removed or unknown argument, wrong types, an unsupported model type, a missing key, a bad browser option, an unwritable directory (`service.py:209-322`, `bu1:browser_use/exceptions.py`). Preflight rejects a bad key or unknown model before a browser starts (`service.py:486-497`).
- Defaults that reach the vendor's cloud (`bu1` citations as listed):

| Default | What goes out | How it is turned off |
| --- | --- | --- |
| No model given: vendor gateway `bu-4.0` (`llm/__init__.py:29-31`, `:228-260`) | every prompt, page text, screenshot; a preflight request | pass your own model |
| `Browser()`: vendor cloud browser (`browser.py:48`, `:969-990`) | the browsing; a live-view link printed to stderr that anyone can use to control the browser | `Browser('chromium')`, `Browser('chrome')` or `cdp_url=` |
| Telemetry to a vendor analytics endpoint (`config.py:36-39`, `telemetry/service.py:1-7`) | per run: configuration, counts, hostnames, URLs without query strings, error messages, the final result and the judgement, scrubbed | `ANONYMIZED_TELEMETRY=false` |
| `report_issue()` advertised in the system prompt (`prompt.py:33`, `feedback.py:120-161`) | a scrubbed message, at most 3 per run | follows telemetry |
| Interactive sign-in when no key is found (`auth.py:32-136`) | an OAuth login | `BROWSER_USE_AUTO_LOGIN=false`; skipped in CI and without a terminal |
| `http_get` in the agent | plain HTTP from the machine | |

Inference: the no-cloud setup is an own model, `Browser('chromium')` and telemetry off; the README gives a local-model example (`bu1:README.md:234`). For CUGA all four vendor defaults are inverted: nothing is sent unless configured, per agent instance (RE-4).

## 8. Four routes to a web environment for CUGA

Facts about CUGA's current browser path (read from CUGA's source; not executed):

- The browser is started only in web and hybrid modes (not in API mode); a headed Chromium per server process, never closed by the server; the Playwright handle and the test-id attribute are process-wide globals, shared by all threads, with no lock (`src/cuga/backend/server/main.py:1271-1295`, `browser_env/browser/utils_async.py:7-21`, `gym_env_async.py:258`).
- The loop is planner then action, with the tool call executed by the server outside the graph (`main.py:2630-2670`, `cuga_graph/utils/controller.py:58-81`). Four tools are bound: click, type, select, go back. There is no step limit on the server loop. Each action sleeps 4 s plus `slow_mo` 1 s per Playwright operation plus 0.5 s and a 15 s load wait in `env.step` (`nodes/cuga_browser/action_agent_event_processor.py:210`, `browser_env/browser/open_ended_async.py:29`, `gym_env_async.py:485-486`).
- Per-turn data (the planner's screenshot among it) passes through process-wide objects shared by every conversation, and every checkpoint stores the full page text, with no size cap.
- `go_back` cannot work on the Playwright backend (a sync function called un-awaited, `tools/playwright_commands.py:323-334`).

These are reasons the existing path is a source of parts, not a driver to wrap whole.

Stand-alone modules (parts that import none of the server, the agent state or the graph nodes; "yes" means a text search found no such import, not that the module was run):

| Module | Use | Stand-alone |
| --- | --- | --- |
| `browser_env/page_understanding/extractor_utils/extract_async.py` and `javascript/*.js` | marks the DOM with element ids, extracts DOM snapshot, merged accessibility tree, focused id, viewport screenshot | yes (needs a Playwright page) |
| `page_understanding/pu_extractor.py` | `extract(context, page)` returns the structured page | yes |
| `page_understanding/tranformer_utils/transform_utils.py` | accessibility tree to indented `[id] role 'name'` text | yes, pure stdlib |
| `browser_env/tools/providers.py` | a protocol for tool implementations | yes |
| `browser_env/browser/open_ended_async.py`, `utils_async.py` | viewport and timing constants, a global Playwright singleton | small; the singleton is wrong for a driver with its own lifecycle |
| `browser_env/browser/gym_env_async.py` and the `gym_obs` helpers | launch, step, observation | no: coupled to browsergym, gymnasium, numpy; shared global |
| `tools/playwright_commands.py` | click, type, select, go back | mostly; reads the page from a config dict; `go_back` broken; overlay animations mutate the target page |

All of them import `cuga.backend.utils.consts`, which imports `cuga.config` (settings load with side effects). A driver that follows RE-4 and RP-10 must cut that import or inject the constants.

### Route (a): CUGA's browser code wrapped as a driver

| Item | Assessment |
| --- | --- |
| Requirements that hold inside | Governance sits in CUGA (RG-1 to RG-7), because the driver implements the interface and CUGA calls it. RE-6 holds with the stand-alone extractor. RE-7, RX-1 and RX-2 do not hold in the existing env: it is never closed, global, unlocked. |
| Dependencies and platforms | Already in CUGA's stack: Playwright, plus browsergym-core, gymnasium, numpy, Pillow for the coupled parts. Must become an optional extra (RP-10, RX-7). Container: the image installs a headless shell while the code asks for a headed channel; not checked. |
| Licence | CUGA's own (Apache-2.0). |
| Release stability | Own cadence; the module has unit tests only, no test that drives a browser. |
| What leaves the machine | Model calls only. |

Wrapping the whole env imports its defects (global state, fixed sleeps). Taking the stand-alone parts does not.

### Route (b): the harness as the driver

| Item | Assessment |
| --- | --- |
| Requirements that hold inside | The helpers are a thin CDP toolbox: 26 functions plus recording helpers (`bh:src/browser_harness/helpers.py`). A typed driver can call them, so RE-7 and RG-3 hold above it. Not holding: RE-4 and RP-10, because the helpers read process-wide environment variables for configuration (the daemon name and `BH_*` variables), the library has no `__all__`, and importing it loads agent-written files (`helpers.py:653-668`); the worker in browser-use restores its environment after the import for that reason (`bu1:worker.py:494-499`). |
| Dependencies and platforms | `cdp-use==1.4.5`, `fetch-use==0.4.0`, `pillow`, `websockets==15.0.1` (`bh:pyproject.toml:24-32`). Python 3.11 or newer; classifiers 3.11 and 3.12 only. CUGA needs 3.11.5 to below 3.15. A separate long-lived daemon process per browser. |
| Licence | MIT; attribution notice required if code is copied (inference: MIT requires the notice with copies). |
| Release stability | "Development Status :: 3 - Alpha" (`bh:pyproject.toml:15`); untagged clone; the authors say to pin the exact version because releases can break things (`bu1:README.md:123`). |
| What leaves the machine | `http_get` goes through a vendor proxy when the vendor API key is set (`helpers.py:628-645`); the harness has its own telemetry setting, turned off together with the browser-use one (authors' claim, `bu1:MIGRATING.md:366-370`). A local browser by `cdp_url` sends nothing by itself. |

### Route (c): browser-use as a whole, as one tool or sub-agent

| Item | Assessment |
| --- | --- |
| Requirements that hold inside | None of RG-1 to RG-7 reach inside a run. The model runs Python as the user; there is no approval seam, no per-action hook, no per-action restriction, no file allowlist; the domain guard is "not a sandbox". RO-1, RE-7, RX-6, RX-10 cannot be stated for a cell. RP-9: LangChain models raise `TypeError`, so CUGA's `LLMManager` cannot hand over its model without an adapter (inference: through a Pydantic AI model object or an OpenAI-compatible endpoint). |
| Dependencies and platforms | 10 exact pins including `pydantic==2.14.3`, `pydantic-ai-slim==2.66.0`, `google-genai==2.34.0`, `mcp==2.3.0` (`bu1:pyproject.toml:18-29`); a supply-chain date freeze. Conflicts with CUGA's own resolver are likely (inference). Python 3.11 to 3.14. |
| Licence | MIT. |
| Release stability | Moves fast; the authors say to upgrade "on purpose"; 1.0 removed most of 0.x; 1.0.6 came a week after 1.0.0. |
| What leaves the machine | By default: every prompt and screenshot to the vendor gateway, the browsing in a vendor cloud browser, telemetry. All can be turned off by configuration (section 7.9). |

Delegating gives the model the whole browser with only a task string and a result. As one tool call, it is "a tool whose effects cannot be classified before it runs".

### Route (d): a browser MCP server

| Item | Assessment |
| --- | --- |
| Requirements that hold inside | The server exposes typed tools, so RE-7-style validation and RG-3 classification are possible at CUGA's side by tool name and arguments. The page-dependent part of risk (what a click on this button does) is known only to the environment, not to the server (inference). RE-1 settling and RE-6 identity are whatever the server gives. |
| Dependencies and platforms | A separate process, usually Node or Python, started by CUGA or the host. Choice is open: the harness has an optional MCP server (`bh:src/browser_harness/mcp_server.py`, `mcp==2.1.1` optional); two other servers appear in the authors' comparison. |
| Licence | Per server; check before shipping. |
| Release stability | Per server. In the authors' comparison, versions changed fast (Playwright MCP 0.0.83, Chrome DevTools MCP 1.10.1). |
| What leaves the machine | Per server; a local browser sends nothing by itself. |

An MCP server is not a security boundary. It has its own authority over the browser and the machine; a tool call is a request that the server acts on. Governance must run in CUGA before the call, and isolation must come from where the server runs.

### Recommendation

1. Write a web driver against CUGA's environment interface (RE-1), over the browser's DevTools protocol or Playwright. It owns its lifecycle (open, health, close), is not global, and is an optional extra (RP-10, RX-7).
2. Reuse CUGA's stand-alone page-understanding modules (the extractor, the accessibility-tree transform, the provider protocol) after cutting their `cuga.config` import. Do not reuse the browsergym-coupled environment, the fixed sleeps or the overlays.
3. Borrow designs, not code, from the harness and from browser-use: the settle-by-quiet-window rule, the changed-or-not result line, click refusal reasons, dialog-aware calls, domain guard layer 2 on its own connection, secret typing by name with a fail-closed frame check, the redaction-form list, the daemon split between decider and browser, and the test layout (section 10). Where code is copied (MIT), keep the notice.
4. Route (c) is rejected: governance cannot reach inside it, and its 1.0 refuses LangChain models (RP-9).
5. Route (d) is possible later as a transport behind the same driver interface, not as the first driver. An MCP server is not a security boundary; the risk map and the approval stay in CUGA.
6. Route (b) as a library under the driver is a fallback if CDP plumbing proves costly. It needs a wrapper that sets configuration explicitly, avoids the agent-extensible helper file, and pins an exact version. Not recommended for v1 (inference: Alpha status and an untagged clone).

If the web environment is designed but not built, the first version runs against the synthetic reference environment (RE-2, RT-1) only. The interface, the contract suite (RT-3) and the scripted-model loop tests (RT-2) are complete without a browser. A request for a web environment returns a named error before any session opens ("environment kind not installed"), the way browser-use raises named errors before a browser starts. The existing planner-and-action browser path stays unchanged and is not routed through the new agent.

## 9. What not to take

Choices that are right for browser-use's market (a general web agent for developers, sold with a cloud) and wrong here.

| Choice | Why it fits browser-use | Requirement it would break |
| --- | --- | --- |
| The model writes code that runs as the user | The model is capable; the user is the only stakeholder | RG-3, RG-4, RG-6: no action to classify, no read-only enforcement |
| One tool, no typed action | Removes helper layers the model works around (authors' claim) | RE-7, RG-7 |
| No approval, no per-step hook, no pause | Library users run unattended | RG-1, RG-2, RP-4, RX-3 |
| A domain guard that is "not a sandbox" | The model is assumed aligned; the user can add a VM | RG-3, RG-4 |
| Fixed, append-only system prompt | The prompt is tuned against a benchmark; "evaluated; do not edit it casually" (authors' claim) | RP-3, RE-1 |
| Exact-pinned dependencies and a supply-chain date freeze | Reproducible application | RP-10 (library in a larger resolver) |
| Model resolver without LangChain | One engine, fewer wrappers | RP-9 |
| Vendor gateway, hosted browser, telemetry and sign-in as defaults | The vendor's business | RG-5 intent, RX-7, nothing outbound by default |
| Model-initiated `report_issue()` sent to the vendor | Product feedback | RG-5, nothing outbound |
| Retries effectively unbounded (1,000,000) | A strong model recovers from bad calls | RO-4, RO-6 |
| A model that decides when to look at the page | Fewer tokens (authors' claim) | RO-1 (observation after every exchange), RE-9 |
| A text reply ends the task | Saves a request on most runs (`bu1:loop.py:358-360`) | RO-3, RO-7 |
| One run per Agent per Browser, local | Developer machine | RX-2 |
| Agent-written helper and skill files loaded in later runs | A learning loop (authors' claim) | RG-4, RS-1 |
| Self-reported success with an advisory judge | A product metric | RO-3 |
| Environment-specific interface (CDP everywhere) | Only one environment | RE-1, RE-2 |

## 10. Adopt, adapt or reject

Verdict meanings. Adopt: take the design as is. Adapt: take the idea and change the unit or the owner. Reject: do not take it. All paths are inside the three clones.

| Mechanism | Where it lives | Requirement it serves | Verdict | Cost of taking it |
| --- | --- | --- | --- | --- |
| Reserved delivery-only turn before the budget ends | `bu1:browser_use/agent/loop.py:150-153`, `:430-442` | RP-5, RO-6 | adopt | one extra model turn per run that hits a budget; per-phase version needs phase budgets |
| Restrict tool choice on the delivery turn, refuse actions there | `bu1:loop.py:1006-1023`, `:502-508` | RP-5 | adopt | provider-specific rules (some models refuse forced choice) |
| Per-action deadline cut to the time left | `bu1:loop.py:174-184` | RX-5 | adopt | timeouts at action, step, phase and run need one clock |
| Partial result saved during the run, returned on failure | `bu1:browser_use/repl/worker.py:742-751`, `loop.py:1313-1318` | RO-7, RO-6 | adapt | typed per-phase results instead of a file; must be redacted |
| Delivery guards (split, placeholder, missing files) | `bu1:loop.py:219-281` | RO-3 | adapt | become inputs to the code-checked stop condition, not the check |
| Missing verdict is never success | `bu1:browser_use/agent/views.py:100`, `:106-108` | RO-3, RO-7 | adopt | none |
| Advisory judge with labels | `bu1:browser_use/agent/judge.py:59-77`, `service.py:600-620` | RO-3, RG-7 | adapt | one model call per run; screenshots must be masked first (RG-5) |
| Three-layer domain guard, layer 2 (own CDP connection, browser-wide interception) | `bu1:browser_use/domains.py:281-439` | RG-3 (leave-environment), RG-4 | adapt | a second connection to maintain; reconnect gaps must fail closed |
| Helper-level URL refusal as the only guard | `bu1:browser_use/repl/worker.py:544-548`, `:652-655` | RG-3 | reject | the model's code can bypass it (authors' list) |
| After-cell tab sweep | `bu1:browser_use/browser/browser.py:1017-1028`, `domains.py:456-475` | RG-3 | adapt | runs after the page could be read; useful only as a backstop |
| Secret typed by name, site-scoped, fail-closed frame check | `bu1:worker.py:853-900`, `:753-838` | RG-5 | adapt | the driver finds the receiving frame; one-time-code suffix rule optional |
| Refuse placeholders in raw protocol calls | `bu1:worker.py:632-643` | RG-5 | reject | not needed when no raw protocol surface is exposed to the model |
| Redaction forms list (escapes, case, reversed, base64, hex, URL) | `bu1:browser_use/repl/session.py:158-183` | RG-5 | adopt | as a test list for masking, not as the only defence |
| Worker environment allow-list | `bu1:session.py:43-56`, `:78-87` | RG-5, RX-4 | adopt | any driver process started by CUGA |
| Accessibility listing with new-element marks | `bu1:browser_use/ax.py:490-668`, `:604-605` | RE-6 | adapt | size cap 3,000 characters is too small for forms; identity (RE-9) must not rely on the marks |
| Changed-or-not line after an action | `bu1:ax.py:767-803` | RE-1 (settling), RO-4 | adapt | probe code per driver; cross-origin frames cannot be watched |
| Settle by quiet window, never a fixed sleep | `bu1:ax.py:408-450` | RE-7 (bounded waits) | adopt | needs per-environment tuning of the quiet time and cap |
| Click refusal with a reason (covered, disabled, hidden, outside) | `bu1:ax.py:704-765` | RE-7 | adopt | more driver code; fewer silent no-ops |
| Dialog-aware protocol calls | `bu1:worker.py:573-601`; `bh:src/browser_harness/daemon.py:541-563` | RE-7, RX-5 | adopt | a dialog state in the driver; a policy for accepting dialogs (risk-classified) |
| Python cell as the action unit | `bu1:loop.py:168-202` | none | reject | breaks RE-7, RG-3, RG-7 |
| Fixed, append-only system prompt | `bu1:service.py:89`, `:117` | RP-3 | reject | |
| Screenshot pruning (keep newest 2) | `bu1:loop.py:1030-1055` | RO-2 | adapt | cache effects noted by the authors (batch pruning) |
| Compaction checkpoint that says "a summary is not verification" | `bu1:loop.py:722-751` | RO-2, RP-5 | adapt | already a CUGA concept (summarisation); take the wording as a rule |
| Output cut with a file path to the full text | `bu1:session.py:42`, `:208-219` | RE-6 | adapt | the file must be under the run's masking and retention rules |
| Separate daemon owning the browser connection | `bh:src/browser_harness/daemon.py:1`, `:635-663` | RX-1, RX-3 | adapt | a process to supervise; useful only if sessions outlive the decider |
| Kill the whole process group on a hung executor | `bu1:session.py:222-237` | RX-1, RX-5 | adapt | only for out-of-process drivers |
| Cleanup watchdog after an unclean parent death | `bu1:browser.py:937-945` | RX-1 | adopt | a small watcher process |
| Per-run agent workspace; never load the global helper file | `bu1:session.py:382-384` | RG-4 | adopt | none |
| Agent-extensible helper file | `bh:src/browser_harness/helpers.py:653-668` | none | reject | RG-4: agent-written code loaded into later runs |
| Site recipes loaded only when switched on | `bh:src/browser_harness/helpers.py:152-157` | RE-3, RS-1 | adapt | recipes become reviewed profile or site data, not first-label file names |
| Interaction notes (iframes, dropdowns, uploads, dialogs) | `bh:interaction-skills/` | RE-3 | adapt | content must be re-checked and turned into driver rules and tests |
| Named errors before anything starts | `bu1:browser_use/service.py:209-322`, `browser_use/exceptions.py:34-40` | RE-4, RS-1 | adopt | a list of errors to keep in step with the docs |
| Scripted function model for loop tests | `bu1:tests/ci/conftest.py:125-137` | RT-2 | adopt | a fake in CUGA's own model layer |
| Real headless browser per test module, marker, separate CI job | `bu1:tests/ci/conftest.py:66-108`, `.github/workflows/test.yaml:28-65` | RT-1, RT-3 | adapt | a browser in CI for the web driver only; the core suite stays browser-free (RX-7) |
| Stray-worker guard in tests (daemon name that does not exist) | `bu1:tests/ci/conftest.py:19-35` | RT-1 | adopt | none |
| Telemetry on by default | `bu1:browser_use/config.py:36-39`, `browser_use/telemetry/service.py:1-7` | RG-5 intent | reject | |
| Vendor gateway and cloud browser as defaults | `bu1:browser_use/llm/__init__.py:29-31`, `browser_use/browser/browser.py:48` | RP-9, RX-7 | reject | |
| Model-initiated issue reports to the vendor | `bu1:browser_use/agent/prompt.py:33`, `browser_use/telemetry/feedback.py:120-161` | RG-5 intent | reject | |
| Unbounded tool retries | `bu1:browser_use/tools.py:32-34` | RO-4, RO-6 | reject | |
| 0.x per-provider structured-output repairs (fenced JSON, double-serialised fields, markup in a field) | `bu0:browser_use/llm/anthropic/chat.py:287-366`, `browser_use/llm/groq/parser.py:18-48` | RP-9, RO-5 | adapt | a catalogue for models without native tool calling; repairs must stay within a bounded number of turns |
| 0.x multi-action list that stops on error, `done`, URL or tab change | `bu0:browser_use/agent/service.py:2755-2873` | RO-1 | adapt | a transaction needs declared members and a check on the target after each input, not only on URL |
| 0.x replay by matching recorded elements to new ones | `bu0:service.py:3554-3712` | RX-6 | reject | it re-executes recorded actions against a live page and can write twice; the replay this set needs is a test double that serves recorded observations and never acts on a live target |
| 0.x soft loop detection (nudge only) | `bu0:browser_use/agent/views.py:157-248` | RO-4 | reject | a stall must end the run with a reason; use as a signal source only |
