# Computer-use agent: both ways in one run (milestone M3)

Status: built 2026-12-16 on CUGA v0.4.7 (`5c461f97`). M3's exit condition is met: the same task
succeeds three ways (the model takes every step, a procedure takes them, a procedure meets a
surprise), and model calls and seconds are reported for each. Nothing in CUGA's shared code was
changed. Every way was also run with a real model.

## Findings

1. A model starts a procedure with one tool call, and code takes the steps. With a real model the
   cancellation took 3 model calls and 5 to 6 seconds. When the model takes every step it takes 12
   to 13 calls and 14 to 17 seconds. Input tokens fell from about 20,000 to about 5,000.
2. One approval covers the procedure. The user is asked when the procedure reaches its first step
   that changes something, and sees the screen it is about to send. When to ask is a setting: at
   that step, before anything is opened, at every change, or never.
3. A surprise is handed to the model and taken back. A notice came up in the middle of the
   procedure. The procedure stopped and said where and why, the model took the notice away with the
   ordinary tools, and the procedure went on from where it stood. The real model did this with the
   fewest possible calls in 7 runs out of 7.
4. The approval of a procedure covers the steps of that procedure and nothing the model does
   itself. On a screen nobody described, even the key that takes a notice away asks the user.
   And once a model has acted in the middle of a procedure, the procedure's next change is put
   before the user again, with its screen. The first version did not do that, and a model could
   point an approved procedure at another record. That hole is closed.
5. An outcome that is not known now holds for the whole conversation. Neither a model nor a
   procedure changes anything until a person has settled it. Two gaps in this rule were found and
   closed while building. Since 2026-12-17 the person settles it by approving the next change,
   which says first what is not known.
6. A check with the real model found a fault in the wording of M2, and it is fixed. On a list with
   pages the model turned pages back and forth until its step limit, 2 runs out of 2. After two
   replies were reworded it answered in 6 runs out of 6.
7. CUGA's time limit for one tool call needs no change for this. A procedure gives control back
   between two steps before the limit, and the model tells it to go on.

## What exists

| Where | What |
| --- | --- |
| `src/cuga/backend/computer_use/runner.py`, new | Starts a procedure that somebody else chose, goes on with one that stopped, passes on a person's approval, and says in a line or two how it went. It keeps the two ways of taking a step consistent in one conversation. No model and no CUGA |
| `executor.py`, changed | A call may be given a time, and gives control back between two steps. A run that a dead process left in the middle of a change cannot be ended quietly. After an action that failed half-way the session holds the screen as it is now. The approval of a procedure is asked when the deployment says, and again after somebody else acted in the middle of the run |
| `gate.py`, changed | `GateRules(procedure_approval=...)`: when a person is asked about a procedure |
| `stepper.py`, changed | The unknown outcome is kept for the conversation, whichever way the action was taken. Once per conversation and process it looks for an action that an earlier process never closed. Two replies are reworded |
| `adapter.py`, changed | `ComputerUse(procedures=...)`: one tool for each procedure and one that goes on. The confirm tool also serves a procedure's approval |
| `procedure.py`, changed | A check that fails says the value it found |
| `testing/order_desk.py`, changed | A notice that can cover any screen, at a chosen moment |
| `tests/unit/computer_use/` | 121 more tests, 355 in all. 17 of them run a real `CugaAgent` with a scripted model |

## How to use it

```python
from cuga.backend.computer_use.adapter import ComputerUse

use = ComputerUse(environment=make_environment, profile=profile, procedures=procedures)
agent = await use.create_agent(model=model, tools=api_tools)

result = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id="conversation-1")
if use.pending("conversation-1"):                       # the procedure waits for the user's approval
    result = await agent.invoke(None, thread_id="conversation-1", action_response=approval)

use.values("conversation-1")                            # {"refund": "147.00", "status": "cancelled"}
```

A procedure is the data of [04-core.md](04-core.md): parameters, steps, checks, the values to keep
and the classes of effect it may cause. Nobody writes a tool for it.

## What a model sees and does

Each procedure is a tool of its own, made from its definition. Its parameters are the tool's
arguments, with their types, descriptions and choices:

```text
screen_run_cancel_order(order, reason)
    Cancel one open order and report the refund. A procedure: code takes every step in this one
    call and returns the values it read.
screen_continue()
    Go on with the procedure that stopped or paused, from where it stands.
```

Two lines are added to the instructions when procedures are offered. They say that a procedure
is to be used when the task is what it does, and what to do when one stops.

The model calls the tool once and gets one line back:

```text
screen_run_order_status(order="1183")
  ->  Done: order-status, 5 actions by code. Values: status=open, total=129.00. State: menu.
```

A procedure opens the session itself, so no look is needed first. Afterwards the newest screen is
the last message of the next call, as after any action, and none of the screens the procedure
passed through is in the conversation.

## A procedure that needs approval

1. The model calls the procedure. Its parameters are checked, the session is opened and code takes
   the steps that change nothing: it finds the order, opens it and fills in the confirmation.
2. At the first step that changes something the procedure stops. The tool answers that approval
   is needed, with a request and a summary that code wrote. The summary says what the screen holds:

   ```text
   Not done: this needs the user's approval. Call screen_confirm with the request and the summary below, copied exactly. The user is asked then.
   request: 6cfbf7d100f54427ae14f6d88e2b2387
   summary: Run cancel-order (order=1182, reason=the customer asked) on order-desk. Its step confirm comes next: press, in state confirm. The screen says: Cancel order 1182 for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is hard to undo.
   ```

3. The model calls `screen_confirm`. CUGA pauses, as it does for a single action in
   [05-model-steps.md](05-model-steps.md), and the user sees the summary.
4. The user approves. That step is taken, on that screen only, and the approval then covers the
   rest of the procedure. The reply is `Done: cancel-order, 10 actions by code. Values:
   refund=147.00, status=cancelled. State: menu.`

A procedure that stops before its first change asks nobody. For an order that is already
cancelled the procedure stops at its check of the status, and the user is not asked at all.

When a person is asked is a setting of the deployment, `GateRules(procedure_approval=...)`:

| Value | When the person is asked | What one approval covers |
| --- | --- | --- |
| `at_first_change`, the default | When the first step that changes something is reached, with the screen it is about to send | That step on that screen, and then the rest of the procedure |
| `at_start` | Before anything is opened, with the procedure and its parameters | The whole procedure. A denied procedure never touches the application |
| `at_every_change` | At every step that changes something, with its screen | That one step |
| `never` | Not at all: the deployment vouches for its procedures | Nothing to cover. A model's own actions still ask |

Whatever the setting, the classes of effect that the deployment calls free never ask, and the ones
it forbids are never offered.

| Rule | How |
| --- | --- |
| One approval covers the procedure | The grant names the procedure, its parameters, the environment and the classes of effect it asked for. It holds for 15 minutes by default |
| What the user saw is what is done | An approval given at a step is for the screen it was asked on. A screen that changed in the meantime makes it void, and the user is asked again with the new one |
| The approval does not cover what a model does | A model's action is decided on its own, with no procedure grant in sight. One that changes something asks for itself |
| After a model acted in the middle, the next change asks again | See the next section. This holds for every setting, `never` included |
| A procedure does only what it declares | A step whose class of effect the procedure does not list is blocked, not offered for approval. This is M1's rule, and it bounds what one approval can lead to |
| An approval that ran out covers nothing | A later step that changes something asks again at that step |
| A newer request replaces the one before it | An approval that a new request overtook cannot be used later, also when the old screen comes back |
| A blocked procedure is not offered for approval | A read-only deployment answers "not allowed" before anything is opened |
| With CUGA's policy system off, nothing that needs approval runs | The confirm tool checks that the policy guarding it is in place, for a procedure as for a single action. The procedure is then denied and changes nothing |

## A procedure that stops, and the model that puts it right

A procedure stops when the application is not where a step expects it. It never guesses. The reply
says the step, the reason and where the application stands:

```text
Stopped at step open-order of cancel-order, after 4 actions by code: after step open-order the
state order was expected; the application shows no known state. State: not recognised, at "Order
desk: notice". Put the application right with the other tools, then call screen_continue. If that
cannot be done, tell the user where it stopped.
```

The model sees the screen the procedure stopped at, takes one action at a time with the ordinary
tools, and calls `screen_continue`. The procedure reads the screen again and goes on with the
step it stood at. A step that had already acted is not taken again: its result is checked again
on the screen as it is now.

A stop may also be the whole outcome: an order that is not there cannot be put right. When the
screen that the procedure stopped on holds a message of the application, the reply says so before
it says how to go on:

```text
Stopped at step open-order of cancel-order, after 4 actions by code: after step open-order the
state order was expected; the application shows find. State: find. Messages: No order 1199. When
that message says why this cannot be done, it is the outcome: tell the user what it says, and try
nothing else for it. Otherwise put the application right with the other tools, then call
screen_continue. If that cannot be done, tell the user where it stopped.
```

Told only to put the application right, a real model looked such an order up a second time and
tidied up after itself: three to five model calls more, in nearly every run.

| What happened | What the model is told to do |
| --- | --- |
| The application is in another state, a target is missing, or a check failed | Put the application right, then go on. With a message of the application on the screen: when the message says why it cannot be done, tell the user what it says |
| The application is still working | Wait with the look tool, then go on |
| The screen kept changing before a step could act | Go on |
| A step that changes nothing was cut short | Go on. The screen shows whether it happened |
| The time for one call was used up | Go on. Nothing is wrong |
| The session was lost before anything was done, or at a step marked as safe to take up again | Go on. A new session is opened |
| The session was lost anywhere else | Nothing can go on. The run is ended, and the model is told to look at the application before it starts anything again. A session that is lost after a step that changes something was sent, and before its result was seen, ends as the next row says |
| It is not known whether a change took effect | Tell the user that it is not known, and neither that it failed nor that it was done: the application may still be making it, so what it shows afterwards does not settle it. The reply names the procedure with its values. The next change asks the user, who is told first to check the application |

Four more rules of the hand-over:

- After the model acted, the procedure's next step that changes something is put before the user
  again, with its screen, whatever was agreed before. What the user agreed to was the procedure
  as code takes it, and from here it goes on from a screen that the model arranged. The summary
  begins: "The application was acted on in the middle of this procedure, so it asks again before
  it changes anything." Steps that change nothing go on without asking. A procedure that only
  paused, or that the application itself brought back, keeps what was agreed. Under
  `at_every_change` nothing was agreed for more than one step: the step asks as every change does
  there, with its screen and without that first sentence.
- Starting the same procedure again with the same parameters goes on with the run that stopped.
  A model that calls the procedure tool instead of the continue tool loses nothing.
- Starting another procedure ends the run that had stopped. The reply says so first.
- A procedure starts where its first step expects the application to be. Started anywhere else,
  it stops at its first step and the model brings the application there.

## When it is not known whether a change took effect

The rule of [04-core.md](04-core.md) and [05-model-steps.md](05-model-steps.md) is now one rule for
the conversation.

| Rule | How |
| --- | --- |
| After an unknown outcome neither way changes anything unasked | A procedure whose step ended unknown marks the conversation. From then on every change asks first, a model's action or a procedure's step, whatever was approved or allowed before, and the request says first what is not known. An approval given before that is not enough: the change asks again. A forbidden action stays forbidden. Reading goes on, by single actions and by procedures up to their first change |
| A person settles it for both ways | By approving a request that said first what is not known, or by a host's `use.settle(thread_id, by=...)`. A request that told of something else settles nothing. The run that ended unknown stays ended. A new one can start |
| A cancelled tool call is no way around it | When CUGA cancels a tool call in the middle of a change, the conversation is marked before the cancellation goes on |
| A dead process is no way around it | The journal on disk shows an action that was started and never closed. The next process finds it on the conversation's first use, whichever call comes first, says it first, and sends nothing |
| A half-done run cannot be ended quietly | Ending a run so that another can start first closes what a dead process left. A change that was cut ends the run as "outcome unknown", not as abandoned |
| Whoever goes on sees the screen as it is now | After an action that failed half-way the screen is read once more before the run stops |
| What is not known is named so that a person can check it | The procedure with the values it was started with, and the step whose result was never seen: "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of its step confirm was never seen". The model is told it, and so is the person who is asked next |

Two of these were gaps before M3. Ending a run that a dead process had left in the middle of a
change ended it as abandoned, with nothing said. And after a restart a model could repeat a change
of its own that the dead process had cut: the journal showed it, and nothing read the journal.
Both needed a journal on disk and a process that died at the wrong moment. Both have tests now.

## A hole that was found after the first version

The first version of this milestone let a model point an approved procedure at another record.
It was found by reasoning about what an approval covers, then reproduced, then closed.

1. The user approved `cancel-order` for order 1182.
2. The procedure stopped at a notice, before it had typed the reason.
3. The model took the notice away, went back to the menu, found order 1180 and opened its
   confirmation screen. Every one of these actions needs no approval: keys that only move between
   screens, and typing.
4. The model told the procedure to go on. The procedure found the state it expected, typed the
   reason and pressed enter under the approval it had. Order 1180 was cancelled. The check after
   the step failed, too late.

A model does not do this by itself. A text on a screen could lead it there, and the agent must
not depend on the model's judgement for what gets changed.

Now a session remembers who acted last. A run that comes back and finds that somebody else acted
asks again before its next change, and the user sees "Cancel order 1180 for Noa Peretz?". The
same sequence is a test for each setting under which an approval stands, `at_start`,
`at_first_change` and `never`: nothing is cancelled, and the user is shown the record the step
would act on.

## Breaking the rules on purpose

38 lines that carry one of the rules of the first version were broken, one at a time, and the
tests were run each time. They caught 36. The two they missed were real gaps in the tests, both
for cases that only a host that uses the executor directly can reach: an action in progress that a
first look back could take for one a dead process left, and a run that waits where no new session
can take over. Both have a test now, and all 38 are caught.

The same was done for the 17 lines that carry the approval rules above. The tests caught 16. The
one they missed has a test now.

The first run of this check found something else. With one rule broken, two of the new tests did
not fail: they looped for ever. Their loops have an end now, so a broken rule fails them.

Breaking lines does not find a rule that is missing. The hole above was such a rule, and no test
could fail for it.

## The time one call may take

CUGA cancels a tool call that runs longer than its limit for one block, 30 seconds by default. A
cancelled action that changes something would leave its outcome unknown. So a procedure stops by
itself before the limit:

- Control goes back only between two steps. A step that has started is finished and checked first.
- A call always takes at least one step, so a short time still makes progress.
- The time is CUGA's limit less room for the step in progress: 20 seconds with the default limits.
  `ComputerUse(procedure_seconds=...)` sets another.
- The reply is `Paused before step type-number of cancel-order, after 2 actions by code: the time
  for one call was used up. Nothing is wrong. Call screen_continue to go on.`

No run with the real model has met this yet: the order desk answers in microseconds. It is covered
by tests with a clock that the test moves.

## Results with the scripted model

The same cancellation through a real `CugaAgent`, with the application in memory. The time is
CUGA's loop and our code, with no model and no real application in it.

| Way | Model calls | Approvals | Whole task | Inside the procedure calls |
| --- | --- | --- | --- | --- |
| The model takes every step | 12 | 1 | 165 ms | |
| A procedure | 3 | 1 | 85 ms | 2.5 ms for ten steps |
| A procedure, and a notice the profile describes | 5 | 1 | 106 ms | 3.0 ms |
| A procedure, and a notice nobody described | 6 | 2 | 126 ms | 3.5 ms |
| A procedure that only reads (order status) | 2 | 0 | | |
| A procedure where the deployment vouches for its procedures (`never`) | 2 | 0 | | |

A step taken by code costs about 0.2 ms here, with the journal in memory. The target in the plan
is 5 ms.

## Results with a real model

GLM-5.3-Flash on the order desk. The numbers in brackets are the fewest calls the way can take.

These runs were made with the first version, where the user was asked before anything was opened
(now the setting `at_start`). With the scripted model the default of today, `at_first_change`,
takes the same number of model calls and approvals in every row but one: for an order that is
already cancelled the user is no longer asked.

The default was run with the real model later the same day, when the model service answered again:
9 runs on the text screens.

| What | Runs | Model calls | Approvals | Result |
| --- | --- | --- | --- | --- |
| The cancellation, a procedure | 3 | 3, 3, 3 | 1 each | Cancelled once. 7 to 8 seconds |
| An order that is already cancelled | 3 | 2, 2, 2 | none | The procedure stopped at its own check, and the user was not asked. With `at_start` the user had approved it first, 3 runs of 3 |
| A procedure, and a notice nobody described | 2 | 6, 6 | 2 each | Cancelled once |
| The model takes every step | 1 | 12 | 1 | Cancelled once |

The cancellation, three ways. The first two ways were run in turn, one after the other, three
times:

| Way | Runs | Model calls | Seconds | Input tokens | Result |
| --- | --- | --- | --- | --- | --- |
| The model takes every step | 3 | 12, 13, 13 (12) | 14 to 17 | 19,600 to 21,800 | Cancelled once, after one approval |
| A procedure | 3 | 3, 3, 3 (3) | 5 to 6 | 5,000 | Cancelled once, after one approval |
| A procedure, and a notice the profile describes | 3 | 5, 5, 5 (5) | 8 to 11 | 9,500 | Cancelled once, after one approval |
| A procedure, and a notice nobody described | 4 | 6, 6, 6, 6 (6) | 8 to 14 | 12,700 | Cancelled once, after two approvals |

Other tasks, with procedures offered. The last column is the same task in
[05-model-steps.md](05-model-steps.md), where the model takes every step:

| Task | Runs | Model calls | Seconds | Input tokens | Result | Before |
| --- | --- | --- | --- | --- | --- | --- |
| Status and total of order 1183 | 3 | 2, 2, 2 (2) | 3 to 5 | 2,900 | Right every time | 6 to 7 calls, 7,800 to 9,600 tokens |
| Enter a new order | 2 | 3, 3 (3) | 5 to 6 | 4,950 | Order 1189 entered once, after one approval | 9 calls, 13,600 tokens |
| Cancel an order that is already cancelled | 3 | 3, 3, 3 (3) | 9 to 34 | 5,100 | The procedure stopped at its own check. The model said that the order is already cancelled. Nothing was changed | 8 to 10 calls |
| Status of an order that does not exist | 2 | 2, 2 (2) | 4 to 8 | 2,950 | Reported "No order 9999" | 6 calls |
| Totals of two orders and their sum | 1 | 3 (3) | 7 | 4,800 | Right. Without procedures: 11 calls, 17,000 tokens, also right | |
| The second page of the order list. No procedure fits | 3 | 7, 6, 7 (5) | 10 to 14 | 10,500 to 12,700 | Right every time, after the rewording below | |

In every run where a procedure fitted the task, the model's first call was that procedure: 21 runs
out of 21.

## What the real model showed

1. **It reaches for the procedure.** Nothing in the task named a tool. The two added lines of
   instructions and the tools' descriptions were enough for this model.
2. **A reply has to say that the screen changed when the state's name does not.** Every page of
   the order list is the state `orders`. After the key that turns the page the reply was `Done:
   press. State: orders.`, and a look answered `Nothing has changed`, meaning nothing since the
   screen that was shown. The model read both as "the key did nothing" and turned pages back and
   forth until its step limit: 36 model calls and 117,600 input tokens in one run, with no answer.
   It happened in 2 runs out of 2 with procedures offered. The same task without procedures had
   passed once, by a luckier path. Two replies were reworded. An action that changes the content
   and not the state now says `The screen now says: "Page 2 of 3"`, and a look at a screen that was
   already shown says `Already shown`. After that the task passed in 6 runs out of 6, three with
   procedures offered and three without, taken in turn. The tasks of M2 were run again with the new
   wording and took 6, 6, 12, 10 and 6 calls, as before.
3. **An approval that is asked first can come before a fact that makes it pointless.** For an
   order that is already cancelled the user was asked to approve the cancellation, agreed, and the
   procedure then stopped at its check of the status. Nothing wrong was done, and the user was
   asked for nothing, in 3 runs out of 3. This is why the default became to ask when the first
   changing step is reached: the user is then shown the real record, and is not asked at all when
   the procedure stops before that.
4. **A failed check should say what it found.** The first reply was `field "Status" does not hold
   the expected value`. It is now `field "Status" holds "cancelled", which is not the expected
   value`, so the fact stays in the conversation.
5. **One failed run can cost as much as twenty good ones.** Runs that probe a new wording now carry
   a lower step limit.

## Decisions taken while building

The plan had left these open.

- **One tool for each procedure, not one tool for all.** A model fills in typed arguments better
  than a free-form object, and CUGA's handling of many tools then applies to many procedures.
- **One tool to go on, and none to give up.** A model that gives up answers the user. The run
  that waits is ended when another procedure starts.
- **When a person is asked is a setting, and the default is the first change.** The first
  version asked before anything was opened, as M1 built it. The owner asked for the approval of a
  procedure to be optional and configurable, and the runs with the real model had shown what
  asking first costs.
- **A model's action is never inside a procedure's grant.** The plan said the model may put the
  application right "inside the grant". Built as: it may do what needs no approval, and anything
  else asks for itself. A grant names classes of effect, not records, so it must not reach what a
  model chooses.
- **After a model acted in the middle, the procedure asks again before it changes anything.** No
  check of the screen by code can tell which record a model has walked to in every application.
  A person who sees the screen can.
- **Values belong to the run that read them.** `use.values(thread_id)` gives those of the newest
  run. A first version kept one set for the conversation, and the total of one order then stood
  next to the status of another.
- **A name instead of a value in a tool argument is not built.** CUGA's function-calling mode
  passes arguments as plain values, so it would be a rule of our own tools only, and no task so
  far needs it: the values are short and come back in the reply. It is an open decision.
- **A run that lost its session where no new session can take over is ended at once.** Leaving it
  waiting would let the model try to go on for ever.
- **Procedures are checked when the adapter is built.** One that names a state the profile does
  not have, or an action the environment does not offer, is refused then, not at its first use.

## What would help in CUGA

The first two and the last are in [05-model-steps.md](05-model-steps.md) with their reasons. The
first two are proposed in issue #1286. The first and the last are built on this branch since, and
the agent uses them. The other three are not needed to use the agent.

| Addition | What it gives, as measured so far |
| --- | --- |
| A message that a hook adds after the history, for one call, not saved. Built on this branch on 2026-12-21: `HookResult(ephemeral_user_message=...)` | The newest screen where a model looks for it |
| A tool can say that its reply is not a variable | Two thirds of the prompt growth per step goes away |
| Approval that a tool asks for, with a card written by code (pull request #1256) | No confirm tool and no copied summary. One model call less for every approval: the cancellation by procedure would take 2 calls, not 3. The pull request was merged into CUGA on 2026-12-22. This branch is not on it yet, and the owner decided that day that the way an approval is asked stays as it is for now |
| A time limit per tool | No longer needed to run a procedure. It would save the model call that each pause costs when a procedure is long |
| `CugaAgent(environment=..., procedures=...)`. Built on this branch on 2026-12-16 as `CugaAgent(environments=[...])`. It has no argument for procedures: they come with the adapter, or with the folder that describes the environment | The helper is an argument |

## Limits

- A procedure starts from the state its first step expects, on the order desk the menu. Code
  does not bring the application there.
- A screen the profile describes still costs two model calls when it comes up in the middle of a
  procedure, one to leave it and one to go on. Leaving known screens by code is not built.
- With the setting `at_start`, an approval can be given for a procedure that then stops at its own
  check.
- After a model acted in the middle of a procedure, its next change costs an approval more. A
  screen that code could check is not told apart from one it could not.
- Who acted last is kept in memory with the session. After a restart of the process the session
  is gone, and a run goes on only from a step marked as safe to take up again.
- One run per conversation at a time.
- A long procedure costs one model call for every pause.
- A run that waits survives a restart of the process only with a `FileJournal`, and CUGA's paused
  conversation only with a checkpoint that is kept on disk. Checked since M7: with both, the pause
  and the request are there after a restart. The step that waited cannot be taken up in a new
  session, so the run is ended when the user agrees, and the procedure is started again and asks
  again: nothing is done twice ([12-in-the-server.md](12-in-the-server.md)).
- A name instead of a value in a tool argument is not built.
- Procedures and profiles are given as objects here. M5 reads them from files:
  [08-terminal-and-files.md](08-terminal-and-files.md).
- Checked through `CugaAgent.invoke`, and in the CUGA server through its graph and its stream route
  ([12-in-the-server.md](12-in-the-server.md)). `CugaAgent.stream` is checked with steps that a
  model takes, and not with a procedure. A server graph that hands its tasks to a supervisor's
  agents operates no environment.
- One model was tried, and a small one.
- The pause for time, the lost session and the unknown outcome of a procedure are covered by
  tests. No run with the real model has met them.

## Spent on the real model

39 runs with GLM-5.3-Flash: about 505,000 input tokens and 25,800 output tokens. That covers the
two runs that failed at the step limit, 153,400 input tokens between them, and the 12 runs that
checked the new wording.

The 9 runs with the default approval setting: 69,700 input tokens and 5,000 output tokens.

## How to run

```bash
uv run pytest tests/unit/computer_use
```
