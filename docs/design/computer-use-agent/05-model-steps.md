# Computer-use agent: steps taken by a model (milestone M2)

Status: built 2026-12-16 on CUGA v0.4.7 (`5c461f97`). M2's exit condition is met: an open task on
the order desk completes through `CugaAgent.invoke` with a scripted model, including a pause for
approval and a resume. Nothing in CUGA's shared code was changed. The agent was also run with a
real model.

Changed since, in M3 ([06-procedures.md](06-procedures.md)): a look at a screen that was already
shown now answers "Already shown", not "Nothing has changed", and an action that changes the
content of the screen within one state says so. The numbers below were measured before that change;
the tasks were run again after it and took the same number of model calls.

## Findings

1. It works with no change in CUGA. The agent is a helper that hands an ordinary `CugaAgent` its
   tools, one hook and its instructions. That was so in M2. Since then the agent uses three
   additions to CUGA that were made on this branch: `CugaAgent(environments=[...])` (2026-12-16),
   a place for the summary in the message of an approval (2026-12-18), and a hook's text sent
   after the history (2026-12-21). CUGA loads nothing of the package unless an agent is given an
   environment.
2. A real model completed every task after one fix to the wording, 25 runs out of 25, including the
   pause for approval. Before that fix it looked at the screen again and again.
3. Our own code adds 0.2 ms to a step. A step costs about 10 ms between two model calls, and almost
   all of it is CUGA's loop. The target is 25 ms.
4. The prompt no longer grows with the size of the screen. It grows by about 230 to 260 characters
   per step, and two thirds of that is CUGA's own list of variables. The target is 250.
5. For a small model, what a reply says matters more than how short it is. A shorter reply was
   tried and taken back: the model made more calls with it.
6. The largest remaining cost is the model itself: about a second and 1,600 input tokens per step.
   Removing those calls for steps that code already knows is milestone M3.

## What exists

| Where | What |
| --- | --- |
| `src/cuga/backend/computer_use/stepper.py` | Takes one action that somebody else chose: checks it against the screen that was shown, classifies it, asks the gate, writes it down, acts, and says in one line what happened. No model and no CUGA |
| `src/cuga/backend/computer_use/adapter.py` | `ComputerUse`: offers one environment to a `CugaAgent` as tools, a hook and instructions. In M2 the only module that imports CUGA. Since then `hosting.py` and `evaluation.py` do as well |
| `src/cuga/backend/computer_use/render.py`, changed | A screen that is cut to the size limit keeps the elements that can be typed into first. A new function says in a sentence what a screen says and what is filled in, for the approval summary |
| `tests/unit/computer_use/` | 81 more tests, 234 in all. Seven of them run a real `CugaAgent` with a scripted model |

## How to use it

```python
from cuga.backend.computer_use.adapter import ComputerUse

use = ComputerUse(environment=make_environment, profile=profile)
agent = await use.create_agent(model=model, tools=api_tools)

result = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id="conversation-1")
if use.pending("conversation-1"):                       # an action waits for the user's approval
    result = await agent.invoke(None, thread_id="conversation-1", action_response=approval)

await use.aclose()
```

`create_agent` builds an ordinary `CugaAgent`. A caller who builds the agent itself takes
`use.agent_options()`, adds its own tools, hooks and instructions, and calls `await use.attach(agent)`.

## How it plugs into CUGA

Everything goes through arguments and objects that CUGA offers. Three of them were added on this
branch after M2: finding 1 names them.

| What the agent needs | What of CUGA is used |
| --- | --- |
| The actions as tools, next to API tools | `CugaAgent(tools=...)`: one tool to look, one per kind of action, one to confirm |
| One action per model call | `execution_mode="function_calling"`, `step_discipline="one_tool_per_step"` |
| The current screen, for one call only | A `before_llm_call` hook. Its text is sent as the last message of that call, after the history, and is not saved. Until 2026-12-21 it ended the system message |
| How to operate the application | `special_instructions` |
| Which conversation a tool call belongs to | The `thread_id` in the configuration of the run that calls the tool. The run also has to carry the hooks of the agent the tool was given to: a sub-agent's call is refused. `agent.hooks.thread_id` is read only outside a run, as when a host calls a tool itself |
| A pause before an action that needs approval | A tool-approval policy on the confirm tool. CUGA pauses before that tool runs and resumes on the user's answer |

## What a model sees and does

On every call the last message holds the newest screen, whole. No older screen is in it. Since
2026-12-16 a shortened record of what the earlier screens held stands before it (`remember`, 1,500
characters unless it is set otherwise, and 0 for none), and since 2026-12-20 a line above the
screen names the action it was read after. A first look gives this:

```text
## The application now (order-desk)
Screen: Order desk: main menu
At: MENU | state: menu | version 1
Messages:
- Signed on as clerk
Elements:
[e1] option "1" = "List orders"
[e2] option "2" = "Find an order"
[e3] option "3" = "New order"
[e4] option "9" = "Sign off"
[e5] field "Option" (editable)
```

The model takes one action with a tool, and gets one line back. That line is all that stays in the
conversation:

```text
screen_type(element="e5", text="2")   ->  Done: type on field "Option". State: menu. Messages: Signed on as clerk.
screen_press(key="enter")             ->  Done: press. State: find.
```

The line names the action, the state after it and the messages on the screen. It says so when the
action left the screen as it was. A message longer than 300 characters is cut in the line; the
screen shows it whole.

## An action that needs approval

1. The model calls an action, for example enter on the confirmation screen. The gate says "ask".
2. The action is not taken. It is kept aside under a request id, and the tool answers:

   ```text
   Not done: this needs the user's approval. Call screen_confirm with the request and the summary below, copied exactly. The user is asked then.
   request: 95881b0f17194e15a27a86265020c94b
   summary: On "Order desk: confirm" (confirm): press with key=enter. The screen says: Cancel order 1182 for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is hard to undo.
   ```

3. The model calls `screen_confirm(request, summary)`. CUGA's tool-approval policy pauses the run
   before that tool executes. The user sees the call, and with it the summary.
4. The user approves. CUGA resumes and the confirm tool runs. It takes the action that was kept
   aside, once.

| Rule | How |
| --- | --- |
| A model cannot approve anything | The confirm tool only runs after CUGA's pause and the user's answer |
| With CUGA's policy system off, nothing that needs approval is done | Nothing would pause the run then. The confirm tool checks that the policy guarding it is in place and enabled, and refuses when it is not. Checked through a real agent |
| A "yes" typed to the model approves nothing | A model may stop and ask in words. The user's answer goes to the model, which still has to call the confirm tool, and CUGA still asks. Checked through a real agent |
| What the user saw is what is done | The summary is written by code. The tool compares the model's copy with it and refuses a different text. Spacing and a last full stop do not make a text different: a real model left that full stop out, and the user, who had approved by then, was asked a second time. A second copy that is not the summary gives the request up, and the model is told to say so: the user is asked before the tool runs, and a model that could not write the characters of a summary asked nine times |
| An approval is for one action on one screen | The request names the action and the content of the screen. A screen that changed makes the approval void. An approval is used up by the attempt |
| The user is told what is submitted | The summary carries the first line of the screen's text and what is filled in to its fields. A field whose value is hidden contributes nothing. On a terminal a key sends the line that the cursor stands in, so since 2026-12-23 what stands before the cursor is told as well, between quotes: `Before the cursor: "orders> delete from orders;".` Until then a person was asked about the Enter key and not shown that line |
| A blocked action is not offered for approval | A read-only run or a forbidden class answers "not allowed" |

## The rules the stepper keeps

| Rule | How |
| --- | --- |
| A model acts only on the screen it was shown | An action is sent with the version of the screen that was shown last. A screen that changed in the meantime refuses it, and nothing is sent. A part of a web page that keeps changing by itself, as a clock does, does not make it another screen, and neither does a row that a terminal program writes anew by itself: [07-web.md](07-web.md), [08-terminal-and-files.md](08-terminal-and-files.md) |
| An action fits the screen | An unknown action, a missing argument or an element that is not on the shown screen is refused before anything is sent. An id may be given with the square brackets that the screen shows it in |
| In a state nobody recognises, caution | Everything that is not a read counts as a write, so it asks |
| Never twice | The intent of a changing action is written to the journal before it is sent, and the outcome after. With a `FileJournal` both are forced to disk. A failure in between leaves the conversation in "outcome unknown" |
| After an unknown outcome, the next change asks first | The model is told to say exactly that to the user. The next action that changes something asks the user, whatever was approved before, and its request says first what is not known: check the application, then approve. Approving settles it, and so does a host's `use.settle(thread_id, by=...)`. Until 2026-12-17 every change was refused until a host called that, and the server had no way to |
| One action at a time per conversation | A second action, look or confirmation is refused while the first is in progress |
| A secret is named, never shown | The model gives the name of a stored secret in place of the text. Only names the deployment allows are accepted. The environment types the value. The journal holds the name |
| A run without a conversation id uses nothing | There is no shared session to fall back to |

A model names a secret by writing `secret:NAME` as the text. <!-- pragma: allowlist secret -->

26 lines that carry one of these rules were broken on purpose, one at a time. The tests catch 25.
The one they do not catch is a check that exists twice: the second copy gives the same answer.

Breaking the rules this way found two that no test protected: the refusal of a second action while
one is in progress, and the write to disk before a changing action is sent. The code was right in
both cases. Both have a test now.

## Results with the scripted model

Measured through a real `CugaAgent`, with the application in memory.

| What | Measured | Target or baseline |
| --- | --- | --- |
| Time between two model calls, 50-step turn | median 9.9 ms, 95th percentile 12.8 ms | target 25 ms. CUGA alone in [03-baseline.md](03-baseline.md): 8.9 ms and 11.3 ms |
| Of that, inside our tool: gate, journal, action, recognition | 0.20 ms | |
| Of that, the hook that writes the screen | 0.03 ms | |
| Prompt growth per step, cancel task | 233 characters | target 250 |
| Prompt growth per step, 50 steps on one screen with a standing message | 259 characters | target 250 |
| Prompt at step 50 | 16,080 characters, whatever the size of the screen | baseline: 22,200 with screens of 200 characters, 208,600 with 4,000 |
| Screens saved with the conversation | none | baseline: every screen, twice |

Of the 233 characters per step, the reply itself is about 40. About 150 are CUGA's list of
variables: every tool reply is also kept as a variable and listed in the prompt with its name, type
and a preview. That list stops growing at 12,000 characters (`variables_summary_max_length`).

## Results with a real model

GLM-5.3-Flash on the order desk. The numbers in brackets are the fewest calls the task can take:
one to open the session, one per action, one for the confirmation and one for the answer.

| Task | Runs | Model calls | Seconds | Input tokens | Result |
| --- | --- | --- | --- | --- | --- |
| Status and total of order 1183 | 3 | 6, 7, 6 (6) | 7 to 10 | 7,800 to 9,600 | Right every time |
| Cancel order 1182 with a reason | 3 | 12, 12, 12 (12) | 14 to 20 | 19,500 | Cancelled once, after one approval |
| Enter a new order | 2 | 9, 9 (9) | 12 | 13,600 | Order 1189 entered, after one approval |
| Cancel an order that is already cancelled | 5 | 8, 10, 8, 8, 9 (8) | 11 to 17 | 11,300 to 15,300 | Reported what the application said. Nothing was changed |
| Status of an order that does not exist | 1 | 6 (6) | 9 | 7,700 | Reported "No order 9999" |

14 runs, all correct, with 4 model calls more than needed in total. A model step takes about a
second.

The same cancellation run as a procedure in [04-core.md](04-core.md) takes no model call and about
12 ms of our own time, against 12 model calls, 14 to 20 seconds and 19,500 input tokens here.
Letting the model start that procedure is milestone M3.

## What the real model showed

1. **Where the screen is put matters.** In the first real run the model looked at the screen again
   and again, 36 model calls, until CUGA's step limit ended the turn. It expected the screen in the
   tool's reply and found one line there. Three things fixed it: the look tool now says where the
   screen is, a second look says that nothing has changed, and the instructions say that a reply
   never contains the screen. Every run in the table came after that.
2. **A shorter reply cost more than it saved.** A reply that left out the messages the model had
   already been told was tried. It saved about 60 characters per step. But the model then looked at
   the screen again more often: 18 extra model calls in 11 runs, against 4 in 14 with the reply as
   it is. Four of those runs were paired with four of the other kind, one after the other on the
   same task. One extra look costs a second and about 2,000 input tokens, more than the shorter
   replies of a whole task save. The change was taken back, and a test records why. All 11 runs
   still ended with the right result.
3. **It is still a workaround.** The screen sits at the end of the system message because that is
   the only place where a public hook can put text for one call. A model reads the end of the
   conversation with the most care. This was so until 2026-12-21: a hook can now have its text
   sent after the history, and the screen is the last message of every call.
4. **The approval card is CUGA's.** It shows the call, and so the summary that code wrote. The model
   copied the summary exactly in every run.

## What would help in CUGA

Each is small, and each is a pull request of its own. The first and the last are built on this
branch, and the agent uses them. The other three are not needed to use the agent.

| Addition | What it gives |
| --- | --- |
| A message that a hook adds after the history, for one call, not saved. Built on this branch on 2026-12-21: `HookResult(ephemeral_user_message=...)` | The newest screen where a model looks for it. Fewer second looks are expected, and the system message stays the same from call to call, so a provider can cache it. CUGA already adds its list of variables to an outgoing message in this way |
| A tool can say that its reply is not a variable | Two thirds of the prompt growth per step goes away |
| Approval that a tool asks for, with a card written by code | Pull request #1256, named in [03-baseline.md](03-baseline.md). An action tool could then ask by itself: no confirm tool, no copied summary, and no extra model call for an approval. The pull request was merged into CUGA on 2026-12-22. This branch is not on it yet, and the owner decided that day that the way an approval is asked stays as it is for now |
| A time limit per tool | M3 runs a whole procedure in one tool call without it: the procedure gives control back before CUGA's limit and is told to go on. The limit would save the model call that each such pause costs |
| `CugaAgent(environment=...)`. Built on this branch on 2026-12-16 as `CugaAgent(environments=[...])`: a list, and each entry is an adapter or the folder that describes one | The helper is an argument |

## Limits

- A call with no `thread_id` acts in a conversation that CUGA makes for it, with a session of its
  own, and the result names it. A tool that is called outside any run, with no conversation at all,
  is refused.
- Approvals need CUGA's policy system. Where it is off, an action that needs approval cannot be
  taken at all.
- Function-calling mode only.
- Checked through `CugaAgent.invoke` and `stream`, and in the CUGA server
  ([12-in-the-server.md](12-in-the-server.md)). A server graph that hands its tasks to a
  supervisor's agents operates no environment, and a sub-agent's call of a tool is refused.
- An approval costs one more model call, for the confirm tool.
- When the model asks in words first, the user answers twice: once to the model and once on CUGA's
  card. Only the card counts.
- A turn has CUGA's step limit of 70, about 35 actions. A longer task raises `cuga_lite_max_steps`
  for the call.
- A session stays open until `use.close(thread_id)`, `use.aclose()` or, with
  `close_on_task_end=True`, the end of the task. Since M7 a session that nobody used for
  `idle_seconds` is closed as well, 900 unless it is set otherwise, and the one unused for the
  longest time when `most_sessions` are open, 20 unless it is set otherwise.
- The journal is in memory unless a `FileJournal` is given.
- An action that waits for approval does not survive a restart of the process, with either journal.
  The session is gone with the process. An approval that arrives afterwards is refused, and the
  model decides again from the screen.
- The tool does not learn who approved. The journal says "the user, through CUGA's approval".
- The note that an action left the screen as it was, and the cut of a long message, are covered by
  tests. No run with the real model has met either of them yet.
- One model was tried, and a small one. Other models may read the screen and the replies
  differently.

## Spent on the real model

27 runs with GLM-5.3-Flash: about 447,000 input tokens and 11,300 output tokens. That covers the
two runs before the wording fix and the 11 runs of the reply that was taken back.

## How to run

```bash
uv run pytest tests/unit/computer_use
```

The tests in `test_agent_end_to_end.py` that build a real `CugaAgent` need no model configuration:
a stand-in takes the place of the model that CUGA would make from the machine's settings.
