# Computer-use agent: real text screens, files and outside packages (milestone M5)

Status: built and measured 2026-12-16 on CUGA v0.4.7 (`5c461f97`). The plan called the milestone
done when the contract checks pass on a driver that reads a stream of characters, and a kind of
environment defined outside the core runs with no change in the core. Both hold. Nothing in CUGA's
shared code changed. The tests number 502 without a browser, 75 of them new, and 62 with one.

## Findings

1. The order desk now runs as a program of its own behind a real character terminal, and the agent
   operates it through characters alone. The profile and the procedures that were written for the
   desk in memory run on it unchanged. A test walks both desks side by side, and after every step
   the terminal gives the agent the same screen as the desk in memory.
2. A team describes an application in files and writes no code: one file for the site, one for
   what is known about its screens, one for each repeatable task. A checker says what is wrong
   with a folder, all of it in one pass but for one case that is told below, with the file and the
   place, and opens nothing to do so. It takes 5 milliseconds.
3. A separate package adds a kind of environment by naming it among its entry points. The core
   never names the package. A test builds such a package, about 90 lines for a pad of notes, and
   the core runs a procedure and single actions on it, with the gate and the contract checks.
4. A real model operated the terminal desk right away: 12 model calls when it took every step, 3
   with the procedure, 4 runs of 4 right. The practice shop of M6, now described in files only,
   gave 3 runs of 3 right.
5. Extending the example to the terminal showed four faults, and each is fixed with a test that
   failed first. The approval policy was found by the application's name alone, so the same
   application under another tool prefix could do nothing that needs an approval. Closing a
   terminal session returned while its program still ran. A program that was slow to start opened
   a session on an empty screen that counted as settled. And two tests failed on a busy machine.

## What exists

| Module | What it holds |
| --- | --- |
| `files.py` | Reading an environment from a folder, the checker, `Problem`, `ConfigError`, credentials by name, writing a drafted procedure into a folder |
| `check.py` | The checker as a command |
| `kinds.py` | The kinds of environment by name: the two that ship, kinds registered in code, kinds that other packages bring |
| `terminal.py` | The terminal kind: the grid of characters, the layout of an application as data, the environment |
| `testing/order_desk_terminal.py` | The order desk as a full-screen terminal program. With `--clock-ms` every screen shows the time on the server, written anew that often |
| `web.py` | Added: the web as a kind that a site names, and the check of its settings |
| `adapter.py` | Added: `ComputerUse.from_folder` |

Importing `cuga` loads none of this. Importing the package loads no kind. The terminal module
opens pseudo-terminals when a session opens, so importing it works on a system that has none.

## An environment in files

```text
order-desk/
  site.yaml            the kind, its settings, the rules, the names of credentials
  profile.yaml         the known states and what actions do in them (optional)
  procedures/
    cancel-order.yaml  one repeatable task per file (optional)
```

These are three of the five levels of configuration in choice C14 of the plan. The kind is code,
and a request is the arguments of one run.

`site.yaml` holds the settings that every kind shares, and beside them the kind's own:

| Setting | Meaning | When left out |
| --- | --- | --- |
| `kind` | `web`, `terminal`, or a kind that a package brings | required |
| `name` | The name of the environment | the folder's name |
| `prefix` | What the names of the environment's tools begin with: `billing` gives `billing_click`. A small letter, then small letters, digits and underscores, 20 at most. One agent that is given two environments of one kind needs it for one of them: their tools would have the same names, and the agent is not made | the kind's own word, such as `web` |
| `rules` | The deployment's hard rules: `read_only`, `free`, `forbidden`, `procedure_approval` | approval at the first change |
| `secrets` | Names of stored values that a model may ask the environment to type | none |
| `settle_seconds` | How long a screen is waited for | 5 |
| `screen_limit` | The most characters of a screen that the model is shown. Since 2026-12-24 a web page that holds more is shown part by part | 6000 |
| `grant_seconds` | How long an approval of a procedure stands | 900 |
| `plans` | Whether the model may send several actions in one call: `screen` for the screen it is shown only, `true` for later screens as well | off |
| `picture_model` | The family of the agent's model, when it is one that reads pictures and answers with positions: `fara`. Only for a kind that gives pictures of its screen: the web. See [16-a-model-made-for-computer-use.md](16-a-model-made-for-computer-use.md) | off |
| `picture_scale` | How many times larger than the page is drawn each picture is sent to such a model, from 1 to 3. For a model that reads small text wrong at the size of the window. Only with `picture_model` | 1 |
| `remember` | How many characters of what earlier screens held stay in the prompt | 1500 |
| `idle_seconds` | How long a session that nobody uses is kept open | 900 |
| `open_early` | Whether the loop that runs the agent opens a conversation's session, before the model is first asked. The model then has no tool to look. Without it the model has that tool, and opens the session when a task needs it | off |
| `spare_session` | Whether one session is kept open before any conversation has asked for it. The conversation that needs a session next is given it at once and does not wait for the application to open, and another is opened for the conversation after it. The application is then reached, and signed on to, before anybody asks | off |
| `most_sessions` | How many sessions with the application may be open at once. Where no place is left, the session that nobody has used for the longest time is closed for the conversation that comes. A conversation that finds every session in use is told so, and the application is not reached | 20 |
| `journal` | The folder in which the record of what is done is kept, so that it outlives the process: a path, taken from the environment's own folder unless it is a whole one. A folder that cannot be made or written is a problem of the file, told when the adapter is made: where the environment's own folder is read-only, as in a container, the path has to be a whole one | in memory |

For the web the kind's own settings are `start`, `allowed`, `sign_in`, `headless`, `minimized`,
`browser`, `quiet_seconds` and `action_seconds`. With `minimized` (and `headless: false`) the browser
has a window that is minimized as soon as a session's page is made: a site that turns away a browser
with no window sees one, and the page goes on as one that is shown. For a terminal they are `command`, `layout`, `sign_in`,
`rows`, `columns`, `start_seconds`, `quiet_seconds`, `react_seconds`, `escape_seconds` and `variables` (the names of the
variables of the server's process that the program needs: it is given a few that any program needs, and no other). `layout` is the parts of a
layout, or the word `plain` for a program that nobody described.

```yaml
kind: terminal
command: [python, -m, cuga.backend.computer_use.testing.order_desk_terminal]
layout:
  field: '^ {2}(\S[^:|]{0,29}):\s?(.*)$'
sign_in:
  user: DESK_USER
  password: DESK_PASSWORD  # pragma: allowlist secret
```

`profile.yaml` holds the signatures and the effect rules, as in M1, and since M7 the masks: what of a
screen nobody but the application is shown ([12-in-the-server.md](12-in-the-server.md)). Its name
and its kind come from the folder and the site. With no profile nothing is known: every screen is new, so every
action that is not a reading asks. A procedure file is the procedure of M3, in YAML or JSON.

A folder is found in three ways: by its path, by its name under `.cuga/environments` of the
agent's folder, or by a name that a package gave it.

```python
from cuga.backend.computer_use import files
from cuga.backend.computer_use.adapter import ComputerUse

use = ComputerUse.from_folder("order-desk", credentials=files.from_environment_variables())
agent = await use.create_agent()
```

No secret belongs in these files. A site names the credentials it needs, and code gives their
values: `credentials` is any function from a name to a value. The one above reads the environment
variable of that name, when the value is needed and not before.

What the caller says stands above what the files say. `settings=` changes settings of the kind
for one run, such as a browser with a window. Any argument of `ComputerUse` can be given too.
Every environment passes through `wrap=` as it is made, which is how the example tells what the
agent does.

## The checker

```bash
python -m cuga.backend.computer_use.check order-desk
# order-desk: ok. order-desk, kind terminal, 7 states, 3 procedures
```

It prints one line for every problem and ends with 1 when there is any:

```text
broken: site.yaml: api_key: a secret does not belong in a file: name it under secrets and give its value in code
broken: site.yaml: the terminal kind has no setting 'api_key'
broken: site.yaml: rows has to be a whole number of 1 or more
broken: procedures/cancel-order.yaml: params: no step uses priority
```

`files.check(folder)` gives the same list to code, and `files.load` and `from_folder` raise
`ConfigError` with all of it. What it finds:

| File | Problems |
| --- | --- |
| `site.yaml` | The file is missing or is not valid YAML. The kind is missing or unknown, and then the known kinds are listed. A rule has a value that does not exist. A key would hold a secret itself, such as `api_key` or `login.password`. A setting that the kind does not have, or one of the wrong sort |
| `profile.yaml` | A signature with no condition. A pattern that is not a regular expression. An effect rule or a mask for a state that has no signature. A mask that names both an element and a pattern, or whose pattern matches the empty text. A profile for another kind than the site |
| `procedures/*` | A step that expects a state the profile does not have. A step with an action the environment does not have. A parameter that no step uses. Two procedures that would get the same tool name. A procedure with no steps |

Every problem is told at once, not the first one only, with one exception: the steps of a
procedure are held against the profile's states and the kind's actions only when `site.yaml` has
no problem and `profile.yaml` can be read, so those problems show in a second pass. Each kind
checks its own settings, and the checker asks it. The core knows the name of one setting of a
kind, `sign_in`: what stands under it are names of stored credentials, and the check for a secret
in a file passes it by. No browser is
started and no program is run. On the practice shop, with 6 states and one procedure of 9 steps,
a check takes 5.4 ms.

## Kinds, and a kind from another package

A kind is a function. It takes the site's own settings and a way to get a stored credential, and
gives a `Source`: `make` gives a new environment for every session, and `aclose` gives back what
all of them share, such as one browser. A kind may carry a second function, `check`, for its
settings.

A kind is looked for in this order: registered in code with `kinds.register`, then the two that
ship, then the entry points of installed packages. A package names its kind, and the environments
it brings, in its own metadata:

```toml
[project.entry-points."cuga.computer_use.kinds"]
notes = "outside_notes_kind:source"

[project.entry-points."cuga.computer_use.environments"]
team-notes = "outside_notes_kind:team_notes"
```

A site then says `kind: notes`, and `from_folder("team-notes")` finds the files that the package
ships. The test writes such a package into a temporary folder with real metadata. It brings a pad
of notes with three actions, one of them destructive. The core lists the kind, checks its
settings through it, passes the contract checks on it, runs a procedure on it by code, and stops
a single destructive action for approval. A test also reads the core's source and finds neither
the package nor its kind named anywhere.

A kind is loaded only when a site asks for it.

## The terminal kind

A character terminal carries no structure. No field has a name on the wire: there are characters,
places for them, and ways of drawing them. The environment does three things.

It starts the program on a pseudo-terminal of its own, in a session of its own.

It keeps the grid of characters that a terminal would show. The grid follows the control sequences
that full-screen programs use: placing and moving the cursor, erasing a part of a line or of the
screen, bold, underline and reverse, a switch to the program's own screen, and a sequence that
arrives in two pieces. Since 2026-12-17 it also follows what curses writes for a terminal of the
xterm kind: a character repeated, characters and lines inserted, deleted and erased in place, and
a part of the screen that scrolls. Since 2026-12-23 it follows what real programs were seen to
write besides: the set of characters that draws lines and corners, inserting in place of writing
over, a character that is two columns wide and a mark that takes no place, and a screen of the
program's own, with the one before it back when the program leaves. A string that a program sends
to the terminal itself is read past whole. The few questions that a program asks a terminal are
answered: where the cursor is, and what the terminal is. Colours are read past, and so is what
changes nothing in the text that is shown: how the cursor blinks, how the mouse and a paste are
reported, how a key with a modifier is sent. What the grid does not know is read past as well, and
counted. The environment says so in the log `cuga.computer_use`, once for a session: such a thing
may have changed what the screen shows. It is about 460 lines of our own. The library that is
usually taken for this has a licence that the project's
policy does not approve.

The grid keeps two things that a screen read row by row does not show. A line that is longer than
the screen is wide runs on into the next row, and the grid notes where it let a line run on, as
every terminal does: the two rows are one line. And a program that writes line after line pushes
the screen up. The rows that leave at its top are kept, the newest 500 of them, as a terminal keeps
them for whoever scrolls back. Only where the whole of the ordinary screen moves up: a part of the
screen that scrolls, or a screen of the program's own, is a screen that the program draws. A
program that clears the screen begins anew, and so does every action.

It reads the grid into the same observation as every other environment. How an application lays
out its screens is data, a `Layout`: the row of the title, where the name of the screen stands
in it, the rows of the message and of the status, what marks the application as busy, what an
option, an entry of a list and a field look like, how a hidden value is shown, and which keys move
to the next field and empty a field. A field can be typed into when its value is underlined. The
defaults fit an application that writes a field as `Label: value`. The order desk needs one line
of layout, shown above.

Since 2026-12-23 every part of a layout can be left out, and `layout: plain` leaves out all of
them: that is the layout of a program that nobody described. Its screen is its text. Its title is
the one the program gives its window, or else the program's name, and that name is also the name
of its screens. The form of a field may match more than once in a line, so that two fields side
by side are two fields: it is then written with no beginning and no end of the line in it.

The five things that every environment provides, on a terminal:

| Thing | On a terminal |
| --- | --- |
| Actions | `type` replaces the content of one field, and is a reading: the application acts on nothing until a key is pressed. `press` sends one key. Until 2026-12-23 the keys were enter, escape, page up and page down, and each counted as a change unless the profile said otherwise. Since then they are the keys of a terminal: enter, escape, tab and back tab, backspace, delete and insert, the four arrows, home and end, the two page keys, F1 to F12, and control with a letter, and a layout adds the keys that its application names. The keys that only move about count as changing nothing, as on the web, escape counts as a move, and every other key as a change unless the profile says otherwise. An arrow key is sent in the form that the program asked the terminal for. Where the cursor stands outside every field, and the program shows it, it is an element of its own with the role `cursor`. It is called "the cursor" wherever it stands, and it holds what stands before it in its line, from where the line begins: the prompt, and what was typed after it. What is typed there goes to the program character by character, so it counts as a change: in a program that takes single keys each character is a command. A text arrives whole, however long: a terminal takes about a thousand bytes in one go on one system and twelve thousand on another, and the rest is sent as the program reads |
| The state, with a version | The grid, read through the layout. A line that ran on into the next row is one line of the text. The rows that left the screen at its top since the last action come first in the text, so an answer that is longer than the screen is read whole: up to 3,000 characters of what left, the newest, and a message says how many lines are not shown. The version rises when the title, the name of the screen, an element, a message or the text changes. A row that the program writes anew by itself, as a clock, does not raise it |
| Settled | The output has been silent for `quiet_seconds`, 0.05 by default, and the status row does not show the busy mark. A row that the program writes anew by itself does not break the silence. After a lone Escape key to a program that reads the keys of the keypad, not before `escape_seconds` have gone by, 1.2 by default: see below |
| Known states | The profile's signatures, on the name of the screen and its title, and on what the cursor holds: a prompt tells the states of a program apart that shows one kind of screen. The profile of the desk in memory recognises the same seven states |
| Open and close | Open starts the program, waits for its first screen, and signs on if that screen has the password field. Close hangs up, for the program and for what it has started, and returns when the program is gone. A program that ends by itself has ended its session: see below |

Typing into a field takes three steps, since a terminal has one cursor: the key for the next
field is sent until the cursor stands in the field, the field is emptied, and the text is typed.
Moving about changes nothing in the application. Text that holds a key is refused, so a key
cannot be hidden in what is typed.

What a terminal cannot tell is that the application has taken a key in. After a key, the
environment gives the application `react_seconds`, 0.25 by default, to write anything at all, and
then waits for the output to go silent. Silence after a key can mean that the key changed nothing.

**The Escape key.** It is one byte, and the same byte begins every arrow and function key. So a
program that reads the keys of the keypad waits after it, to see whether more follows: a second,
as a rule, in the usual library for screens and in the common editor alike. Until then the program
has done nothing with the key, or has only shown that a key is pending. Read a quarter of a second
after the key, the screen was told as unchanged, and the action after it found another screen
than the one it was chosen on. So after a lone Escape to a program that asked the terminal for the
keys of the keypad, no screen counts as settled before `escape_seconds` have gone by. A program
that never asked takes every byte as it comes, and is not waited for. An arrow key is no lone
Escape: its bytes come together. The wait stays within the time a screen has to settle: where that
is shorter, the screen is told as one that may still change.

**A program that ends.** A program on a terminal ends when it is left, and that is no loss of its
session: the user may have asked for just that. The action after which it ended returns the last
screen, marked as the last one (`ended`). It is settled, it is read as every screen is, so that it
is recognised as before and a profile hides in it what it hid before, and nothing on it can be
typed into. A message says how the program ended: "The program has ended.", with its exit status
when that is not 0, or with the signal that ended it. The line is hung up at once. An action that
is chosen on the last screen sends nothing and is answered with a new session. A program that
ended while nobody was reading is found so by the next action, which is told that the application
ended its session, and not that the session was lost. And a new request of the user finds the
program started anew, and is told so.

A program that ends before it showed a first screen opens no session, and what is raised says
how it ended and the last thing it said. A program that ends when its sign-on is sent has refused
the sign-on: the next try counts against the account like the first, so it is kept from being
tried again as a refused sign-on is.

**A line that the terminal edits.** Where a program leaves the editing of a line to its terminal,
the terminal holds a line of so many bytes and no more: 1,023 on one system and 4,095 on another,
both measured. A longer line is never handed on by the first, and is cut and handed on by the
second. A command that is cut is another command, so a text that cannot fit is refused, and
nothing of it is sent: by itself, or after what was typed at the cursor since the last key, which
stands in the same line. A program that reads its keys itself, as every program that draws its
screen does, has no such limit.

Nor does a terminal tell why a row was written. A screen with a clock is written to again and
again while nobody does anything. So the environment notes which rows the program writes anew by
itself. A row is such a row when the program rewrote it while no key was being answered: from the
second time that only its numbers were other ones and it grew no longer, and else from the third
time at about its length, two characters more or fewer. Text that only grows is still being
written, and text of another length is other words. What is sent begins a new turn, and the times
are counted within one turn: a count that goes up by one with every key is content. While a key is
being answered nothing is counted, since what is written then is the answer, and a row that holds
other words after it is known no more.

Three things follow for such a row. It is no answer to a key: the wait for the application's
answer goes on. The screen is as quiet with it as without. And a reading that differs from the
last one only in such rows is the same screen, with the same version and the same digest: an
action that was chosen before the clock went on is taken, and an approval holds while it goes on.
Any row can be such a row: a line of the text, the title, the message, the value of a field. A row
with a place to type in never is, since what stands there is what was typed. What names the screen
and its elements has to stay as it was: a row that names the screen anew, or an element, is
another screen each time. The lines of the text that change by themselves are told with the
screen, under "Changes by itself, and is not waited for", as on the web. A title, a message and a
value are read where they stand, and are not told a second time there: a profile may hide one.

The rule is the one of the web environment ([07-web.md](07-web.md)), kept for the rows of a screen
where that one is kept for the elements of a page. A row stays where it is from screen to screen,
so a clock that was seen going on one screen is known on the next.

The start is different. A program takes longer to start than to answer a key, so the first screen
has a limit of its own, `start_seconds`, 10 by default. A program that has shown nothing by then
opens no session: an empty screen is not its first screen.

A secret that the environment typed is taken out of everything it reads afterwards, as on the web.
A field that shows only the mark for a hidden value has no value.

## Numbers

On the order desk as a terminal program, medians of 10 sessions on one laptop:

| What | Time |
| --- | --- |
| Open, with the sign-on: start the program, type two fields, press enter | 539 ms |
| Type into a field: move, empty, type | 107 ms |
| Press a key | 55 ms |
| Close | 2 ms |

A key costs the 50 ms of silence that makes a screen count as settled, and typing costs it twice.
About half of the time to open is the start of the Python program, and the rest is the sign-on.

## With a real model

GLM-5.3-Flash, the one model allowed for these runs, through the example. Every answer was right,
and every run had one approval.

| Application | Way | Model calls | Seconds | Tokens read |
| --- | --- | --- | --- | --- |
| The order desk on a terminal | the model takes every step | 12, 12 | 20.7, 17.0 | 19,556 and 19,612 |
| The order desk on a terminal | the procedure | 3, 3 | 10.0, 8.4 | 5,247 and 5,235 |
| The practice shop, from files | the model takes every step | 14 | 36.0 | 33,593 |
| The practice shop, from files | the drafted procedure | 3, 3 | 14.0, 13.0 | 5,758 and 5,749 |

On the terminal, the program's own record showed one cancellation after each run. On the shop,
code read the total from the page, and the model's answer gave the same total. The second run of
the shop's procedure was in a browser window.

The seconds are the agent's. They leave out the time a person takes to answer, and the pause that
the example makes after every action so that a person can follow. On the shop the example had
counted those pauses in at first: 8 seconds in each of the first two runs and 4 in the third.

The numbers on the terminal match the desk in memory in M3: 12 to 13 calls step by step, 3 with
the procedure. The model's instructions are the same as on the other kinds.

## Faults found on the way

The example's own check runs its nine cases in one process. Its first run with the terminal
failed, and what followed from that:

1. **The approval policy was found by the application's name alone.** The desk on text screens
   and the desk on a terminal share a name and have different confirm tools. The second adapter
   found the first one's policy, saw that it guards another tool, and refused every action that
   needs an approval, with the words "approvals are switched off". That refusal is the rule
   working: a policy that does not guard the confirm tool must not count. The id was wrong. It now
   holds the name and the tool. A deployment that changed a tool prefix would have met the same.
   Nothing released wrote the earlier id. A database from the earlier code of this branch keeps a
   policy under it that nothing reads any more, and a pull request for this work has to say so
   under "Data migration".
2. **Closing a terminal session returned while its program still ran.** A caller that ended its
   event loop next left the program to itself, and a program that does not heed a hang-up stayed
   for good: one was found running after the test. Close now returns when the program is gone,
   and ends it after one second if it has not ended. A session that could not be opened leaves
   nothing behind either.
3. **A program that was slow to start opened a session on an empty screen that counted as
   settled.** The first screen had the same time limit as any screen. The sign-on was then
   skipped, since no screen showed a password field. Reproduced with a program that draws after
   0.6 seconds: no elements, settled. The start now has its own limit, and silence at the start
   opens no session.
4. **Two tests failed on a busy machine.** They gave the whole session 0.2 seconds to settle, to
   see a busy application reported quickly, and the program's start crossed that line. This is
   how fault 3 was found: the rule-breaking run reported two rules caught by tests that have
   nothing to do with them. With 20 busy processes on 10 cores the earlier tests failed 1 run of
   3 and the new ones 0 of 3.
5. **On a screen with a clock every action that a model chose was refused.** Found on 2026-12-22
   with the practice program, which can now show the time on the server on every screen. Each
   time the clock went on the screen was another one, so the screen that an action was chosen on
   was never the screen any more. With a clock that ticks once a second, a key that came 1.8
   seconds after the screen was shown was refused 4 tries of 4. With one that is rewritten fifty
   times a second it was refused too, every key was waited for during the two seconds that a
   screen has to settle, and the screen came back as not settled: typing into the second field of
   a screen took 6.0 seconds, and takes 0.17. A tick also counted as the application's answer to a
   key. With a real model, four tasks on such a terminal failed 8 runs of 8: 50 of the 52 keys and
   texts that the model chose were refused, a procedure asked the user four times for one approval
   that never held, and with the fast clock a procedure never began, since the application "has
   not settled". With the rule above they pass 16 runs of 16: by steps in the 11 model calls that the
   task takes, with no action refused, and by the procedure in 3 calls with one question to the
   user. What is not covered: the first two seconds of a session, before a clock has been seen to
   go twice, where an action is refused once and chosen again; a program that draws a screen anew
   in more than one piece, after which its clock has to be seen going again; a counter that
   still counts when the wait for a key is over, which is taken for a clock from then on. And,
   found on 2026-12-24: a tick that is read from the program together with the answer to a key
   that changes no row. The answer is not counted then, and the key waits for as long as an
   application is given to react, a quarter of a second by default. Nothing is read wrongly, and
   nothing tells such a piece of output from a tick alone. The test of that rule measured time,
   with one and a half seconds to react and a clock that never rests, and failed for it once in
   CUGA's unit job. Its clock rests around the answer since the same day:
   [17-long-pages.md](17-long-pages.md), "What else the last runs showed".

One line of wording changed too. A person who is asked for approval read "The screen says:
Checkout: Overview Read so far: total=25.90." The first sentence now ends before the next begins.

## Breaking the rules on purpose

Each rule of the files, the kinds and the terminal was broken in a copy of the code, one at a
time, and the tests were run. All 44 changes were noticed, each by a test about that rule. Among
them: a secret in a file is not pointed out; a profile for another kind passes; two procedures get
one tool name; a kind is not asked about its settings; a control sequence in two pieces is written
out as characters; an action for an old version of the screen is sent; a busy application counts
as settled; a refused sign-on opens a session; a typed secret comes back with the screen; a key is
hidden in typed text; text is typed wherever the cursor stands; closing returns while the program
runs; a silent program opens a session.

The rule for a row that is written anew was broken in the same way on 2026-12-22: 46 changes,
each noticed by a test of that rule. Among them: one rewriting is enough; text that grows counts; a
count that moves with every key is taken for a clock; what answers a key is counted; an answer
that moves the clock on with it is taken for the clock; a place to type in is taken for one; a row
that names an element anew is the same screen.

## Decisions taken while building

| Decision | Why |
| --- | --- |
| The layout of an application's screens is data in the site's file | A terminal has no structure of its own, and a new application must not need code |
| A grid of our own, not a library | The need is small, and the usual library's licence is not approved |
| A field can be typed into when it is underlined | It is how the application itself tells a person where to type |
| Typing moves the cursor with the application's own key for the next field | Nothing else is sure to reach a field on every terminal application |
| The start of a program has its own time limit | It measures another thing than a screen that settles after a key |
| Close waits for the program to be gone | A caller may end its event loop next |
| A kind is a function, with its check as an attribute | The smallest thing a package can bring; the core needs no base class from it |
| The kind's own settings stand at the top of `site.yaml` | One flat file to read; the core passes on what it does not know, and the kind refuses what it does not have |
| A key that would hold a secret is a problem of the file | A credential in a file is found before it is used, not after it leaked |
| The checker tells every problem at once | A person fixes a file in one pass. The steps of a procedure are the exception: they are checked once the two other files are right |
| The approval policy's id holds the name and the confirm tool | Fault 1 |
| A row that changes by itself is known by what the program does to it, and there is no setting for it | A terminal carries no word of why a row was written, and a list of such rows would have to be kept for every screen of an application. Fault 5 |
| What is written while a key is being answered is never counted towards it | It is the answer. A screen that is drawn in three pieces would else be three rewritings of every row |

## On real programs, 2026-12-23

Until then the terminal kind had run on the order desk and on the small programs of its tests. It
was now tried on programs that were not written for this project: the ones a system has.

**The trial.** Each program was run twice with the same keys: on the grid, and inside the terminal
multiplexer of the system, whose own copy of the screen is the reference. After every step the two
screens were compared row by row, and every control sequence that the program wrote was counted.

| Program | Screens compared | What differed before the changes | After them |
| --- | --- | --- | --- |
| An editor, in its two ways of working: opened, moved in, numbered, a line deleted, a line opened, the window split, half a page down | 17 | Nothing in the text | Nothing |
| A smaller editor: text typed into the middle of a line, pages turned, a line cut | 7 | The typed words stood over the words of the line, where they should have pushed them along | Nothing |
| A pager, and the manual in it: pages, the end, the start, a search | 11 | Nothing | Nothing |
| A database's command line: answers that scroll the screen | 5 | Nothing | Nothing |
| A program that draws a box with the line-drawing characters | 3 | The frame was read as the letters l, q, k and x | Lines and corners |
| A list of processes that redraws itself every second | 3 | Nothing but its numbers, which are other ones each time | The same |

The reference is an old version of its program and shows a character outside ASCII as a control
byte. On the rows where that made the two differ, the grid holds the character that the file holds.

**What was found.** Three faults, and two more that reading the programs' output showed.

1. The set of characters that draws lines was read as letters: every frame around a form was
   noise.
2. Inserting was not followed. An editor that types into the middle of a line switches the
   terminal to inserting, and what it wrote stood over what was there.
3. A sequence that says how a key with a modifier is sent was taken for the one that says how
   characters are drawn. An editor writes it when it starts, and it switched underline on for
   everything after it. The text was the same. But underline is how a field is known, so a whole
   screen could have been read as fields that can be typed into.
4. A string that a program sends to the terminal itself was drawn as text. The editor that wrote
   one drew over it at once.
5. A program asks the terminal where the cursor is and what kind of terminal it is, and got no
   answer.

The nine programs wrote 49 kinds of control sequence. After the changes the grid knows every one:
it acts on it, or knows that it changes nothing in the text.

**What a model can do with such a program.** The keys of a terminal, and the place where the
cursor stands: the table of the five things above says how. With `layout: plain` three tests do
real work through real programs, where the system has them:

| Program | What the test does | What it checks |
| --- | --- | --- |
| A database's command line | Types a question at the prompt, sends it, then a change, then a question that is longer than the screen is wide | The count on the screen, the row in the database file, and the long question as one line, in the text and in what the cursor holds |
| An editor | Deletes a line, opens a new one and types it, leaves typing, presses Escape where there is nothing to leave, turns the page, saves and leaves | The screens on the way, that the screen after Escape is the one that stays, that the end of the program is told, and the file on disk |
| A pager | Turns a page, searches, goes to the end | The first row of each screen |

**Then the real model, on the same programs.** The trial reads screens. What is told about them
is another matter, and a model that did real tasks showed where that was wrong. The tasks: a count
asked of a database, a question about one order, a change with a reading back, the same count
with every approval asked for, a line changed in a file with an editor, saved, and the editor
left, and a line found in a long file with a pager.

6. **A program that was left was told as a lost session.** The model saved the file and left the
   editor, as the user had asked. The key that did it was told as one whose screen had not settled.
   The call after it found no session, said that the key may or may not have arrived, and that the
   user has to check before the next change, and put the model in front of the editor started
   anew. The model then asked for approvals with words of its own, which were refused as they
   should be, and the run ended on an error of the model service. The file had been right all
   along.
7. **A lone Escape was told a second too early.** The model pressed Escape first, as models do in
   an editor. The editor shows the key in a corner and takes it away a second later, when it is
   sure that no longer key follows. The screen with the corner was the one that was read, so the
   action after it was refused: the screen had changed. Two of nine model calls went that way. A
   program written with the usual library for screens showed the worse half: there the key does
   nothing for a second, and was told as a key that changed nothing.
8. **A person was asked about the Enter key and not shown the line it sends.** With every approval
   asked for, the request for the Enter key held the first line of the screen and nothing of the
   prompt.

Looking on from there, without a model:

9. **A long text arrived cut.** What is typed was written to the terminal in one go, and what the
   terminal did not take was never looked at. One system takes 1,022 bytes and another 11,776.
10. **A long line where the terminal edits the line** is cut by one system at 4,095 bytes and
    handed on, and never handed on by another above 1,023.
11. **A line longer than the screen is wide was two lines.** A command of 130 characters was read
    as two lines, with the word at the fold as two words: `'cancel` and `led'`.
12. **An answer longer than the screen lost its beginning.** Forty lines on a screen of 24 rows
    were read as the last 23, without the line that had asked for them.

Three smaller things came with these. The place of the cursor was named by the words before it,
so its name changed with every character typed, and a reply repeated what the model had just
typed: it is called the same now, and holds those words. A reply ended a message that an
environment words with two full stops. And a locator that can name what its element holds would
have changed the digest of every procedure, and left every run that had paused before an upgrade
where it stood: a locator that names no value is written as it was, and a test holds the digest
of a definition that was written before.

After the changes, each task was run twice with the real model, every run from files as they
were first:

| Task with the real model | Runs right | Model calls in a run | Tokens read in a run | What code checked besides the answer |
| --- | --- | --- | --- | --- |
| How many orders are open, asked of the database | 2 of 2 | 3 | 4,110 | Nothing was changed |
| Who ordered one order, and what | 2 of 2 | 3 | 4,300 | Nothing was changed |
| Set one order to cancelled, and read it back | 2 of 2 | 5 | 8,560 | The file of the database: that order is cancelled, and no other row changed |
| The count of cancelled orders, with every approval asked for | 2 of 2 | 5, and the user was asked twice | 9,350 | Nothing was changed. The request for the Enter key held the line that the key sends |
| Change a word in the first line of a file with the editor, save, and leave | 2 of 2 | 5 | 8,300 | The file on disk: its first line, its three lines, and no file that an editor leaves behind |
| What line 150 of a long file says, with the pager | 2 of 2 | 2 | 3,020 | Nothing was changed |

The editor task took 8 model calls and ended on an error before the changes, 9 with the end of the
program told and Escape still read too early, and 5 after both.

**Breaking the new rules.** 89 lines that carry a rule of these changes were broken on purpose,
one at a time. 83 were noticed at once by a test. Of the six that were not, four got a test that
notices: inserting into a row that had run on, a row that the layout sets apart after one that ran
on, a secret that stands across two rows, and that the line is hung up with the last screen. One
was the first of two checks for a program that ends when its sign-on is sent: the two became one,
with a test for the case that only the first had covered. And one decided nothing, and was taken
out. The same run found one more that decided nothing, and it was taken out as well.

**On another system.** The tests of the terminal ran in CUGA's container image as well, where
three things differ: what a terminal takes in one go, the longest line it holds, and what its
side of the line gives once the program has ended. 356 tests pass there: those of the terminal, of
the steps of a model, of the screen and of the profile. Three are skipped: the image has neither
the editor, nor the pager, nor the database's command line.

## Limits

- **Unix only.** The terminal kind needs pseudo-terminals. On Windows its tests are skipped. The
  module loads nothing of them before a session opens, and opening one there fails with a message
  that says why. That was read in the code, and not run on Windows.
- **No controlling terminal.** The program gets a terminal on its input and output, in a session
  of its own, and that terminal is not made the session's controlling one. A program that opens
  the controlling terminal by its device name does not find one.
- **Not all that a terminal can do.** The grid follows what nine real programs wrote on
  2026-12-23, and what curses writes. Colours are read past. Tab stops stand every eight columns,
  whatever a program sets. What the grid does not know is counted and told in the log, and until
  2026-12-23 nothing said so.
- **A line is one option, one entry, or fields.** Two fields side by side need a form of a field
  that fits both, in the layout.
- **Typing at the cursor asks first, where approvals are on.** The environment cannot tell a prompt
  that takes a line from a program in which every key is a command. A profile says where typing
  at the cursor changes nothing, and it can tell prompts apart by what the cursor holds.
- **A program that ended while nobody was reading** is found so by the next action, and its last
  screen is not shown. A program that goes on for a moment after its last word, and then ends, is
  such a one: the action is told as done, with the screen as it stood.
- **A screen that changes once more, later than it is waited for,** makes the next action one for
  another screen. It is refused, and the screen as it is now is shown: one call of the model.
  The Escape key was the common case, and is waited for.
- **A program that shows nothing until it is typed to opens no session.** Silence from a program
  that was just started is taken to mean that it has not started.
- **A line is held whole where the terminal let it run on.** A program that folds a line by
  placing the cursor in the next row, and not by letting the terminal wrap it, gives two lines.
  The command lines of the database and of the two shells that were looked at let the terminal
  wrap.
- **Texts typed one after the other into one line of a terminal that edits the line** are added up
  from the last key on. The keys that take from a line are not followed, since which keys those are
  is the program's to say: any key begins the count anew, and after one it can be too low.
- **A cursor that moved between two places with the same words before it,** as the first column of
  two lines of an editor, is the same screen: no reading tells where the cursor stands. What was
  chosen or approved before such a move is taken at the new place.
- **What has left the screen is kept since the last action only,** and on the ordinary screen
  only. A reading tells 3,000 characters of it, the newest, and says how many lines it leaves out.
- **A terminal that sends key by key.** One that sends a whole screen at once is another kind of
  environment, and is not built.
- **No business application on a terminal was tried.** The machine this was built on has none.
  The real programs of 2026-12-23 are general ones: two editors, a pager, the manual, a
  database's command line, a list of processes.
- **A slow answer with no busy mark.** An application that begins its answer later than
  `react_seconds` and shows no mark is read too early. The next action then finds a newer version
  of the screen and is refused, so nothing goes to a screen that was not seen. A deployment with
  such an application raises `react_seconds`.
- **A pause in the middle of drawing** that is longer than `quiet_seconds` gives a screen that is
  half drawn and counts as settled. A deployment with such an application raises `quiet_seconds`:
  `react_seconds` counts only until the first output has come.
- **The real model ran each case once or twice.** The counts say that it works, not how often.
- **One real application.** The shop is a public practice site, and its orders are kept nowhere.
  No application that keeps data on a server was tried, apart from this project's own order desks.
- **Entry points were tested with metadata written by the test**, not with a package installed by
  a package manager.

## Spent on the real model

About 95,000 tokens read and 3,800 written, in 7 runs. On 2026-12-23, on real programs: 150,946
tokens read and 33,629 written, in 21 runs with 90 model calls. 12 of those runs are the table
above. The other 9 came before the changes or between them, and are how the faults were found.

## How to run

```bash
# The tests of this milestone: files, an outside package, the terminal, a row that is written anew
uv run pytest tests/unit/computer_use/test_files.py tests/unit/computer_use/test_outside_package.py \
  tests/unit/computer_use/test_terminal.py tests/unit/computer_use/test_terminal_changing.py

# The order desk on a terminal, by hand: clerk / open-sesame
uv run python -m cuga.backend.computer_use.testing.order_desk_terminal

# The agent on it, with no key
cd docs/examples/computer_use && uv run --project ../../../ python main.py --screen terminal

# Check a folder
uv run python -m cuga.backend.computer_use.check FOLDER
```
