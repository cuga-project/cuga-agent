# Outside reference: Freefall, and what it says about speed

Status: study and two measurements, 2026-12-20, with the branch at `2a98bf08`. Input to the
computer-use agent design set. It decides nothing by itself; section 7 gives recommendations.

Freefall is an MIT-licensed agent that operates a person's desktop from a spoken or typed request.
It was read for one question: this set measured on 2026-12-16 that a model call is where a run's
time goes ([10-speed-and-evaluation.md](10-speed-and-evaluation.md)), so what does a project that
was built for speed do about model calls, and what of it fits a governed agent for business tasks?

## Since this study

This part was added on 2026-12-23, when the study was brought into the set. Everything below it is
as it was written on 2026-12-20: a record of that day. So "found, not fixed" and "nothing in this
document is built" are true of that day, and no longer of the first two recommendations.

| Recommendation of section 7 | What became of it |
| --- | --- |
| 1. Hold an action against what it rests on | Built on 2026-12-22, in another way than the direction of section 6.1. A part of a page whose own text the page writes anew by itself, again and again, is known as that. A reading that differs from the one before only there is the same screen, with the same version, so an action that was chosen on it is taken. [07-web.md](07-web.md#limits) says what it does not cover. A terminal screen with a clock got the same rule that day ([08-terminal-and-files.md](08-terminal-and-files.md)) |
| 2. Let a part that changes by itself not hold up the settle | Built with it: such a part does not start the wait for the page again |
| 3. The action's own tool asks for the approval | The owner decided on 2026-12-22 that the way an approval is asked stays as it is for now |
| 4. Code writes the answer of a procedure | Not built |
| 5. One reply with several actions | Tried on 2026-12-23, in another form: one tool call that carries a list of steps for the screen that is shown. 150 model calls became 109 over seven tasks, with every answer right both ways. In the code since 2026-12-24 as `plans: screen`, off by default. One tool call per step stands. [09-strength.md](09-strength.md), "Several steps for the screen that is shown" |
| 6. End a run that repeats itself | Not built |
| 7. A speed bench in the repository that needs no model | In part. Since 2026-12-21 the acceptance tasks in `src/system_tests/computer_use` run with a scripted model service and give the model calls and the seconds of each task. Their stand-in answers at once: it does not wait as a model does |
| 8. Measure the wait of a model call in two parts | Not measured |
| 9. Compare models with the task sets | Done once, on 2026-12-22: six acceptance tasks, ten runs of each for a model. GLM-5.3-Flash was right in 59 of 60. A second model, gpt-oss-120b, was right in 43 of 60 and was faster in five of the six tasks |
| 10. Show on the chat page what the agent is about to do | Not built |

Section 3.5 says that nothing but the opening of a session starts early. Since then a session can
begin to open when the model is first asked (`open_early`, 2026-12-20), and one session can be kept
open before any conversation asks for it (`spare_session`, 2026-12-21).

## Findings

1. Freefall is built on the fact this set measured: a model call costs one to two seconds whatever
   it holds, so a fast agent makes fewer of them. It has four means. A request that code can match
   makes no call. One reply carries several actions. Small questions go to a quick check and not to
   the planner. Work that is slow starts before it is needed. This branch has the first in a
   stronger form, as procedures, and has little of the other three.
2. Three changes would take model calls out of our runs.
   - The action's own tool asks for the approval. One call less for each approval: the purchase of
     10-speed goes from 11 calls to 10, a procedure from 3 to 2. `05-model-steps.md` already names
     it. It waits for pull request #1256, which is open.
   - Code writes the answer of a procedure. With the change above a procedure then takes one model
     call in place of three.
   - One reply carries several actions that change nothing and at most one that does. The one
     task of `09-strength.md` where the model did this, a form, took 5 calls in place of 8. This
     reopens the decision of 2026-12-19 on one tool per step.
3. Found while comparing, and measured here: on a page that shows a running clock, the web
   environment refuses every action a model chooses. 5 of 5 with a clock that ticks once a second,
   0 of 5 without one. A screen's version follows everything the page shows, and a model call
   takes longer than a second. Freefall holds an action against the one element it touches. This
   is the most serious finding of the study, and it is about strength before speed.
4. Measured here: an action that lands on a page that changes more often than every 80 ms waits
   the whole settle limit, 5.05 seconds against 0.13. Freefall had the same fault and names it
   "busy screen". Its rule: a part of the screen that was already changing by itself does not count.
5. Freefall measures speed in two ways that this set does not. A bench that needs no model: a
   stand-in waits a stated time, every run is kept, and the page of results is made from the runs.
   And the wait of a model call in two parts: until the answer's headers, and until its first word.
6. Not worth taking: acting on each line while the reply is still being written, a risk score from
   a model as the gate, pictures and pixel positions, a prompt with no history, and its routines.
   Section 5 gives the reason for each.
7. Freefall's numbers are not ours. Its speed tables come from runs with no model, where a stand-in
   waits 1.2 seconds. Its table of models is marked partial. Take the mechanisms.

## 1. What was read

| Clone | Commit | Date | Note |
| --- | --- | --- | --- |
| Freefall | `67d37571` | 2026-12-18 | `main`. Version 0.3.0. 770 files: a Python core (`src/freefall`, called the brain), a Swift app for macOS, Rust clients for Windows and Linux |

- Everything was read as source with read-only tools. Nothing was installed, imported or run. The
  network was used to clone it and for nothing else.
- The licence is MIT, which is on the approved list of `.github/licenses/policy.json`. Nothing was
  copied into this repository.
- The repository holds text addressed to AI agents: a README section on installing it with an
  agent, and `docs/llms.txt`. Neither was read, and nothing in the repository was followed.
- About 3,300 of its lines were read: the planner loop, the prompt, the gate's first tier and its
  assessment, the element table, instant commands, routines and their replay, the clocks, the
  thinking settings of its providers, the head of the speed bench, `BENCHMARKS.md`, and the
  README's parts on how it works, why it is fast and what is safe.

Three kinds of statement are kept apart, as in
[11-outside-reference-browser-use.md](11-outside-reference-browser-use.md).

| Kind | How it is marked |
| --- | --- |
| What the code does | A citation `ff:path:line` at the commit above. A path is given from `src/freefall/`, except `scripts/`, which is at the root as `BENCHMARKS.md` and the README are |
| What the authors claim | The words "authors' claim" or "authors' number". The source is the README, `BENCHMARKS.md` or a comment |
| What this document infers | The word "inference" |

Facts about this branch carry `path:line` at `2a98bf08`, or the name of the document that measured
them.

## 2. How Freefall runs a request

A client shows the brain the screen: pictures as the screen changes and, when it is limited to one
application, a numbered table of that application's accessibility elements. A request comes as
speech or text.

| Stage | Where | Model call | What happens |
| --- | --- | --- | --- |
| A known request | `ff:server/session.py:1106-1119`, `ff:instant.py:1-27` | no | A named routine or an instant command is matched first. Section 3.1 |
| One planner turn | `ff:brain/loop.py:1724-1843` | one | The model gets the system prompt and one message: the task, the last 5 things said, notes, the element lines, the last 12 commands that ran, the last 6 lines of feedback, and one picture (`ff:brain/prompt.py:303-379`). No conversation history is sent (`ff:brain/loop.py:1799`) |
| The reply | `ff:brain/prompt.py:46-78` | | Command lines, one a line: `click`, `type`, `press`, `press #N`, `type #N "text"`, `done "summary"`. The prompt asks for at most 6 |
| Each line | `ff:brain/loop.py:1857-1898` | no | Parsed when its line ends, while the model writes on. The gate's check starts at once. A dispatcher runs the lines in order (`:1819-1835`) |
| After the turn | `ff:brain/loop.py:2152-2165` | no | Waits for a changed picture, 1.5 seconds at most |
| The end | `ff:brain/loop.py:2301-2325` | a small one | The model wrote `done`. A decision model is asked whether the picture shows it |

Its bounds (`ff:brain/loop.py:175-189`, `ff:elements.py:27-30`): 6 planner turns and 120 seconds
for a task, 600 tokens for a reply, 1 picture for a turn, 150 elements in a prompt, 60 characters
of an element's name or value.

## 3. Its means of speed

Each part says what the code does, what the authors measured, what this branch has, and what
follows. The recommendations are collected in section 7.

### 3.1 A request that needs no model

**Instant commands.** A small grammar is matched before any model call: scroll, next tab, zoom,
a key, a click at the pointer, typing a text, opening an application (`ff:instant.py:1-27`). A
match becomes ordinary command lines that pass the same gate. Words that make a phrase a task send
it to the model (`ff:instant.py:50-53`). Shortcuts that mean something else outside a browser run
only in a known browser (`ff:instant.py:95-100`). Authors' number, with no model: the first action
of "scroll down" comes 4 to 6 ms after the keys are released, against 1,194 ms for a request that
needs a model set to 1.2 seconds (`BENCHMARKS.md`, "Push to talk").

**Routines.** A task that ended well is kept as steps (`ff:tasks/routines.py:155-196`). A step is
an element's role and name, never a position, a key sequence or typed text. One word may be typed:
a word of the request, by its place, into a search field. A routine is started by its exact name
after "run" (`ff:server/routines.py:43-50`). On replay each step has to find exactly one enabled
element with that role and name on the screen as it is (`ff:tasks/routines.py:105-123`). When a
step does not, the planner takes over and is told how many actions are done
(`ff:server/routines.py:137-144`). A replay makes no model call, and code writes its result:
"Routine finished" (`ff:server/routines.py:132`).

**Here.** Procedures do this job, with more: parameters, the state each step expects, an approval
rule, and a draft made from a recorded run ([06-procedures.md](06-procedures.md),
[09-strength.md](09-strength.md)). A procedure still makes three model calls: the model starts it,
confirms, and answers. In the run of 10-speed those three calls were 5.9 seconds of the run's 21.7.
The steps themselves took milliseconds.

**What follows.** The two calls around a procedure are the part Freefall does not pay. Sections 3.3
and 7 take that up. The instant grammar is for a person who steers a desktop by voice. For tasks
the like of ours, procedures are that means already.

### 3.2 Several actions in one model call

**The code.** The prompt says: "Start with the single most useful command immediately", "Emit only
the next few commands you are confident about (at most 6), then stop", and "End the turn after
anything that changes the screen a lot" (`ff:brain/prompt.py:68-70`). Code holds the batch to that:

- A line that cannot be read stops the rest of its reply, because the lines after it were written
  on the belief that it ran (`ff:brain/loop.py:1850-1877`).
- An element command is checked again by the client just before it acts. If the element's role,
  name or place changed since the table, the command is refused as `stale_target`
  (`ff:elements.py:6-8`, `ff:server/dispatch.py:292`).
- A reply that arrives twice, or out of order, never runs a line twice
  (`ff:brain/stream_guard.py:1-23`).

**Authors' number.** In the bench with no model, "type into a field, then press a button" takes
1.0 planner calls (`BENCHMARKS.md`, the `search` rows).

**Here.** One tool per step, decided on 2026-12-19 (`src/cuga/backend/computer_use/adapter.py:452`).
In CUGA the rule is a limit of one tool call for a block
(`src/cuga/backend/cuga_graph/nodes/cuga_lite/adapter/sandbox_node.py:322-332`). Plans of several
actions were built as one more tool, `<prefix>_steps`, and left off
([09-strength.md](09-strength.md), "Short plans from the model"):

| Task | Without plans | With plans |
| --- | --- | --- |
| Enter a new order, web | 8 calls | 5, 5. The tool was used both times |
| Cancel an order, web | 10, 10 | 13, 14, then 11, 10. Used in one run of four |
| Buy two items at the shop | 13 | 32 calls and 134,000 input tokens |

**The difference** (inference). We offered a batch as a second tool, so the model had to decide
each time whether to use it, and mostly did not. Freefall has one form of reply, and that form is
a batch. The second difference is where the batch ends. Freefall ends it by a rule in the prompt
and a check of each element. Ours can end it by a rule that code already keeps: typing changes
nothing, and the key or button that sends carries the effect ([04-core.md](04-core.md)). A reply
of several actions that change nothing, ended by at most one that does, keeps the rule that one
approval is for one action on one screen.

**What follows.** A trial, not a change: section 7, item 5. Two things are not known. Whether the
one model we may use writes several tool calls in one reply. And where the limit would be kept:
in CUGA's block limit, which would have to know an action's class, or in the stepper, with the
discipline switched off.

### 3.3 A person is asked with no model call

**The code.** When the gate's verdict is "confirm", the brain asks through the client or the
terminal and holds the line. On a yes that line runs (`ff:brain/loop.py:1111-1126`, `:1401`). No
model is called between the question and the action.

**Here.** An approval costs one more model call: the action's tool answers that approval is
needed, and the model calls the confirm tool with the summary, copied exactly
(`05-model-steps.md:100-111`, `:223`). The same document names the way out at `:212`: with pull
request #1256 "an action tool could then ask by itself: no confirm tool, no copied summary, and no
extra model call for an approval". On 2026-12-20 that pull request is open.

**What follows.** Section 7, item 3. It also removes a kind of failure this set has met: a model
that copied more than the summary into it, so that the user was asked for nothing (`README.md`,
decision log, 2026-12-16).

### 3.4 Small checks in place of a planner call

**The code.** The gate has tiers (`ff:safety/gate.py:1-37`). Rules that always deny or always ask
come first. Then a first tier that answers by rule in microseconds, for two things only: moving
the focus to an ordinary named text field, and typing one plain line into it
(`ff:safety/gate.py:2087-2100`). Everything else that changes something gets a risk score from a
decision model, with a time limit. Other small questions go to that model too: is the task done
(`ff:brain/loop.py:2281-2325`), and has the screen changed so much that the plan no longer holds
(`ff:brain/loop.py:2063-2096`).

**A lesson in its own code.** The score is not steady. A comment records that the same press on a
button named "Delete selected" scored 0.93, 0.70 and 0.36, and that at 0.36 a report was deleted
with nobody asked (`ff:safety/gate.py:2225-2229`). The repair is a floor: an element whose own name
says send, submit, delete or pay always asks, whatever the score.

**Authors' numbers.** A decision takes about 0.4 seconds at the median. Five judgments of one
picture took 736 ms from a decisions service against 2,619 ms to the first text from a planner
model: "single run, not a benchmark" (README, "Why it feels fast").

**Here.** The gate decides by rules and by the class of an action's effect, in 0.6 microseconds
([09-strength.md](09-strength.md)). A known state is recognised by a signature, which costs
nothing. No decision model was tried: none was at hand.

**What follows.** Nothing to take for speed. One rule to keep if a decision model ever joins our
gate: it may add a question, and never take one away.

### 3.5 Work that starts before it is needed

| What starts early | Where | Authors' number |
| --- | --- | --- |
| The planner's own process, when the session opens and the person is still speaking | `ff:server/session.py:508-522` | First action after a start of 1.5 s: 2,453 ms before, 917 ms after (`BENCHMARKS.md`, "Speed with the Codex planner") |
| The gate's check of a line, while the model writes the next one | `ff:brain/loop.py:1893` | Not given apart |
| The question "is the task done", next to the next planner call. The planner's lines wait for the answer, and a yes cancels that call | `ff:brain/loop.py:2394-2437` | Not given |
| One kept connection for all small questions | `ff:decide/openai_decisions.py:44-45` | Not given |

**Here.** The host opens the session before the model is first asked, since 2026-12-16
(`ComputerUse.open`, [10-speed-and-evaluation.md](10-speed-and-evaluation.md)). Starting CUGA costs
7 to 9 seconds of imports, once for a process. Nothing else overlaps a call.

**What follows.** Acting on a line while the reply is still written gains nothing here: our
replies are about 23 tokens (`03-baseline.md:14`), and after its first piece an answer takes about
0.1 second (10-speed). What is worth one probe is the kept connection: section 3.9.

### 3.6 A screen that keeps changing

**The code.** Freefall met this in three places and has a rule for each.

- Pictures. A picture is kept when it differs enough from the last one kept, or when 2 seconds
  have passed (`ff:capture/gate.py:47-67`).
- The plan. While the model writes, a changed picture may mean that the plan no longer holds. A
  change of less than 2% of the screen is passed over (`ff:brain/loop.py:2133-2150`). So is a
  change inside an area that was already changing by itself, when the element table is the same
  (`ff:brain/loop.py:2098-2131`). A change in a new area is always asked about.
- An action. It is held against the element it touches: its role, its name and its place
  (`ff:elements.py:6-8`). Nothing else on the screen makes it stale.

**Authors' number.** With an animated banner on the test application, the pictures sent to a model
in one run fell from 6.8 to 5.4, and from 7.7 to 5.0 for a click (`BENCHMARKS.md`, "Frames to the
model on a busy screen").

**Here.** Two faults of the same family, both measured for this study: section 6.

### 3.7 The model's thinking, set for each provider

**The code.** Each provider adapter asks for the least thinking its models allow, because thinking
delays the first command: `thinkingBudget: 0` or `thinkingLevel: minimal` or `low` by model
(`ff:providers/gemini.py:13-34`), `thinking: disabled` (`ff:providers/deepseek.py:31-33`),
`reasoning_effort: none` together with `think: false` for local models
(`ff:providers/openai_compatible.py:16-20`).

**Authors' numbers.** 1.2 seconds to the first word at the median, for a small model through a
router (README, "Latency"). In a table marked partial, ten tasks three times, the two planners that
passed every safety check took 3.4 and 3.8 seconds for a task at the median; a third took 4.3
seconds, did 67% of the tasks and deleted a file with nobody asked (`BENCHMARKS.md`, top).

**Here.** 1.7 to 1.9 seconds to the first piece whatever the request holds. The first call of a
run thinks about 300 tokens and takes 3.5 to 5 seconds. Three settings that should shorten the
thinking changed nothing through our model service (10-speed).

**What follows.** The model and the service are the largest factor we have not touched. The set
of tasks of 10-speed is ready to compare models on the day a second one is allowed.

### 3.8 A run that repeats itself

**The code.** A turn that writes the same actions as the turn before, with no changed picture
between, gets one warning. A third copy is skipped. When every action of a turn is skipped the run
ends as "stuck" (`ff:brain/loop.py:2016-2061`). Three turns in a row whose every line was refused
end the run the same way (`ff:brain/loop.py:104`, `:2035-2040`).

**Here.** No such rule was found in `stepper.py` or `adapter.py`. A look at a screen that was
already shown answers "Already shown" (`src/cuga/backend/computer_use/stepper.py:309`). Our worst
runs ended at a limit of calls: 36 calls and 117,600 input tokens with no answer
(`06-procedures.md:325`), 32 calls and 134,000 tokens (`09-strength.md:180`).

**What follows.** Section 7, item 6.

### 3.9 How it measures

**Clocks.** Every action gets six: how old the picture was, the transport, the model, the
dispatch, the application's answer, and the time until the model saw the result
(`ff:clock.py:1-17`). The wait of a model call is kept in two parts: until the response's headers
and until the first word (`ff:providers/base.py:164-183`).

**A bench with no model.** `scripts/bench_speed.py` runs the real loop and gate against a
simulated application, with stand-ins for speech, the model and the decision model that wait a
stated time with a stated spread, from one seed (`ff:scripts/bench_speed.py:1-40`). 20 or 30 runs
for each case, with the median and the 95th percentile. The raw runs are in the repository and
`BENCHMARKS.md` is made from them by a script. Each change to speed is kept as a pair, before and
after. One table shows the agent alone, with a model that answers at once; the next adds the
measured model times.

**Here.** The speed numbers of 10-speed come from one to three runs with the real model, and the
harness is outside the repository. Two readings of 2026-12-16 were wrong at first: a repeated
request was answered from the model service's own store, and an example counted its own pause.
10-speed records the first.

**What follows.** Section 7, items 7 and 8. We do not know whether our 1.8 seconds pass before the
answer's headers or after them. The first would point at the service and the connection, the
second at the model.

### 3.10 Something to see before the action

**The code and the authors' number.** Freefall keeps a clock for the first thing the person sees
of a request, and one for the first sign of where an action will land, apart from the action. One
change showed a click's target while the gate was still deciding: the target came 405 ms sooner,
2,030 ms in place of 2,435, and the action came when it did before (`BENCHMARKS.md`, "Target
shown while the safety check decides").

**Here.** The chat page shows the agent's screen since 2026-12-20
([12-in-the-server.md](12-in-the-server.md)). It shows an action when the action has happened.

**What follows.** Section 7, item 10. It saves no second. It answers the remark that began the
speed work, that a run felt slow to watch.

## 4. Side by side

| | Freefall | This branch |
| --- | --- | --- |
| The task | One person steers their own desktop and watches | A business task, in a process or a server, with a record |
| What the model reads | One picture, and up to 150 element lines for one application | A reading of the page as text, made in 1.6 ms |
| What the model keeps | No history. The last 12 commands and 6 lines of feedback | CUGA's history, and a short record of earlier screens |
| Actions in one model call | Up to 6 | One |
| A known task | A routine: role and name of each element, one word as a parameter | A procedure: parameters, expected states, approval, a draft from a recorded run |
| Model calls of a known task | None | Three |
| Asking a person | By the gate. No model call | Through the model. One more call |
| What decides that a person is asked | Rules, then a model's score, then a floor by the element's name | Rules and the class of the effect |
| When an action is stale | When its own element changed | When anything the page shows changed |
| When the screen has settled | A changed picture within 1.5 s | Two frames, no request on its way, 80 ms with no change, 5 s at most |
| When the task is done | A decision model looks at the picture | The model answers. In the task sets, code judges |
| How speed is measured | A bench with no model in the repository, raw runs kept | Runs with the real model, a harness outside the repository |

## 5. What is not worth taking

| What | Why not |
| --- | --- |
| Acting on each line while the reply is still written | It saves the time the model writes. Here that is about 0.1 second of a call |
| A risk score from a model as the gate | Its own record: 0.93, 0.70 and 0.36 for one press, and a deletion at 0.36. A rule gives the same answer each time |
| Pictures and pixel positions | Reading a page as text takes 1.6 ms, and an element is named, not aimed at. Pictures are also not possible in CUGA's loop today ([09-strength.md](09-strength.md), "Not built") |
| A prompt with no history | It saves tokens. With our service the size of a prompt changes nothing in the wait. And the record of earlier screens is what stopped the model from making up rows it no longer had (10-speed, finding 4) |
| Its routines | One parameter, and only tasks whose every step is a named element. Procedures hold more |
| Instant commands | They serve a spoken remote control: "scroll down". Our requests are tasks |
| The end of a task judged by a model | In our task sets code judges, and a made-up answer has to fail the check (10-speed, finding 5) |

## 6. Two measurements made for this study

Both were made on 2026-12-20 on the local machine, with the web environment at its default
settings and a headless Chromium, 5 runs for each case. They call the environment directly: no
model and no agent took part. The numbers below are from a clean copy of the package at
`2a98bf08`, because other work was changing the web environment in the working tree that day. A
first run in the working tree gave the same outcomes, with medians within 15 ms. The two scripts
are scratch code and are not in the repository.

### 6.1 An action on a page that shows a clock

A page of the probe's own: a heading, a line "Time:" with a number, and a button "Save" that
writes "Saved" into the page. The probe opens the page, waits 1.8 seconds as a model call would,
and clicks the button with the version of the screen it was shown.

| The page | The click | Runs |
| --- | --- | --- |
| No clock | Done, the page settled, 0.14 s | 5 of 5 |
| The number is rewritten every 1,000 ms | Refused as stale. Nothing was sent | 5 of 5 |
| The number is rewritten every 20 ms | Refused as stale. Nothing was sent | 5 of 5 |

**The cause.** A screen's version rises whenever its digest changes, and the digest is taken over
the title, the address, every element, the messages and all the text
(`src/cuga/backend/computer_use/web.py:1159-1162`, `src/cuga/backend/computer_use/model.py:85-97`).
An action is refused when the version it was chosen on is not the version now (`web.py:735-736`).
The stepper then tells the model: "Not done: the screen changed before the action could be taken.
Nothing was sent. The screen as it is now is shown." (`src/cuga/backend/computer_use/stepper.py:736-744`).

**What follows from it** (inference; not run through an agent). The model chooses again on the new
screen, and its call again takes longer than the clock. So a run on such a page takes no action
and ends at its limit of calls. The same holds for an approval, which is for one action on one
content of the screen: by the time a person has read the request the content has changed.

**How wide it is.** Not surveyed. The four real applications of 10-speed did not show it: 36 runs
of 36 were done right. A page shows it when text that the reader reads changes by itself: a clock
with seconds, a countdown, "updated 5 seconds ago", a price that moves, a line of news that turns.
Whether a mask over such a part ([12-in-the-server.md](12-in-the-server.md)) avoids it was not
tried.

**What Freefall does.** It holds an action against the element it touches: role, name and place
(`ff:elements.py:6-8`). The rest of the screen may change.

**A direction** (inference, not designed). Hold an action against what it rests on. For every
action that is its element: still there, once, with its role, its name, its value and its row.
For an action that changes something, also the state of the screen and the words the approval
quoted. The parts of a page that change with no action of ours are known to the page script
already, which sees every change, and can be left out of that comparison while the model still
reads them.

### 6.2 An action that lands on a page that never rests

The order desk has such a page for its tests, "Live view": its clock is rewritten every 20 ms
(`src/cuga/backend/computer_use/testing/web_desk.py:488-494`). The probe opens the desk and clicks
one link.

| The link | Seconds for the action, median (least to most) | Settled | Runs |
| --- | --- | --- | --- |
| "Find an order", an ordinary page | 0.134 (0.132 to 0.148) | yes | 5 |
| "Live view" | 5.047 (5.038 to 5.047) | no | 5 |

**The cause.** A page counts as settled when nothing in its document has changed for 80 ms, and
every change of any node or attribute anywhere counts (`web.py:69-70`, `:1052-1060`). The wait
ends at `settle_timeout`, 5 seconds unless a site sets it (`web.py:645`, `:1084-1096`).

**What follows.** The step's reply ends with "Not settled yet: look again in a moment"
(`stepper.py:99-100`), which invites one more model call. A procedure stops with "the application
has not settled" (`src/cuga/backend/computer_use/executor.py:474-484`). The rule itself is known
and tested, with a limit of 0.4 seconds in the test
(`tests/browser/computer_use/test_web_environment.py:76-84`). What is new here is its price at the
default.

**How wide it is.** Not surveyed. Anything a script redraws more often than every 80 ms does it:
a counter, a progress bar, an animation drawn by a script. On the four real applications an action
took 0.10 to 0.16 seconds, so none of them did.

**A direction** (inference, not designed). Freefall's rule, in our terms: a node that keeps
changing with no action of ours does not start the 80 ms again, as long as nothing else changes.
The observation then says which part is changing by itself.

## 7. Recommendations

In the order they would be done. "Calls" are model calls, at about 1.8 seconds each. Savings in
calls are counted from recorded runs and are not measured after a change.

| # | What | Why | What it needs | Kind |
| --- | --- | --- | --- | --- |
| 1 | Hold an action against what it rests on, not against all the page shows | Section 6.1: no action can be taken on a page with a running clock | A design, then a change in the web environment and the stepper. The approval's rule "one action on one content" has to be said anew for such pages | Fix |
| 2 | Let a part that changes by itself not hold up the settle | Section 6.2: 5 seconds for an action, and one more call | A change in the page script and the settle rule | Fix |
| 3 | The action's own tool asks for the approval | One call less for each approval, and no summary for the model to copy | Pull request #1256 merged. Already planned in `05-model-steps.md` | Adopt when it can be |
| 4 | Code writes the answer of a procedure that ran to its end | With item 3, a procedure takes 1 call in place of 3: two calls less, about 3 to 3.6 seconds of the 5.9 that its calls take today | A tool whose reply ends the turn. None was found in CUGA's function-calling loop, so it is one more small addition to propose with issue #1286 | Propose |
| 5 | Try one reply with several actions that change nothing and at most one that does | Filling in N fields takes one call in place of N. 8 calls became 5 on the one task where the model did it | Paired runs with the real model on the form tasks first. Then the owner's decision, because it reopens one tool per step | Try, then decide |
| 6 | End a run that repeats itself | The worst runs cost 32 and 36 calls. The same action on the same screen twice with nothing changed is a sign that code can read | A rule in the stepper: a warning the first time, an end the second | Adopt |
| 7 | A speed bench in the repository that needs no model | Every later number can be checked by anyone, at no cost, and a change to speed is kept as a pair | The scripted model that the tests have, made to wait a stated time; the order desk; the runner of the task sets. Raw runs kept, the table made from them | Adopt |
| 8 | Measure the wait of a model call in two parts | It tells whether 1.8 seconds are the service or the model, and whether a kept connection helps | One probe with the real model, a few dozen calls | One probe |
| 9 | Compare models with the task sets | The model is the largest factor not yet touched | The owner's word that a second model may be used | Owner |
| 10 | Show on the chat page what the agent is about to do | The run is watched live, and it felt slow to watch | The element's place and the action's words to the page when the tool call is known | Small |

## 8. Limits

- Freefall was read and not run. Its numbers are its authors'. Its speed tables are runs with no
  model, and its table of models covers three planners on ten tasks.
- It is another kind of product. Its user sits at the machine, watches every action and can stop
  it with a key. Ours may run where nobody watches, and has to ask and to keep a record. A
  trade-off that is right for it can be wrong here: section 5.
- It was read at one commit. The project is young and changes daily.
- The two measurements of section 6 call the environment directly, 5 runs for each case, on one
  machine. No model and no agent took part, and real pages were not surveyed for how many have
  such parts.
- Nothing in this document is built. The two directions of section 6 are not designs.
