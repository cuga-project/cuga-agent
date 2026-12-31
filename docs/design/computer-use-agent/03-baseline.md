# Computer-use agent: baseline (milestone M0)

Status: measured 2026-12-15 on CUGA v0.4.7 (`5c461f97`), on one laptop. M0 is done. The defects
listed at the end are not fixed as part of this work for now.

M0 asked two things: where does the time of one step go today, and what does CUGA have to gain
before the agent of [02-plan.md](02-plan.md) can plug into it.

## Findings

1. **CUGA's own cost per step is small.** It is 7 to 16 ms per step, next to a model call of about
   1.8 seconds. Running model steps inside CugaLite's loop costs about half a percent of a step.
2. **The model call is the step.** With a small, fast model, one action takes about 1.8 seconds, and
   the model writes about 23 tokens in that time. A step that code takes instead costs milliseconds.
3. **What grows is what is kept.** Today every screen stays in the prompt and in saved state. Ten
   steps over screens of 4,000 characters cost 138,616 input tokens. A turn of 50 steps over web-sized
   screens leaves a checkpoint database of 234 MB.
4. **Nothing in shared code has to change to start M2.** Public extension points of v0.4.7 already
   cover what the first version needs. Two additions are needed later, and one of them is already an
   open, approved pull request by a maintainer.
5. **An approval pause is cheap for the machine.** A step that pauses and is approved at once costs
   about 15 ms more than a step that does not pause.
6. **Three known defects are still there.** Each was reproduced. They hurt any run that pauses often.

## How it was measured

A new tool, `src/system_tests/profiling/step_loop/measure_step_loop.py`, runs one turn of CUGA's
function-calling loop with one tool call per step. A scripted model asks for the tool, and the tool
returns an "observation" of a chosen size, so the time around the model and the tool is CUGA's own.
Each configuration runs in a fresh process with an empty env file, a temporary directory and a
temporary database. The tool's README says how to run it.

Three screen sizes stand for three cases: 200 characters (a short reply), 4,000 (a form) and 24,000
(a listing of a web page).

"CUGA per step" is the time from the model's reply to the tool, plus the time from the tool's result
to the next model call.

## Where the time of a step goes

With a real model, a low-cost one (GLM-5.3-Flash), one run each:

| Screen (chars) | Steps | Model call, median | CUGA per step, median | Input tokens, first to last step | Input tokens, whole turn | Output tokens, whole turn |
| --- | --- | --- | --- | --- | --- | --- |
| 4,000 | 10 | 1,757 ms | 8.6 ms | 395 to 20,015 | 138,616 | 438 |
| 24,000 | 6 | 1,826 ms | 10.1 ms | 395 to 54,445 | 235,136 | 350 |

Both runs finished the task. The tool itself took no time, because it only returns text; a real
environment adds its own waiting.

With the scripted model, 50 steps, the median of three runs, state saved in memory:

| Screen (chars) | Policies | CUGA per step, median | 95th percentile | First 5 steps | Last 5 steps | Start of turn | End of turn |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 200 | off | 7.2 ms | 9.9 ms | 5.9 ms | 9.5 ms | 7.3 ms | 7.1 ms |
| 200 | on | 8.9 ms | 11.3 ms | 7.4 ms | 11.2 ms | 8.9 ms | 8.9 ms |
| 4,000 | off | 7.8 ms | 11.1 ms | 6.0 ms | 11.1 ms | 7.1 ms | 8.0 ms |
| 4,000 | on | 9.8 ms | 13.0 ms | 7.5 ms | 12.6 ms | 9.3 ms | 9.3 ms |
| 24,000 | off | 13.5 ms | 22.1 ms | 7.1 ms | 22.4 ms | 7.1 ms | 11.1 ms |
| 24,000 | on | 15.6 ms | 24.5 ms | 8.5 ms | 24.3 ms | 9.5 ms | 12.6 ms |

- With policies on, the approval check adds about 2 ms per step.
- The cost rises during a turn because the state that is saved at every step grows. With screens of
  24,000 characters the last five steps cost three times the first five.
- The first turn of a process takes about 4.5 seconds before its first model call. That is imports
  and building the graph, once.

A step that pauses for approval and is approved at once, 10 steps:

| Screen (chars) | CUGA per approved step, median | Of which from the approval to the tool | Of which from the model's reply to the pause |
| --- | --- | --- | --- |
| 200 | 23.4 ms | 13.1 ms | 6.9 ms |
| 4,000 | 20.5 ms | 11.6 ms | 6.0 ms |
| 24,000 | 22.7 ms | 11.9 ms | 6.1 ms |

The first approval in a process costs about 250 ms once.

## What grows with every screen

The prompt and the saved state after 50 steps, scripted model:

| Screen (chars) | Prompt at step 50 | State saved at step 50 | State saved over the turn | SQLite saver files after the turn | End of turn with SQLite |
| --- | --- | --- | --- | --- | --- |
| 200 | 22,200 chars | 154 kB | 4.3 MB | 6.0 MB | 94 ms |
| 4,000 | 208,600 chars | 1,288 kB | 35.7 MB | 42.5 MB | 251 ms |
| 24,000 | 1,188,000 chars | 7,245 kB | 200.6 MB | 234.0 MB | 1,080 ms |

- **The prompt holds every screen.** It grows by one screen per step. In the first steps it grows
  by two, because the summary of stored variables repeats each new result until that summary reaches
  its cap of 12,000 characters.
- **A screen costs more tokens than its length suggests.** The 24,000-character listing was about
  9,800 tokens for this model, about 2.4 characters per token. After six such screens the prompt was
  64,271 tokens.
- **State holds every screen twice.** At step 50 with screens of 24,000 characters, the transcript
  (`chat_messages`) is 1.2 MB and the stored variables (`variables_storage`) are 1.2 MB: every
  function-calling result is kept as a variable as well.
- **All of it is saved again at every step.** The loop saves four times per step: two checkpoints,
  and the two sets of writes that lead to them. At step 50 that is 7.2 MB per step: the transcript
  four times and the variables twice.
- **A durable saver writes it all to disk.** The writes run in the background, so they do not slow
  a step. The turn waits for them at its end.

The design of [02-plan.md](02-plan.md) (choice C12) keeps a short record per step and sends the
current screen for one call only. A probe of that shape on v0.4.7, with public hooks only:

- the prompt grew by 134 characters per step, not by a screen;
- the screen text was in the call it belonged to, in no later call and not in saved state;
- saved state after three steps was 4,323 characters.

Computed from the measured sizes, not measured: ten steps over screens of 4,000 characters would
cost about 23,000 input tokens that way, against the 138,616 measured today. The gap widens with
every step, because today's cost grows with the square of the number of steps.

## What CUGA offers today, and what is missing

Each line was checked on v0.4.7, by a probe where the last column says so.

| Need | What v0.4.7 offers | To add | Checked by |
| --- | --- | --- | --- |
| The environment's actions as tools next to API tools, one action per model call | `CugaAgent(tools=...)`, `execution_mode="function_calling"`, `step_discipline="one_tool_per_step"`. All tools are bound for the model up to 128 | nothing | probe: 41 tools given, all bound |
| A tool learns which conversation it serves | `agent.hooks.thread_id`, read inside the tool call, when the agent has at least one hook | nothing to start. Later, small: the sandbox step binds `InjectedToolArg` context for any tool that declares it, as the house rules ask | probe: two conversations at once, each tool call saw its own; none without a hook |
| The current screen goes to the model for one call and is not stored | The `before_llm_call(thread_id)` hook: its text is added at the end of the system message of that call | nothing to start. Later, optional: an outbound-only message after the history, so the stable start of the prompt can be cached | probe |
| A tool's reply is a short record | A tool returns what it chooses. The result is kept in the transcript and as a variable; both stay small | nothing | probe |
| A pause for approval before an action | A tool-approval policy by tool name. The pause and the resume go through the existing approval action. The card shows the call and its arguments | nothing for approval by kind of action, or for the start of a procedure. For approval that depends on the state, with a card written by code: see "Open work upstream" | measured, and `tests/unit/test_fc_sdk_tool_approval.py` |
| A procedure that takes longer than 30 seconds in one tool call | One time limit for every block, `sandbox_execution_timeout`, 30 seconds. At the limit the tool call is cancelled and the model is told | a time limit per tool. A longer limit for one kind of block exists already (`delegation_execution_timeout`). Until then the procedure tool returns before the limit and is called again | probe: limit set to 2 seconds, the tool was cancelled |
| A long run driven by the model | The step limit (70, about 35 actions) can be set per call with `cuga_lite_max_steps`. The tool budgets (256 per turn, 2,000 per conversation) are settings | nothing | used by the measurement tool |
| The session is closed when the task ends | The `on_task_end` hook. `CugaAgent.aclose()` closes only the knowledge client | nothing to start: the hook, a timer in the session registry, and a handler at process exit. Later: `aclose()` reaches registered closers | read |
| A record of the run that survives a pause | Graph state has no place for it | nothing: the core keeps its own journal, keyed by conversation | follows from the second line |
| The environment's instructions in the prompt | `special_instructions=` and the `before_llm_call` hook | nothing | probe |
| `CugaAgent(environment=...)` | not present | the argument itself. M2 can start with a helper that returns `tools=` and `hooks=`; the argument is added when its shape is agreed | read |

Two things the core has to get right because of what was found:

- **It must be safe when its tool call is cancelled.** A cancelled procedure is exactly the case of
  choice C8: if the cancellation falls between "sent" and "observed", the outcome is unknown.
- **It must not read `InvokeResult.error` to know whether a run failed.** A turn that ends on the
  step limit returns the limit text as its answer and leaves `error` empty. The core reports its own
  outcome.

### Open work upstream

- **A tool that pauses the run.** Pull request #1256 (open, approved, issue #1254) lets a tool
  return a request for a user interaction. CUGA stops the turn, the host application handles the
  interaction, and the run continues with the host's result. Its proposal says that a stale or
  repeated resume is refused.
  This is the mechanism the gate needs for an approval that depends on the state, with a card that
  code writes. The plan should use it instead of adding its own. One point to raise there: after an
  approval, the tool that asked still has to act.
- **Dynamic tool binding in function-calling mode.** Pull request #1104 (open). It may change how
  many tools the model sees.

## Facts re-checked

`00-findings.md` describes CUGA at `053afb67`, 23 commits before v0.4.7. A script compared every
line it cites between the two commits:

| | Citations |
| --- | --- |
| With a line number | 398 |
| In a file that did not change | 199 |
| In a file that changed, cited lines unchanged | 166, of which 150 have a new line number |
| Cited lines changed, to be read again | 33 |

`00-findings.md` keeps its pin and was not rewritten. The facts this plan relies on were checked
again by running v0.4.7. Three of them are different from what `00-findings.md` says:

| `00-findings.md` says | v0.4.7 does |
| --- | --- |
| Above 35 tools the model sees only `find_tools` (section 5, item 21) | In function-calling mode every tool is bound, up to 128; `find_tools` is bound as one more |
| A turn that hits the step limit returns the limit text as `answer` and as `error` (section 3) | `answer` carries the text; `error` is empty, because it is set only when there is no answer |
| A tool needs a closure or a context variable to find its conversation (section 5, item 12) | The hook registry keeps the conversation in a context variable and offers it as `agent.hooks.thread_id` |

A fourth is about to change: nothing lets a tool pause a run (section 5, items 5 and 6). That is
still true in v0.4.7, and pull request #1256 adds it.

## Defects

Reproduced on v0.4.7 with a scripted model. None was found in the issue tracker.

| Defect | What the probe showed |
| --- | --- |
| An approval resume gives the turn a fresh step budget | With a step limit of 6, a run without pauses stopped after 3 actions. The same run with a pause before every action completed all 10 |
| A new message on a conversation that waits for approval leaves it waiting | The new message got its normal answer and the old call did not run. But the conversation still reported a pending approval, and an approval sent afterwards was answered with "Failed to retrieve approved code for execution" |
| A pause on a turn's first tool call loses that turn's user context | Without a pause the user context was in the model call before the tool and in the one after it. With a pause it was missing from the one after |

The first one lets a run that pauses often exceed its step limit. The third one changes what the
model knows after an approval. Each fix would be a small pull request of its own, with a test at the
SDK boundary. Decided on 2026-12-15: they are not fixed as part of this work for now, and the agent
is built so that it does not depend on them.

## What this means for the plan

- **C1 holds.** Model steps stay in CugaLite's loop. Its cost is about half a percent of a step.
- **The first lever is the model call.** A known step that code takes saves about 1.8 seconds and
  thousands of input tokens. That is milestone M3.
- **C12 is confirmed and can be built with public hooks.** Short records in the history and the
  screen for one call only remove the growth of the prompt and of saved state.
- **C7 for the right reason.** Approval by scope is not needed to save machine time; an approval
  costs 15 ms. It is needed because of the person's time, and because an approval inside a run
  should not cost a model call each.
- **M2 needs no change in shared code.** The additions come later and are small: a time limit per
  tool, and the use of #1256 for approvals that depend on the state.

## Spent on the real model

Three runs with GLM-5.3-Flash: about 380,000 input tokens and under 1,000 output tokens.

## How to reproduce

```bash
# The scripted tables
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 50 --policy both --repeat 3
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 50 --saver sqlite --repeat 3
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --scenario approve --steps 10

# A real model behind an OpenAI-compatible gateway
uv run python src/system_tests/profiling/step_loop/measure_step_loop.py --steps 10 --sizes 4000 \
    --model MODEL_NAME --base-url-env MY_BASE_URL --api-key-env MY_API_KEY --env-file .env
```

The probes behind "checked by: probe" and behind the defects are short scripts with a scripted
model. They are not in the repository yet; each becomes a test when the code it checks is written
or fixed.
