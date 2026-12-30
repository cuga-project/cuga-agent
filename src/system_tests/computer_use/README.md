# The acceptance tasks of the computer-use agent

Seven tasks, asked of the agent from end to end, and judged by code. One command, under a minute with a
real model, and an exit code that says whether anything failed.

They are here so that a change to the agent can be tried at once: after a change to a prompt, to the web
environment, to the server or to the chat page, run them and see what the change did to the answers, the
model calls and the seconds.

```bash
# with a real model, at a service that speaks the OpenAI protocol
uv run python -m system_tests.computer_use --model NAME --base-url-env URL_VARIABLE --api-key-env KEY_VARIABLE

# with no model and no key: a scripted model service stands in
uv run python -m system_tests.computer_use --scripted

# every task ten times: how many of the runs pass
uv run python -m system_tests.computer_use --repeat 10 --model NAME --base-url-env ... --api-key-env ...

# the check of the checks: runs that are wrong on purpose, each of which has to fail
uv run python -m system_tests.computer_use --self-check
```

The two variables are read from the environment, or with `--env-file FILE` from a file of `NAME=VALUE`
lines, of which no other line is read. Neither value is printed or kept.

## What runs

Everything runs on this machine except the model, so a task waits for nothing else. The application is
the order desk that the computer-use package is tested on: once as a web application in a real browser,
and once as a program on a terminal.

| Task | Way in | Application | What it tries |
|---|---|---|---|
| `status` | SDK | web | A question that a procedure answers: one tool call, and the answer reports what the procedure read. One session of the desk is open before the conversation asks, and the conversation is given it |
| `cancel-by-steps` | SDK | web | No procedure is offered, and the model has no tool to look: it reads the screen in its prompt, finds the order, fills in the form and asks the user before the change. Every page shows a clock that never rests |
| `cancel-two-one-missing` | SDK | terminal | Two orders to cancel, of which one does not exist, under rules by which nothing asks: the other is cancelled in one call with nobody asked, and the answer says that the missing one is not there. Every screen shows a clock that never rests |
| `cancel-approved` | SDK | terminal | Under the usual rules: the procedure stops before the change, the user is asked and says yes, and the order is cancelled. Every screen shows a clock that never rests, and the approval has to hold while it goes on |
| `cancel-with-a-surprise` | SDK | web | A notice that nobody described covers the page in the middle of a procedure: the model puts the application right and the procedure goes on |
| `chat-cancel-approved` | chat page | web | Through a CUGA server, which keeps one session open before anybody asks and makes its screen current by itself: the approval card is answered with its button, and the agent's screen is watched. Every page shows a clock here too |
| `chat-cancel-refused` | chat page | terminal | The card is answered with no: nothing may change, and the answer may not say that anything did |

The five SDK tasks each get an application, a `CugaAgent` and a conversation of their own, and run at the
same time in one process. The two chat tasks are two conversations of one server at the same time, each
in a browser page of its own. The tasks are data, in [`tasks.yaml`](tasks.yaml).

The agent has two forms, and both are tried. In the usual one the model has a tool that opens the session
and looks at the screen. In the other, `open_early`, the loop that runs the agent opens the session when
a request begins, every prompt holds the screen, and the model has no tool to look: `cancel-by-steps` and
`chat-cancel-approved` run that one. A server that opens an application early does so for every
conversation, also for one that is about its other application.

Two more things can be said of an application, and each is tried:

- `spare_session`: one session is open before any conversation has asked for one, so the conversation
  that comes is given it and does not wait for the application to open. `status` runs with it through
  the SDK, and `chat-cancel-approved` through the server, which opens that session as it starts. With
  `open_early` it is the form of a server that people come to all day.
- `nothing_asks`: the application's rules make every class of action free, as a deployment has them
  that runs without approvals. `cancel-two-one-missing` runs with it: the order is cancelled by the one
  call that asks for it, the user is never asked, and the model has no reason to call the tool that
  asks. Acting outside the application stays blocked.

On the desks of the same two tasks every page ends with the time on the server, rewritten fifty times a
second (`setup: {clock_ms: 20}`). A page of a real application has such a part more often than not: a
clock, a counter, a line that says how long ago something was updated. The screen that an action was
chosen on has to count as the screen that the action is taken on, and an approval has to hold while the
clock goes on. Before the web environment knew such a part, every action on these two desks was refused.

The terminals of `cancel-two-one-missing` and `cancel-approved` show the same clock on every screen. A
terminal program writes a row anew with no word of why, so the environment has to tell a clock from an
answer to a key: before it could, a screen with such a clock never counted as settled, and a procedure
did not begin. In `cancel-approved` the user is asked on such a screen, and what they approved has to
stay approved while the clock goes on.

## What is checked

A run is judged on what can be found out about it from outside the agent. The model is never asked
whether it succeeded.

| Check | What it asks | Where it is read from |
|---|---|---|
| The answer | What it has to hold, and what it may never hold | What the agent returned, or what the server sent |
| The tools | Which ones the model called, in which order, which it may never call, and on which application | The agent's hooks and the model's replies, or the server's events |
| The user | How often they were asked for approval | The pauses of the run, or the approval cards |
| The application | What it holds afterwards. Whatever the task does not name has to be as it was | The application itself: the web desk's own data, the record that the terminal program keeps |
| What a procedure read | The values that code read from the screen (SDK only) | The adapter |
| The session | Where a task says `spare_session`: a session of the application was open before the conversation asked | Through the SDK the conversation's own record, which says for how long its session had been open when it was given it. Through the chat page the web desk, which tells whether somebody had signed on to it before the first request was sent |
| The stored password | The password that the application's sign-on keeps stands nowhere: not in what the model was sent or wrote, not in a tool call or its reply, not in the answer, and through the chat page not in what the server sent, kept or logged, nor on the page | The agent's callbacks, the server's events and log, the page. What a server sends its model is seen only by the scripted model service |
| The chat page | The answer is on the page, the agent's work is one step with as many actions as the server told, the approval card says what the server asked, the agent's screen holds a picture, and the page raised no error | The page, in a real browser |
| The cost | Model calls and seconds, against the task's budget | Counted and timed |

What is wrong fails the run. What is only not as it should be passes and is told: a run over its budget,
or one question too many to the user. With `--strict` that fails as well.

What stops a run that does not end is CUGA's limit of steps, in which a model call and the action after
it are two steps. Through the SDK a run has the steps of twice its budget of model calls. Through the
chat page the limit is the server's own, one for all its conversations: a reply of the server has the
steps of twice the largest budget of the tasks that go through it, and no approval card is answered
once a run has had twice its own. A reply of the model that takes no action is one step alone, so a
model that answers with nothing makes more calls than that before its steps are used up: the limits
bound the steps, and not the number of model calls.

## What it prints and keeps

```
task                    way   on        verdict  seconds        model calls  asked  tokens read
status                  sdk   web       pass     6.1 (6.3) /12  2 (2) /3     0      3,635
cancel-by-steps         sdk   web       pass     21.8 (25.7) /45 9 (9) /13    1      17,818
...
7 tasks: 7 passed, 0 passed over budget, 0 failed | 36.0 s in all, of which the server's start 10.8 s | ...
  a browser is started at 0.6 s | the server answers at 11.4 s | the tasks through the SDK are done at 34.6 s | ...
```

A number in brackets is the one of the run before with the same model, and the number after the slash is
the budget. The last line says when each part of the run was over, so a run that took longer than usual
shows where.

In `results/`, which git ignores:

- `last.json`: the newest run in full. Every answer, every tool call with its arguments and its reply,
  what the application held, what the chat page showed, and when each model call and each reply came.
- `history.jsonl`: one line for every run, with the model and the code it ran on.
- `chat-<task>.png`: a picture of each chat page as the conversation ended.
- `failed/<time>/`: a run in which a task failed is kept a second time, with the server's log, so that
  the next run does not write over what explains it.

`--junit FILE` writes the results as a JUnit report, for a CI system.

## More runs than one

A model does not answer the same way twice, so one run of a task is one sample. `--repeat N` runs every
task N times, and tells how many of a task's runs passed and how far they lie apart:

```
task                    way   on        passed             seconds                model calls   tokens read
status                  sdk   web       10 of 10           4.9, most 19.2 /12     2 /3          3,642
cancel-by-steps         sdk   web       10 of 10           24.0, most 60.7 /45    9 /13         18,132
...
  cancel-by-steps #9: not as it should be: 60.7 s, and the budget is 45 s
7 tasks, 10 runs of each, 70 runs: 67 passed, 3 passed over budget, 0 failed | 327.0 s in all | ...
```

The seconds are those of the middle run and of the longest one. The rounds come one after another, and in
each the tasks run at the same time as they do in a single run: a run's seconds mean what they mean
there, and stand against the same budget. The server and the browser are started once, and before every
round each desk is as it was at the start.

Every run is kept in `last.json` with its number, and the JUnit report has a case for each. The history
keeps, for each task, how many runs passed and the cost of the middle run. Of the chat pages, each run
has a picture, and the one of a failed run is kept with it.

## Every request is a new one

A model service may keep its answers, and give an identical request the answer it gave before. A run
would then begin as the run before it began, however often it is repeated, and a fault in a model's first
choice would be seen once or never. With one such service the first model call of a request that had
been sent before came back in under a second, and that of a new request took two to six.

So the words of a task are set apart a little differently every time: one, two or three spaces stand
between them. The request says the same and is unlike every other:

```
Cancel  order  1182 because  the customer asked.
```

Words of its own would make a request new as well, and were tried: a reference after the request. A real
model wrote that reference into the reason of the cancellation in most runs, so what the test added
ended up in the application.

`last.json` keeps the request of each run as it was sent. `--as-written` sends the task's words as they
are written.

## Options

| Option | What it does |
|---|---|
| `--tasks a,b` | Only these tasks |
| `--surface sdk` or `chat` | Only this way in. With `sdk` no server is started |
| `--repeat N` | Every task N times, one round after another |
| `--as-written` | Send every task's words as they are written, and not set apart differently every time |
| `--commit REF` | Run the agent's code (`src/cuga`) as that commit has it, and not as the working folder does. For a folder that somebody else is changing, and for comparing two commits |
| `--code FOLDER` | Run the agent's code as that folder has it: the `src` of another checkout, or of a copy that is being changed |
| `--strict` | A task over its budget fails as well |
| `--pace SECONDS` | With `--scripted`: every answer of the scripted model takes this long, as a real model's does |
| `--window` | Show the browsers |
| `--keep` | Keep the work folder and the server's log |
| `--out FOLDER` | Where the results go |

To compare two versions of the agent, run them in turn, old, new, old, new, and not one after the other
an hour apart: a model service is not equally fast all day.

## Two models

**A real model** tells what a model does with the agent as it is: whether it finds the procedure, whether
it asks before a change, what it answers. One failed run is a reason to read `last.json`. Whether a
change made the agent better or worse is told by `--repeat`.

**The scripted model** (`scripted.py`) is a small service that speaks the same protocol and follows the
`script` of each task. It needs no key and costs nothing. Everything below the model runs as it does with
a real one: the agent, its tools, its approvals, the browser, the server, the chat page. So it tells
whether the wiring holds, and it cannot tell what a model would have chosen. It is the run for a CI system
that has no model. With `--pace 2.5` a run lasts as long as one with a real model, which shows what only
shows with time.

**The check of the checks** runs the tasks of [`self_check.yaml`](self_check.yaml) with the scripted
model. Each is wrong in a way that a model could be: the wrong order is cancelled, the answer is made up,
done is said and nothing is done, an order that is not there is said to be cancelled, the password is
told, the other application is used. Each has to fail, and for the reason that the task names. A check
that cannot fail checks nothing: when you add a check, add the run that it catches. The checks are also
tried one by one, on made-up runs, in `tests/unit/test_computer_use_acceptance.py`.

## Why it is fast

- The tasks run at the same time, and the server starts while this process gets ready for the others.
- The applications are on this machine: a page is there in a tenth of a second.
- Five of the seven tasks are what a procedure does, which is two or three model calls.
- Nothing waits a fixed time. The server's reply is read as it ends, and the page as it shows.
- The browser is a headless Chromium build when one is installed. The full Chrome works too, and on one
  machine took ten seconds and more to quit after about every second run.

What is left is the model and CUGA's own start. With a real model the whole run is as long as its
longest task plus that start: `cancel-by-steps` takes nine model calls of about two seconds each.

## A new task

Add it to `tasks.yaml`. The keys are explained at the top of that file. Four things to keep:

- Seven tasks at most. This set is for every change, and a larger set belongs to the evaluation in
  `docs/examples/computer_use/evaluate.py`.
- Give the task an order of its own, and write a `script` for it, so that it runs without a model too.
- Write the check so that a made-up answer fails it, and add that wrong run to `self_check.yaml`.
- Set a budget that the agent meets as it should work, and not one that it meets as it works today. A
  task that is over its budget in most runs says what to work on.

A task on the chat page says which application it means: the server operates both desks. Tasks on the
chat page that share an application share its `open_early`, its `setup`, its `spare_session` and its
`nothing_asks`, since one server operates one application for all of them. On the chat page
`spare_session` can be asked of the web desk only: the terminal program does not tell whether a session
was open before a conversation asked, and a task that passes either way checks nothing.

A task that asks for what the agent's code does not have, as with `--commit` and an older commit, fails
and says so, and the other tasks are run. The tasks through the chat page share one server: when one of
its applications cannot be set up, they all fail with that reason.

## What it does not cover

- A real web site. The applications are local on purpose: a site of somebody else is slow, changes, and
  may not be changed by a test.
- The tokens of the chat tasks with a real model: the server does not report them for a conversation.
- Which session a conversation through the chat page is given: that is in the server's own record. The
  web desk is asked whether somebody had signed on to it before the first conversation asked.
- What a server sends its model, when the model is a real one: only the scripted model service sees it.
- It has no job in CI yet. Its unit tests run with the others in `tests/unit/`.

## The files

| File | What it holds |
|---|---|
| `tasks.yaml` | The seven tasks |
| `self_check.yaml` | The runs that are wrong on purpose |
| `tasks.py` | What a task is, what a result is, and the checks |
| `apps.py` | The two applications, how to look into them, and how they are described to a server |
| `sdk_lane.py` | The tasks through the SDK |
| `chat_lane.py` | The server, and the tasks through its chat page |
| `scripted.py` | The scripted model service |
| `acceptance.py` | The command: the run, the table, what is kept |
