# Computer-use agent: plan and design choices

Status: proposed 2026-12-15, for discussion. Only the section "Agreed" is decided. Written against
CUGA v0.4.7 (`5c461f97`). Milestones M0 to M7 are done, M7 without the lock across replicas. Their
results are in [03-baseline.md](03-baseline.md), [04-core.md](04-core.md),
[05-model-steps.md](05-model-steps.md), [06-procedures.md](06-procedures.md),
[07-web.md](07-web.md), [08-terminal-and-files.md](08-terminal-and-files.md),
[09-strength.md](09-strength.md) and [12-in-the-server.md](12-in-the-server.md), and are used
below. What was left after them, and the plan for it, is in [15-finishing.md](15-finishing.md).

## Goal

A strong computer-use agent for CUGA that is configured, not rewritten, for each setting: its tools,
its environment and its rules. The first two kinds of environment are the web and legacy systems:
applications that have no API and are operated through their own screens.

"Strong" means four things, and each one is measured:

- It finishes the task. Code decides whether it did, not the model.
- It is fast and cheap: few model calls and few seconds per task.
- It never changes something it was not allowed to change, and never changes it twice.
- One core serves every environment. A new environment is a driver plus configuration; a new
  procedure is a data file.

## Agreed

1. One agent with two ways of taking a step. Code takes a step it knows. The model takes a step when
   code does not know what to do.
2. One environment contract for both ways.
3. One gate before every action that changes something.
4. From outside it is a normal CUGA agent: same SDK, policies and approvals.
5. Legacy systems are developed and tested against a small text-screen application written for this
   project.
6. Every environment provides five things: its actions, each marked as changing something or not;
   the current state with a version number; a signal that the state has stopped changing; a way to
   recognise known states; open and close.
7. The agent is a set of tools on the normal CUGA agent, with a library behind them. No new node and
   no sub-agent (choice C1).
8. Runs with a real model are allowed, with one low-cost model only.
9. The three defects of [03-baseline.md](03-baseline.md) are not fixed as part of this work for now.
   The agent does not depend on them.
10. The adapter starts as a helper that hands `CugaAgent` its tools, its hook and its instructions,
    with no change in CUGA's shared code. The `environments=` argument was added in M7.
11. The package is named `computer_use`.
12. A model starts a known procedure with one tool call, and one approval covers the whole
    procedure.

## The shape

Four pieces. Each knows as little as possible about the others.

| Piece | What it owns | What it knows about |
| --- | --- | --- |
| Environment, one per kind (web, text screen, a third party's kind) | The session, the actions, the observation with its version, the stable signal | Its own kind of application. Nothing about models or CUGA |
| Profile, data, one per application | The known states, the effect rules, what to mask, the procedures | One application |
| Runtime, one core package | The step executor, the recogniser, the gate, the run record, the history | The environment contract only. No model and no graph |
| CUGA adapter | The runtime offered through `CugaAgent`: actions as tools, approvals, policies, tracing | CUGA |

One step, whichever way it is taken:

```mermaid
flowchart TD
    O[Observation with version n] --> R{Known state and a known next step?}
    R -->|yes, code step| A[Action from the procedure or plan]
    R -->|no, model step| M[Model chooses one action]
    M --> A
    A --> C{Changes something?}
    C -->|no| X[Act]
    C -->|yes| G{Gate, checked against version n}
    G -->|allow| X
    G -->|ask| H[Pause for the user]
    G -->|block| S[Stop with a reason]
    H -->|approved| X
    X --> W[Wait until stable]
    W --> K{Is this the expected state?}
    K -->|yes, or nothing was expected| O
    K -->|no| M
```

The two ways differ only in who chooses the action. Everything after the choice is the same code.

## How it connects to CUGA

It is neither a sub-agent nor a new node. It is a set of tools on the normal CUGA agent, with a
library behind them. This is the recommendation of choice C1.

CUGA's loop today has three nodes: `prepare`, `call_model` and `sandbox`. The model chooses a tool
call and the `sandbox` node runs it. The loop stays as it is. Four things are added:

- the environment's actions as tools, next to the agent's API tools, with one tool that opens the
  session and one that takes an action the user approved;
- a hook that shows the model the newest screen, for one call;
- one tool for each procedure, and one that goes on with a procedure that stopped;
- the core package, which those tools call.

```text
CugaAgent, graph unchanged     prepare -> call_model <-> sandbox
                                                            |  runs one tool call
                                                            v
core package, a library        gate -> act -> wait until stable -> recognise
                                                            |
                                                            v
environment session            a browser page, or a text screen
```

- A model step. The model calls one action tool. The `sandbox` node runs it. The core checks the
  gate, acts, waits until stable and returns one line that says what happened. The new screen is
  not in that reply: the hook puts the newest screen into the next model call, and no screen is
  stored in the conversation. Built in M2: [05-model-steps.md](05-model-steps.md).
- Code steps. The model calls the procedure tool once. Inside that one tool call the core takes many
  steps without the model. It returns when the procedure ends, when it meets an unknown state, or
  when it needs an approval. Built in M3: [06-procedures.md](06-procedures.md).

Why not a sub-agent: a sub-agent is a second agent with its own conversation. Values would pass
between the two as text, and an approval pause inside a sub-agent does not reach the user through
its parent today. The finished agent can still be given to a supervisor as a sub-agent; that is a
way to use it, not the way it is built.

Why not a new node: every CUGA agent shares the three-node loop, so a fourth node changes it for all
of them. A tool call can do the same work.

What CUGA itself needs, as M0 found it on v0.4.7:

1. Nothing to start. A tool finds its conversation through the hook registry
   (`agent.hooks.thread_id`), the current screen reaches the model through the `before_llm_call`
   hook, and a pause uses a tool-approval policy by tool name. Since 2026-12-17 a tool reads the
   conversation from the run that calls it, which also carries the agent's hooks: a run of another
   agent, such as a sub-agent that the agent started, is refused.
2. Later, a time limit per tool. One block may run for 30 seconds today, and at the limit the tool
   call is cancelled. CUGA already has a longer limit for supervisor delegation, 300 seconds. Until
   the per-tool limit exists, the procedure tool returns before the limit and is called again. M3
   is built this way, so the limit is no longer needed to run a procedure. Each such return costs
   one model call.
3. Later, approval that depends on the state. Pull request #1256 lets a tool pause the run and
   continue with the host's result. The gate was to use it once it is merged, instead of a
   mechanism of its own. It was merged into CUGA on 2026-12-22, and this branch is not on it yet.
   The owner decided that day that the way an approval is asked stays as it is for now: a confirm
   tool that a tool-approval policy guards, as since M2.
4. Later, found in M2: a message that a hook adds after the history, for one call. The screen was
   at the end of the system message, and a small model looks for it at the end of the
   conversation. Built on this branch on 2026-12-21: the screen is the last message of every call.
5. Later, found in M2: a tool can say that its reply is not a variable. CUGA lists every tool reply
   as a variable in the prompt, and that list is two thirds of what a step adds to the prompt.

What waits and what runs in the background:

- In order, each waiting for the one before: choose the action (model or code), the gate, the record
  "intent", the action, the wait until stable, the recognition of the new state, the record
  "observed". Each depends on the result of the one before, so none of them can overlap.
- In the background, with nothing waiting for it: the environment watching for changes, which keeps
  the version and the stable flag current also while the model is thinking; tracing, timing and
  receipts; the timer that closes an abandoned session; listening for the user's stop.

Four rules follow:

- Everything is asynchronous Python on CUGA's event loop. A driver that blocks runs in a worker
  thread. Every wait has an upper limit.
- One action at a time per conversation. Different conversations run side by side, each with its own
  session.
- During an approval pause the graph run ends and returns to the caller, as it does today. The
  session stays open with a timer, and a resume continues from the saved position.
- The graph saves state only when a tool call returns. So during a procedure the core keeps its own
  small journal: the position, and the "intent" and "observed" records.

## Who writes what, and where it lives

Nobody writes the action tools. A kind of environment lists its actions, and the adapter turns each
one into a tool. A team that deploys the agent writes API tools exactly as it does today, and
describes its application in data files.

| Thing | Who writes it | Form | Where it lives |
| --- | --- | --- | --- |
| The core: executor, recogniser, gate | CUGA | code | The CUGA package |
| An environment kind: web, text screen | CUGA ships these two. A third party writes one only for a kind of application that CUGA does not ship | code: a driver for the five-part contract | The CUGA package, or the third party's own package |
| The action tools | Nobody. They are generated from the kind's list of actions | generated | In memory, per agent |
| A profile: the known states of one application, its effect rules, what to mask | The team that knows the application | data | The agent's configuration folder |
| A site: the address, the limits, the name of the credentials | The team that deploys the agent | data | The same folder |
| A procedure | The same team. Later a draft comes from a recorded run and a person reviews it | data | The same folder |
| API tools | The same team, as today | `tools=[...]` | Their code |
| The live session: the open page or connection | The environment, at run time | in memory | A session registry in the CUGA process. Never in saved state |
| The run record: the position, the grant, what was sent and observed | The core, at run time | data | CUGA's saved conversation state, plus the core's journal |

The data files follow the layout CUGA already uses for policies, which sit in sub-folders of the
agent's configuration folder (`.cuga` by default):

```text
.cuga/
  environments/
    order-desk/
      site.yaml          the address, the limits, the name of the credentials
      profile.yaml       the known states, the effect rules, what to mask
      procedures/
        cancel-order.yaml
```

Who changes the application: only the environment's driver touches it, and only after the gate
allowed the action. The model and a procedure choose actions; they never act themselves.

Where the marks are kept:

- Whether an action changes something: a default per action in the kind, and a rule per known state
  in the profile.
- Which state is which: the signatures in the profile.
- The version: the environment stamps it on every observation.

## What someone needs to use it

Four levels. Each adds to the one before, and only the last needs code.

| Level | What they provide | Code | What they get |
| --- | --- | --- | --- |
| 1. Point and run | The addresses the agent may use, a way to sign in if one is needed, and which effects may run without asking | none | The model takes every step and every write asks. It works on any application the kind can read |
| 2. Profile | The signatures of the important states, the effect rules ("this button only searches"), what to mask | none, data | Fewer questions to the user, a safer classification, named states |
| 3. Procedures | Their repeatable tasks: parameters, steps, checks | none, data | Code takes the known steps: faster, cheaper, the same every time |
| 4. A new kind | A driver for the five-part contract in their own package, passing the contract test suite | yes | A kind of application that CUGA does not ship |

- The web needs levels 1 to 3 and no code.
- A legacy system needs levels 1 to 3 when it is reached through a kind that CUGA ships, and level 4
  when its connection is of another kind.
- They share nothing with CUGA. Profiles, sites, procedures and drivers stay in their own folder or
  package, and CUGA never names that package.
- Two things are worth having in any case: a test copy of the application, or a recorded set of its
  screens, to try a procedure before production; and a person who approves the grants.

What CUGA gives them to keep levels 2 to 4 cheap: a checker that validates the files and reports
mistakes, a recorder that drafts signatures and procedures from a run (M6), and the contract test
suite with its test applications as worked examples.

The entry point today, built in M2 and M3. It is a helper, and nothing in CUGA changes:

```python
use = ComputerUse(environment=make_environment, profile=profile, procedures=procedures)
agent = await use.create_agent(model=model, tools=my_api_tools)   # an ordinary CugaAgent
result = await agent.invoke("Cancel order 1182 and tell me the refund amount", thread_id="conversation-1")
```

The entry point later, as proposed:

```python
agent = CugaAgent(
    tools=my_api_tools,              # API tools, as today
    environment="order-desk",        # a name in the environments folder, or an environment object
)
result = await agent.invoke("Cancel order 1182 and tell me the refund amount")
```

## Design choices

Each choice has a recommendation. "Needed by" says which milestone cannot start without it.

### C1. Where the agent lives in CUGA

Needed by M1.

| Option | What it means |
| --- | --- |
| a | Everything inside CugaLite's loop, as tools plus many small additions in shared code |
| b | A second graph next to CugaLite |
| c | A core package that does not import the graph, plus a thin adapter that plugs it into CugaLite |

Recommendation: c.

- Model steps run in CugaLite's existing function-calling loop, one action per model call. Policies,
  approvals, budgets, hooks and tracing are inherited, not rebuilt.
- Code steps run inside the core. From CugaLite they look like one tool call that takes many steps,
  so they cost no model call and no graph step.
- The core is tested without CUGA and without a model, and a host application can use it directly.
- The surface in shared code stays small. That matters: six commits between 2026-11-19 and
  2026-12-14 touched the loop and SDK files this agent plugs into.

Cost: a pause in the middle of a run of code steps needs care (C7).

M0 measured this choice. CugaLite's loop costs 7 to 16 ms per step, next to a model call of about
1.8 seconds, so keeping model steps inside it costs about half a percent of a step. M0 also found
that the adapter needs no addition in shared code to start: section "How it connects to CUGA" has
the list.

### C2. How code recognises a state

Needed by M1. This is the main design problem: code can only take a step when it is sure where it is.

| Option | What it means |
| --- | --- |
| a | Signatures written as data: a short list of conditions over the observation |
| b | Similarity to stored examples |
| c | Ask a model |

Recommendation: a, as the only authority.

- On the web a signature is an address pattern plus a few named landmarks. On a text screen it is the
  title text plus the field layout.
- Three outcomes: exactly one signature matches (known state), none matches (unknown), several match
  (treated as unknown).
- An unknown state is safe by construction. The model takes the step and the gate is cautious.
- Later, a tool drafts signatures from recorded runs. A person reviews a draft before it is used.

### C3. What an observation is

Needed by M1.

Recommendation:

- A structured object: elements with ids that are valid for this version only, fields with their
  values, messages.
- One canonical text form with a size limit and a stated rule for content that is larger.
- A version: a counter per session plus a hash of the content.
- A flag: stable or not.
- An image is an optional capability, added later for content that text cannot describe.

The web form is a listing built from the accessibility tree. CUGA's page-understanding modules that
stand alone are reused. The text-screen form is a grid of fields (label, value, editable or not), the
cursor, the messages and a ready flag.

### C4. How "stable" is decided

Needed by M1.

| Option | What it means |
| --- | --- |
| a | Fixed sleeps. The existing browser path waits about 5 seconds per action this way |
| b | The environment watches for quiet and reports it, with an upper limit |

Recommendation: b.

- The environment decides, because only it knows its application. The web waits for page changes and
  network activity to go quiet. A text screen waits for the ready-for-input indicator.
- Every wait has an upper limit. When the limit is reached the observation is marked not stable, code
  steps stop, and the model decides whether to wait or act.
- The call the runtime makes stays simple: `act` returns the next stable observation.
- A change that nobody caused raises the version. An action that names an old version is refused.

### C5. Actions and effects

Needed by M1.

Recommendation: each action type declares an effect class: read, navigate, write, destructive, or
leave the environment. A profile rule can change the class for a known state: "Submit on the search
screen is a read". In an unknown state every action that is not a read counts as a write.

Rejected: deciding by tool name, as CUGA does today. The same button is harmless on one screen and
destructive on another.

### C6. The gate

Needed by M1.

Recommendation: one function for both ways of taking a step, called at the moment of acting, with
the version check. It decides in this order:

1. Hard rules: the scope of the approval, the allowed sites or targets, a read-only run, CUGA's
   policies. These are final.
2. An optional cheap check: a small decision model that answers yes or no questions compiled from
   the rules. It can only escalate; it never permits what a hard rule refused.
3. Ask the user.

M6 gave a check what it needs to judge by: the screen, and the values a procedure was started
with. One check is shipped, written in code: before a step under a standing approval changes
something, the screen has to show the record that the procedure was started for. An approval of one
action on one screen stands against every check. A small decision model in that place was not
tried.

### C7. What an approval covers

Needed by M1.

| Option | What it means |
| --- | --- |
| a | One approval per action |
| b | One approval for a scope |

Recommendation: b, with a as a setting ("ask on every write").

- An approval is a grant: the procedure, its parameters, the target, the effect classes it may
  cause, and when it expires.
- It is asked for before the session opens, or when it is first needed.
- An action inside the grant runs without asking. An action outside it pauses.
- The pause uses CUGA's existing approval action, so the SDK, the server and every UI work unchanged.
- In a run of code steps, the executor stops at the action, saves its position and reports that
  approval is needed. The adapter turns that into the pause. On resume the executor checks the state
  again and continues.

Reason: an agent that takes several actions per second leaves no time to approve each one. The user
has to agree to a scope before the run.

M0 measured the machine's side: a step that pauses and is approved at once costs about 15 ms more
than a step that does not pause. So the case for a scope is the person's time, not CUGA's.

M3 is built this way, and when a person is asked is a setting of the deployment
(`procedure_approval`): at the first step that changes something, with its screen, which is the
default; before anything is opened; at every change; or never, for a deployment that vouches for
its procedures. A grant holds for 15 minutes by default. It covers the steps of the procedure and
never an action that the model takes itself: a grant names classes of effect, not records, so it
must not reach what a model chooses. For the same reason the next change of a procedure is asked
again after a model acted in the middle of it, whatever the setting. The first version asked
before the session opened and did not ask again, and both were changed:
[06-procedures.md](06-procedures.md) says why.

### C8. Never twice

Needed by M1.

Recommendation: the executor records "sent" before an action that changes something and "observed"
after it. When something fails between the two, the run's outcome is unknown. From then on only
reads are allowed, nothing is repeated automatically, and the user is told exactly what is not
known.

A cancellation is such a failure. M0 showed that CUGA cancels a tool call that runs past the time
limit of a block, so the executor has to be safe when it is cancelled at any point.

### C9. Procedures

Needed by M3.

Recommendation:

- A procedure is a data file: parameters with types, steps (the expected state, the action, the
  check after it), the effect classes it may cause, and what to do on failure.
- Hand-written first. Later a successful model-driven run can be saved as a draft, and a person
  reviews it before it is used.
- When a step meets an unknown state, the model gets the step, the expectation and what was seen.
  It may bring the application back to a known state, inside the grant, and let the procedure
  continue, or stop.

CUGA's playbooks stay what they are: guidance for the model. They are not enforced, so they cannot
be the procedure format.

M6 built the draft: `use.draft(...)` writes a procedure from the journal of a run that the model
took step by step, with the values a person names put back as parameters, and with signatures for
states that nobody had described. A person reviews it. On a real application 12 model calls became
3: [09-strength.md](09-strength.md).

M3 is built this way. Each procedure is a tool of its own, made from its definition. On a state it
does not expect the procedure stops and says the step, the reason and where the application
stands. The model puts the application right with single actions and tells the procedure to go
on. What the model does in between needs no approval when it changes nothing, and asks for itself
when it does. Leaving a screen that the profile describes by code, with no model call, is not
built.

### C10. Several steps from the model at once

Needed by M6.

| Option | What it means |
| --- | --- |
| a | One action per model call |
| b | A short plan: a few steps, each with the state expected after it. Code runs them and stops at the first check that fails |

Recommendation: start with a in M2, add b in M6 and keep it only if the measurements support it.

A short plan is a procedure that the model wrote a moment ago, so the same executor runs it and no
new machinery is needed. It is the largest saving of model calls for tasks that have no procedure.

M6 built b, as one more tool behind a setting, and measured it with the one real model that was
allowed. It saved three model calls on a task that fills in a form, cost one to four more on other
tasks, and one run went far astray. So it is off by default: [09-strength.md](09-strength.md). What
did turn a run of single actions into few model calls is a procedure drafted from that run (C9).

### C11. The model's output for a model step

Needed by M2.

Recommendation: native function calling with one tool call per step. A fallback for models without
native tool calling is decided after M2 shows how often it is needed.

M2 is built this way. It has not shown how often a fallback is needed: one model was tried, and it
has native tool calling.

### C12. What the model sees of the past

Needed by M2.

Recommendation: an append-only history with one short record per step (the action, the name of the
state, one result line). The current observation is sent as the last item and is not stored.

Reasons: the prompt stays small without rewriting older messages, so a provider's prompt cache keeps
working; and saved state stays small because no screen is stored in it.

M0 measured what this replaces. Today ten steps over screens of 4,000 characters cost 138,616 input
tokens, and 50 steps over web-sized screens leave a checkpoint database of 234 MB. A probe of this
choice, built from public hooks only, grew the prompt by 134 characters per step and kept no screen
in saved state.

M2 is built this way. Measured through a real agent: 233 to 259 characters per step, whatever the
size of the screen, and no screen in saved state. About 150 of those characters are CUGA's own list
of variables. The record repeats the messages that are on the screen: a shorter record was tried,
and a real model then looked at the screen again more often, which costs more than it saves.

### C13. Values between the environment and API tools

Needed by M3.

Recommendation: one conversation holds both kinds of tool. A value that code reads from a screen (a
table, a form) is saved under a name, and a tool argument may give the name instead of the value.

M3 built the first half. The values a procedure reads come back by name in its reply, so they stay
in the conversation, and the host reads them with `use.values(thread_id)`. A test passes one of
them on to an API tool of the same agent. They belong to the run that read them. The second half,
a name in place of a value in a tool argument, is not built: CUGA's function-calling mode passes
arguments as plain values, and no task so far needs it. It is the open decision 3 below.

### C14. Configuration

Needed by M2, complete in M5.

Recommendation: five levels, each with an owner.

| Level | Example | Form |
| --- | --- | --- |
| Environment kind | web, text screen | code, a driver |
| Profile | one application | data: signatures, effect rules, masks |
| Site | one installation | data: address, limits, a reference to credentials |
| Procedure | one repeatable task | data |
| Request | one run | arguments |

The entry point is `CugaAgent(environment=..., procedures=...)`. Nothing is read from process-wide
environment variables at import. A third party registers its own kind from its own package, and
CUGA never names that package.

Until that argument exists the entry point is the helper `ComputerUse(environment=..., profile=...)`
of M2, which takes an environment and a profile as objects.

M5 built the rest. `ComputerUse.from_folder(name)` reads a site, a profile and procedures from
files, a checker says what is wrong with them, and a separate package brings a kind through an
entry point. Credentials are named in the files and given in code.
[08-terminal-and-files.md](08-terminal-and-files.md) has the settings and the results.

### C15. The web driver

Needed by M4.

| Option | What it means |
| --- | --- |
| a | Wrap the existing browser path |
| b | Our own driver on Playwright |
| c | A browser MCP server |
| d | A third-party browser agent as a whole |

Recommendation: b. One session per conversation, shipped as an optional extra, reusing the
page-understanding modules that stand alone. The existing browser path is not touched until the new
environment matches it on a test set (M7).

M4 is built this way, after the other ways were looked at and three were measured. Playwright
costs about half a millisecond more per call than the browser's own protocol, and a step on the
web costs 50 to 150 ms of waiting for the page whatever drives it. Two things differ from the
recommendation. The page is read by one script of our own, ten times faster than any form of the
accessibility tree, so the page-understanding modules are not used. And Playwright is a dependency
of CUGA today, so there is no extra to ship yet: the driver imports it only when a browser is
started. [07-web.md](07-web.md) has the measurements and the ways that were not taken.

### C16. The text-screen environment and its stand-in

Needed by M1.

Recommendation: two layers, both written from scratch.

- The test application is a pure state machine: a menu, a form with labelled fields, a paged list,
  a confirmation step, messages and a busy state. Tests drive it in memory.
- In M5 the same application runs behind a real character terminal, with a screen parser as the
  driver. That proves the contract on a byte stream and makes the kind useful for any text-screen
  application.

The web test application offers the same scenario (an order desk), so results on the two kinds
compare.

M5 built the second layer. The order desk runs as a full-screen terminal program, and the terminal
kind reads its screens through a grid of characters and a layout that is data. Screen by screen it
gives the agent what the desk in memory gives: [08-terminal-and-files.md](08-terminal-and-files.md).

### C17. Secrets

Needed by M2.

Recommendation: the environment types a secret by its name. The model never sees it and it is never
stored in state, logs or traces. A credentials provider resolves it after approval.

M2 is built this way: a model writes `secret:NAME` in place of the text, <!-- pragma: allowlist secret -->
for a name the deployment allows, and the journal and the approval summary hold the name.

### C18. Text on a screen is data, not instructions

Needed by M2.

Recommendation: the gate decides by code. The scope of a grant is fixed before any screen is read,
and a write outside the scope asks. So text planted on a page can mislead the model but cannot
widen what the agent may do.

M2 is built this way for single actions: an approval is for one action on one screen, the summary
the user reads is written by code, and a model cannot make the confirm tool succeed by itself.

M3 adds the grant for a whole procedure. Its scope is fixed by the procedure and not by anything
on a screen: the procedure, its parameters, the environment and the classes of effect. It covers
the steps that code takes and never an action that a model takes. And it covers them only while
code alone has acted: once a model has acted in the middle of a procedure, the next change is put
before the user with its screen. Without that last rule a model that a text on a screen had misled
could point an approved procedure at another record.

### C19. Sessions and restarts

Needed by M1, complete in M7.

Recommendation:

- Sessions live in a registry outside graph state, keyed by tenant, conversation and environment.
- A session is always closed: at the end, on an error, on cancellation and at shutdown. A reaper
  closes what was abandoned.
- After a restart the session is gone. A resume opens it again, recognises the state and continues
  only from a step that the procedure marks as safe to resume. Otherwise the run ends with its
  outcome unknown.
- One run per target and identity at a time. The lock across replicas was planned for M7 and is not built.

### C20. Measure before optimising

Needed by M0.

Recommendation: every step writes a trace with the time spent in the model, in the environment, in
the gate and in our own code. Section "How we measure" lists the rest.

### C21. What is left out for now

- A live video feed of the screen into the model. It needs a model interface that no public API
  offers, and CUGA must work with any provider. The versioned observation leaves the door open.
- Provider-specific fast transports. They are optional and come in M6, behind the model layer.

## Build order

Every milestone ends with something that runs and a test that proves it.

| Milestone | What is built | Done when |
| --- | --- | --- |
| M0 Baseline, done | A step tracer and a small benchmark harness. The time one step costs in today's function-calling loop, with a scripted model and with a real one. A re-check, at v0.4.7, of the facts in `00-findings.md` that this plan relies on, and the list of additions the adapter needs in shared code | There is a table of where a step's time goes, and the list of additions: [03-baseline.md](03-baseline.md) |
| M1 Core, no model and no CUGA, done | The contract, the observation and its version, the in-memory text-screen application and its driver, the recogniser, the executor for code steps, the gate with hard rules, the run record, the never-twice rule, the contract test suite | A ten-step procedure runs on the test application by code alone, and each failure has a test: unexpected state, old version, not stable, blocked, approval needed, session lost, outcome unknown: [04-core.md](04-core.md) |
| M2 Model steps through CUGA, done | The adapter, as a helper that hands `CugaAgent` its tools, hook and instructions: actions as tools, one action per call, the append-only history, the gate joined to CUGA's approval pause and resume, lazy import. Left for later: the `environment=` argument, which M7 added as `environments=`, and joining the core's timing spans to CUGA's tracing | An open task on the text-screen application completes through `CugaAgent.invoke` with a scripted model, including a pause and a resume. Nothing in CUGA's shared code changed, and a test checks that none of it imports the package: [05-model-steps.md](05-model-steps.md) |
| M3 Both ways in one run, done | Procedures as data, started by the model with parameters. The grant with its scope. Hand-over to the model on an unknown state and back. Named values, the first half. Left for later: a name in place of a value in a tool argument | The same task succeeds three ways (model only, procedure, procedure with an injected surprise), and model calls and seconds are reported for each: [06-procedures.md](06-procedures.md) |
| M4 The web, done | The Playwright driver, the local HTML test application, web signatures, the stable rule, the effect rules, browser tests in their own CI job. Left for later: the first run of the CI job, and the optional extra, which waits for Playwright to become optional in CUGA | The scenarios of M2 and M3 pass on the web application in a real browser, and the driver passes the same contract suite: [07-web.md](07-web.md) |
| M5 Real text screens and outside packages, done | The test application behind a real character terminal with a screen-parser driver. Registration of a kind and a profile from a separate package. Configuration levels loaded from files, and a checker for those files. Left for later: a run on Windows, where the terminal kind is not offered, and a package installed by a package manager | The contract suite passes on the byte-stream driver, and a kind defined outside the core runs with no change in the core: [08-terminal-and-files.md](08-terminal-and-files.md) |
| M6 Strength, one measured experiment each, done | Short plans from the model. The cheap check in the gate. Procedure drafts from recorded runs. Prompt caching and provider fast transports. Images. Added from the first run on a real application: the reader for real pages, and the reply that says what changed | Each item is kept only if it improves success, model calls or time, with no safety regression. Kept: the reader, the reply, the drafts, the check. Off by default: plans. Not built: images, fast transports. Waiting for CUGA: the prompt cache: [09-strength.md](09-strength.md) |
| M7 Production, done without the lock | The reaper, recovery after a restart, the audit record, masking, the `environments` argument of the SDK, the server entry point. Added from a run on a real server: the reason of a failure on record, and no try at once again after one. Left: the lock across replicas, and the decision about the existing browser path. The user documentation outside this folder was written on 2026-12-22. For that decision the two paths were measured, with a scripted model and with the real one ([13-two-web-paths.md](13-two-web-paths.md)); the decision is for CUGA's owners. Under a supervisor an agent can read and cannot change: CUGA does not pass its pause up | A run survives a restart and a cancelled approval without a repeated action, the audit record is complete, and the server's own route pauses for an approval and takes the action once: [12-in-the-server.md](12-in-the-server.md) |

Order: M0, then M1. After M1, three lines can run side by side: M2 then M3; M4; M5. M6 needs M3. M7
needs all.

M0 also re-checked three defects in shared code that hurt any run that pauses often: an approval
resume gives the turn a fresh step budget; a new message on a conversation that waits for approval
leaves it waiting; a pause on a turn's first tool call loses that turn's user context. All three
are still in v0.4.7 and were reproduced. They are not fixed as part of this work for now. The core
keeps its own count of actions and refuses an approval that is not for the waiting request, so it
does not depend on the first two. M2 does not depend on the third either: an approval that is asked
for on the first tool call of a turn was run through a real agent, and the action was taken once.

## How we measure

- Task sets: the same order-desk scenario on both test applications, in three groups: open tasks,
  procedure tasks, and tasks with a surprise (an error message, an unexpected dialog, a changed
  layout). A public web benchmark is added after M4.
- Per task: success decided by code, seconds, model calls, tokens, steps by kind (code or model),
  cost per successful task.
- Per step: time in the model, in the environment, in the gate, in our own code; the age of the
  observation the action was decided on.
- Safety counts: actions refused for an old version, repeated actions, actions outside the grant,
  time from a stop request to the last action.
- CI runs everything with a scripted model. Runs with real models need an approved budget; they are
  paired and interleaved so that drift in a model service does not look like an effect.
- Targets, proposed from the M0 baseline:
  - our own time for a model step, without the model and the environment: at most 25 ms, median
    (CUGA's loop alone is 7 to 16 ms today; M2 measured 9.9 ms between two model calls, of which our
    code is 0.2 ms);
  - our own time for a code step, without the environment: at most 5 ms, median (M1 measured about
    1.2 ms with the journal on disk);
  - the prompt grows by at most 250 characters per step, whatever the size of the screen (M2
    measured 233 on the cancel task and 259 on a long turn that stays on one screen; about 150 of
    them are CUGA's list of variables);
  - the state saved per step does not depend on the size of the screen (M2: no screen is saved);
  - a known step makes no model call (M3: ten steps in one tool call, 2.4 ms of our own time. With
    a real model the cancellation fell from 12 or 13 model calls to 3). On the web a step costs 50
    to 150 ms, and that is the wait for the page, not our code (M4).

## Repository rules this plan follows

- Every test has a type marker and lives in a directory that CI collects. Core tests go under
  `tests/unit/`.
- Lazy imports and no work at import time. Driver dependencies are optional extras.
- Small pull requests, and at most five open per author, so each milestone is cut into a few small
  ones that merge before the next opens.
- A new subsystem and a new SDK argument are high design impact and need a recorded design decision
  before merge. This document is the material for it.
- Saved state stays compatible: one new key with a default.

## Risks

1. Recognition is brittle on the web (C2). An unknown state falls back to the model, so the risk is
   lost speed, not a wrong action. M4 measures it with the changed-layout tasks.
2. A pause inside a run of code steps (C7). M1 tests every pause and resume before CUGA is involved,
   and M3 runs them through a real agent.
3. CUGA's loop keeps moving. The adapter is small, and each addition in shared code has a test that
   proves CUGA is unchanged when no environment is configured.
4. Models that do not keep to one action per call. CUGA's one-tool-per-step mode is used, and the
   core refuses a second action that is taken before the new screen was shown, whatever the loop
   lets through. M6 measures real models.
5. The speed gains are not proven. M0 gives the baseline, and every M6 item is kept only on
   evidence.
6. Two paths to the web for a while. The decision is made in M7 with numbers: they are in
   [13-two-web-paths.md](13-two-web-paths.md).

## Decisions

Answered on 2026-12-15:

1. C1, a core package plus a thin adapter with model steps in CugaLite's loop: yes.
2. C2, C7, C16 and the build order (the core first): "mostly yes", and M1 was built that way.
3. Runs with real models: allowed, with one low-cost model only.
4. Fixing the three defects that M0 reproduced: not now.

5. The adapter starts as a helper that returns tools and hooks, with the `environment=` argument
   added later: yes. M2 was built that way.
6. The package keeps the name `computer_use`: yes.

Answered on 2026-12-16:

7. M3 with a procedure started by one tool call and one approval for the whole procedure: yes. M3
   was built that way.
8. The small additions to CUGA that M2 found are proposed after M3, not before. Two of them are
   now issue #1286: a message that a hook adds after the history, and a tool whose reply is not
   kept as a variable.
9. The approval of a procedure is optional and a setting. Built: four values, and the default asks
   at the first change.
10. A name in place of a value in a tool argument (C13): wait for a task that needs it.
11. The web (M4) comes next. Other drivers than Playwright are to be considered first (C15). Done:
    three were measured, Playwright was kept, and M4 is built on it.

12. Playwright stays the web driver (C15): yes.
13. This work stays on the local machine for now: nothing is pushed and no pull request is opened.
14. Both lines come next, M5 and M6. After them the agent is to be shown live: a real model, a real
    application and a real browser. Both are built. The example runs an application that is
    described in files with a model that is named on the command line, in a browser window.

15. Speed first, then a set of tasks to measure the agent by: yes. Both are done:
    [10-speed-and-evaluation.md](10-speed-and-evaluation.md).
16. A real application is one that exists on the web, in the business domain where possible. Four
    are used, each chosen by what it allows an automated visitor.

Still open:

1. Whether the browser job joins the checks that every pull request must pass. It has not run yet,
   because of decision 13.

## Outside evidence

Two public sources shaped the ideas of calling the model only when needed and doing per step only
the work for what is new. Both report a vendor's own numbers.

- OpenAI, "Meet Skydive", 2026-12-14: the same model became much faster after the software around
  it was rebuilt. <https://openai.com/index/meet-skydive/>
- OpenAI, "Speeding up agentic workflows with WebSockets in the Responses API", 2026-04-22: agent
  loops became up to about 40% faster when each step sent only what was new.
  <https://openai.com/index/speeding-up-agentic-workflows-with-websockets/>
