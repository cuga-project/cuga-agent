# Operate an application through its screens

A `CugaAgent` can use an application the way a person does: it reads the screen, takes one action,
and reads the screen again. Use this for an application that has no API you can call. Where there
is an API, give the agent tools instead: a tool call is faster and cannot misread a page.

This is experimental. The files that describe an application, the settings and the names that
code imports may change in a later release. Read [what it does not do](#what-it-does-not-do)
before you give it real work.

Two kinds of application are built in:

| Kind | What the agent operates | Needs |
| --- | --- | --- |
| `web` | A web application, in a browser page | Chromium: `uv run playwright install chromium` |
| `terminal` | A program on a character terminal | Pseudo-terminals, so not Windows |

The agent does not look at pictures. It reads what the page or the terminal holds: the title, the
messages, and every element with its role, its name and an id, such as `[e12] button "Find"`.

To see it run before you read on, start the example. It needs no model and no key:

```bash
cd docs/examples/computer_use
uv run --project ../../../ python main.py
```

[The example's README](../examples/computer_use/README.md) shows the other ways to run it, also
with a real model and in CUGA's chat page.

## How it works

1. You describe the application in a folder of three kinds of files. None of them is code.
2. The agent is given that folder. It gets one tool per kind of action: on the web `web_click`,
   `web_type`, `web_choose`, `web_press` and `web_back`.
3. Before every model call the agent is shown the screen as it is now. The model answers with one
   action, the action is taken, and the next call shows the new screen.
4. An action that may change something is not taken at once. The agent stops and asks the user,
   as CUGA does for any tool that needs approval. It goes on when the user agrees.
5. A task that is always done the same way can be written down as a procedure. The model starts
   it with one call, and code takes its steps.

An agent that is given an application calls its tools natively and one per step. That holds for
its other tools too.

## Describe your application

Put the folder under `.cuga/environments` of the folder you start from:

```text
.cuga/environments/order-desk/
  site.yaml            which kind it is, where it starts, how it signs in, the rules
  profile.yaml         which screens are known, and which actions change something (optional)
  procedures/          one repeatable task per file (optional)
```

A `site.yaml` for a web application:

```yaml
kind: web
start: https://desk.example/
sign_in:                   # leave out when there is no sign-in page
  user_field: User         # the two fields and the button, as the page names them
  password_field: Password
  button: Sign on
  user: DESK_USER          # the names of two environment variables: no secret is written here
  password: DESK_PASSWORD  # pragma: allowlist secret
  sign_out: Sign off       # the button that ends the session, when there is one
```

For a program on a terminal, `kind: terminal` and `command: [the, program, and, its, arguments]`.
With `layout: plain` the agent operates a program that nobody described: it reads the screen as
text, presses the keys of a terminal, and types where the cursor stands. A `layout` of your own
says where the title, the messages and the fields of your application stand, and gives the agent
fields with names.

Five things to know about a program on a terminal:

- The agent reads the whole answer to its last action, also the part that has left the screen at
  its top, up to a length. A line that is longer than the screen is wide is read as one line.
- A program that is left has ended, and the agent is told so with the program's last screen. It is
  started anew when the agent acts again, or when the user asks for something more.
- The place where the cursor stands holds what stands before it in its line: the prompt, and what
  was typed after it. A person who is asked about a key is shown that line.
- After the Escape key the agent waits 1.2 seconds where the program reads the keys of the keypad:
  such a program acts on the key only then. `escape_seconds: 0` in `site.yaml` for a program that
  acts at once.
- The program is not given the variables of the process that starts it: a server keeps its model
  keys and the stored values of its applications there. It is given `PATH`, `HOME`, `USER`,
  `LOGNAME`, `SHELL`, `LANG`, the `LC_` variables, `TZ` and `TMPDIR`, and the variables that
  `variables: [NAME, ...]` in `site.yaml` names. It runs as the user of that process: with a
  shell as the program, the agent can do what that user can, one command at a time.

Check the files before you use them. Every problem is told with its file and its place:

```bash
uv run python -m cuga.backend.computer_use.check order-desk
# order-desk: ok. order-desk, kind web, 1 state, 0 procedures
```

### The settings of `site.yaml`

| Setting | Meaning | When left out |
| --- | --- | --- |
| `kind` | `web` or `terminal` | required |
| `name` | The name of the application, as the agent and the user are told it | the folder's name |
| `prefix` | What the names of the application's tools begin with: `billing` gives `billing_click`. One agent that is given two applications of one kind, such as two on the web, needs it for one of them | the kind's own word: `web`, `terminal` |
| `rules` | What needs no approval and what is never done: see [What the agent asks before](#what-the-agent-asks-before) | changes ask |
| `secrets` | Names of stored values that the model may ask to have typed: it writes `secret:NAME`, and code types the value. Where the application shows a typed value back, it is taken out of the screen before the model reads it. A value of fewer than four characters is the exception: so short a text would take out half the screen, so it stays, and the model reads it there | none | <!-- pragma: allowlist secret -->
| `settle_seconds` | How long a screen is waited for after an action | 5 |
| `screen_limit` | The most characters of a screen that the model is shown. A web page that holds more is shown part by part | 6000 |
| `idle_seconds` | How long a session that nobody uses stays open | 900 |
| `most_sessions` | How many sessions may be open at once: see [Run it for real](#run-it-for-real) | 20 |
| `journal` | The folder in which the record of what was done is kept: see [Run it for real](#run-it-for-real) | in memory |
| `open_early` | The session is opened before the model is first asked, so its first call can be an action. For an agent whose requests nearly all need the application | off |
| `spare_session` | One session is kept open before anybody asks, so that a new conversation does not wait for the application to open. The application is then reached before any request | off |
| `plans` | With `screen` the model may take several actions in one call on the screen it is shown, such as the fields of a form and then its button. Each of them is checked and asked about as a single action is, and the one that leads to another screen is the last. Fewer model calls on forms. Tried with one model, on the web | off |
| `picture_model` | The agent's model is one that was made for computer use: it is sent pictures of the page and answers with positions in them. The value names its family: `fara`. See [A model that reads pictures](#a-model-that-reads-pictures). Web only | off |
| `picture_scale` | How many times larger than the page is drawn each picture is sent to such a model, from 1 to 3. A model that reads small text wrong reads a larger picture right, and every call takes longer. Only with `picture_model` | 1 |

The web kind adds `start`, `allowed` (other sites that the session may open: it opens none besides
the one of `start`), `sign_in`, `headless` (`true` when left out: no window), `minimized` and
`browser` (how the browser is started, for example `{channel: chrome}` for the Chrome that is
installed), and two folders, each a whole path: `uploads`, whose files the agent may give a page
that takes a file, and `downloads`, in which a file that a page gives is kept. With neither, a file
field cannot be used and a file is not kept, and the agent is told so. The names of the files
under `uploads` are told to the model: put there what the agent may send, and nothing else. The
terminal kind adds `command`, `layout`, `sign_in`, `rows`, `columns` and `variables`.
[The design page on files](../design/computer-use-agent/08-terminal-and-files.md) has every setting.

## What the agent asks before

Every action has one of five classes:

| Class | What the action does | Asked before? |
| --- | --- | --- |
| `read` | Changes nothing: typing into a field, turning a page, moving with the arrow keys | no |
| `navigate` | Moves to another place and changes no data | no |
| `write` | Changes data | yes |
| `destructive` | Changes data in a way that is hard to undo | yes |
| `leave` | Acts outside what the session may use. No built-in action has this class: a profile gives it | yes |

With no `profile.yaml` nothing is known about the application. Every click and every key that may
send something then counts as a change, and the agent asks before each one. A profile names the
screens and says what an action does there. This one is enough to begin with: every page of the
site is one state, a link only moves, and so does the button "Find". Every other button still asks.

```yaml
signatures:
  - state: desk
    address: {pattern: 'https://desk\.example(?:[/?#].*)?'}
effects:
  - {state: desk, action: click, target: {role: link}, effect: navigate}
  - {state: desk, action: click, target: {role: button, name: Find}, effect: navigate}
```

A profile is your word about the application, and nothing checks it. What a rule calls `navigate`
is done without asking, in a read-only run too. Where a link changes something, as a link that
deletes or cancels does, do not give every link this rule: name the links that only move, as the
button is named.

The rules of the site stand above the profile:

```yaml
rules:
  read_only: true          # nothing is ever changed, whoever agrees
```

```yaml
rules:                     # never ask: every class is free, and nothing outside the site is done
  free: [read, navigate, write, destructive]
  forbidden: [leave]
```

Two things hold whatever the rules say:

- After a change whose outcome nobody knows, for example because the connection was lost in the
  middle of it, the next change asks first. The user is told what is not known.
- Where CUGA's policies are switched off, nothing that needs approval is done. The agent says so.

An application of the older kind asks in a box of the browser's own before it deletes or cancels:
"Are you sure?". The agent is shown such a question as a screen with its two answers. Answering
"OK" is a change and is asked before like any other, and the person who is asked reads the
question. Answering "Cancel" changes nothing and asks nobody. A profile can name a question that
it knows, by what it asks, and say what its answer does:

```yaml
signatures:
  - state: asks-to-delete
    address: about:question          # every question of a page stands here
    message: {pattern: 'The page ".*" asks: "Delete customer [0-9]+\?"'}
effects:
  - {state: asks-to-delete, action: click, target: {role: answer, name: OK}, effect: destructive}
```

A procedure then answers that question in a step of its own, and stops at a question it does not
know.

A program on a terminal that nobody described shows one kind of screen, and asks at its prompt.
What stands before the cursor tells its states apart. A profile picks an element by what it holds
with `value`, as it picks one by its role and its name:

```yaml
signatures:
  - state: asks-to-delete
    has: [{role: cursor, value: {pattern: 'Delete order [0-9]+\? \[y/N\]'}}]
effects:
  - {state: asks-to-delete, action: type, effect: destructive}
```

To keep something of a screen from the model, the record and the person who approves, add
`masks` to the profile. [The example's README](../examples/computer_use/README.md) shows how, and
how to get a first procedure from a run that went well. A mask does not hide the title or the
address of a screen, since the screens are recognised by them: what stands there is shown as it
is.

## In your own agent

By name, when the application needs nothing else from your code:

```python
from cuga import CugaAgent

agent = CugaAgent(environments=["order-desk"])   # a name, a path, or a ComputerUse object
result = await agent.invoke("What is the status of order 1183?", thread_id="customer-4711")
```

A conversation is named by its `thread_id`, and has a session of its own, with its own cookies. A
call with no `thread_id` is a new conversation each time, with a new session: `result.thread_id`
names it.

To answer an approval, and to read what was done, keep the object that operates the application:

```python
import datetime

from cuga.backend.computer_use import files
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType

use = ComputerUse.from_folder("order-desk", credentials=files.from_environment_variables())
agent = await use.create_agent()

thread = "customer-4711"
result = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id=thread)

config = {"configurable": {"thread_id": thread}}
while (await agent.graph.aget_state(config)).next == ("WaitForResponse",):
    request = use.pending(thread)                # what the agent wants to do, written by code
    approved = input(f"{request.summary}\nApprove? [y/N] ").strip().lower() == "y"
    answer = ActionResponse(
        action_id="tool_approval",
        response_type=ActionType.CONFIRMATION,
        confirmed=approved,
        timestamp=datetime.datetime.now().isoformat(),
    )
    result = await agent.invoke(None, thread_id=thread, action_response=answer)
    if not approved:
        await use.deny(thread, by="the user")    # so that the refusal is on record

print(result.answer)
await use.aclose()                               # closes every session, and the browser
await agent.aclose()
```

What the user is asked looks like this. Code writes it from the screen, not the model:

```text
On "Order desk: confirm" (desk): click on "Cancel the order". The screen says: Cancel order 1182
for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data.
```

| Call | What it gives |
| --- | --- |
| `use.pending(thread_id)` | The request that waits for the user, or `None` |
| `use.audit(thread_id)` | Everything that was done in the conversation: each action, its screen, who allowed it, what came back |
| `use.open(thread_id)` | Opens the session now, before the first request, and raises what stopped it |
| `use.close(thread_id)` | Closes the conversation's session |

## A model that reads pictures

Some models were made for computer use. Such a model is sent a picture of the screen and answers
with a position in it, such as a click at (640, 212). It calls no tool. To let one operate an
application, say so in the application's `site.yaml` and give the agent that model:

```yaml
kind: web
start: https://desk.example/
picture_model: fara        # the family of the model. Off when it is left out
picture_scale: 1.5         # send each picture this many times larger. 1 when it is left out
```

```python
agent = CugaAgent(model=the_model_that_serves_fara, environments=["order-desk"])
```

Everything else is as with every model. Each position is turned into the element that is there
before anything is decided, so the rules, the approval and the record are the same ones. What the
user is asked to approve reads the same. A click where nothing is does nothing: the model is told
so and is shown the page again.

What is different:

- It operates one application, on the web, and calls neither a procedure nor a tool of your own.
- It sees what the browser's window shows, and turns the page to see more.
- What is kept out of the text of the page is kept out of its pictures. While the page may show
  a stored secret, and where a mask hides words of the page, no picture is given and the model
  is told the page in words. A frame of another site and an element that a mask hides are
  painted over. What a page only draws is in the picture and in no text: a photograph, a
  drawing, and anything that is written in one. A mask cannot hide that.
- A browser shows the list of a choice outside its page. When the model clicks a choice, the
  list is drawn into its next picture, and a click on a row chooses.
- The CUGA server does not take such an application yet.

What to expect of such a model. Fara1.5-9B, served on a laptop, did 21 of 26 runs of the
example's thirteen tasks right, on 2026-12-24. Three things came from the model and not from the
agent:

- It misread small text: order 1184 as 184, and a name with one letter missing. With pictures
  1.5 times larger it read both right, and every call took a little more than twice as long.
  That is what `picture_scale: 1.5` is for. The page is drawn as it is, and only what the model
  is sent is larger. It did not get more tasks right in all with it: 11 of 13, as without.
- It clicked "Sign off" in the middle of a task, three times. The user was asked each time: a
  click that no rule of the application names is asked for. Do not approve for such a model what
  you did not ask for.
- A call took 15 seconds on that laptop, and a task 20 seconds to six minutes.

`python main.py --way pictures` in [the example](../examples/computer_use/README.md) runs
without a model and without a key, with a stand-in that answers in Fara's words. The same page
says how the model itself is served and run.
[The design page](../design/computer-use-agent/16-a-model-made-for-computer-use.md) has the rest.

## In the CUGA server

Name the folder in the settings. The server's agent then operates the application, and the chat
page asks for the approvals:

```toml
[computer_use]
environments = ["order-desk"]   # names under .cuga/environments of the working directory, or paths
```

Or with a variable: `DYNACONF_COMPUTER_USE__ENVIRONMENTS='@json ["order-desk"]'`. The values that
`sign_in` names are read from the environment variables of the server's process.

- The chat page shows the agent's screen while it works, in its right column, for a web
  application. It shows none where the profile has masks.
- The setting is for the whole server: every agent of the process operates the application.
- Two applications of one kind need `prefix` in the `site.yaml` of one of them. Their tools would have
  the same names otherwise, and the server does not start.
- Not in web mode (`advanced_features.mode = "web"`): the server then operates no application
  this way, and says so in its log. Set the mode to `api`.
- A server whose agent hands its tasks to a supervisor's agents operates none either. Give the
  application to one of those agents with `CugaAgent(environments=[...])`.

## Run it for real

| What | Why, and how |
| --- | --- |
| Keep the record on disk | Add `journal: FOLDER` to `site.yaml`. In memory, a restart loses what was done, and with it what is not known about a change that was under way. A path that is not a whole one is taken from the application's own folder. A server says in its log when an application keeps its record in memory. The record holds the text that was typed, except stored secrets: keep it where you keep the conversations. Its files are made for the server's user alone. About 1 KB is written for each action, and nothing deletes it |
| Set how many sessions may be open | `most_sessions`, 20 when left out. A session is a browser page or a program and takes memory. Where no place is left, the session that nobody has used for the longest time is closed, and its conversation begins with a new one when it comes back. A conversation is told that there is no place only when every session is in use |
| Set how long an unused session stays | `idle_seconds`, 900 when left out. A user who comes back later starts where the application starts |
| Read the log | Failures of an application are written to the log `cuga.computer_use`, with their kind and the first line of their message. The model and the user are told the kind only |
| One process | Sessions and waiting requests live in the process that opened them. With several copies of the server, a later message may reach a copy that has no session: nothing is done twice, and the task has to be asked again |
| One user in the application | Every user of the server signs on to the application as the one stored user. The record says which conversation did what. The application sees one account |

### In CUGA's container image

CUGA's images, the full one and the slim one, hold a browser already: Chromium without a window. The
agent was run in the slim image, started as the image starts itself:
[what was checked](../design/computer-use-agent/12-in-the-server.md#in-cugas-container-image).

| What | In the image |
| --- | --- |
| The application's folder | Mount it at `/app/.cuga/environments/NAME`, or name its path in the setting. Read-only is fine. The variables that `sign_in` names are variables of the container |
| The record | Give `journal` a whole path on the volume that lasts, for example `journal: /data/dbs/computer-use/order-desk`. A path that is not a whole one is inside the mounted folder. Where that cannot be written the server does not start, and its log says so |
| The browser's settings | Leave `headless`, `minimized` and `browser` out of `site.yaml`. The image has no screen for a window and no installed Chrome: a site that asks for either gets no session, and the log `cuga.computer_use` names the program that is missing |
| A site that turns away a browser without a window | The image's browser tells every site that it has no window. Of four public practice sites, one answered it with a page that checks whether the visitor is a person. The agent does not get past such a page: it tells the user. On a desktop such a site can be given a window that stays minimized. In the image it cannot be operated |
| Memory | The server of the slim image takes about 1.2 GB. The browser takes about 110 MB, and a session about 20 MB for a light page and 60 MB or more for a heavy one. Set `most_sessions` to what the container's limit leaves |
| The agent's screen in the chat page | The image has one family of fonts. Text in Chinese, Japanese, Korean or Thai is drawn as boxes in the pictures. The agent reads the text itself, whatever is drawn |
| The user of the container | The image's own user, or a user id that the platform picks, as OpenShift does |
| When the container stops | The server signs its open sessions off from the application as it shuts down, all of them side by side. A reply that is still open, such as a task under way or the agent's screen in a chat page, is given two seconds first. The sign-offs are given four seconds together. A session whose sign-off takes longer is dropped as it is, and the log `cuga.computer_use` says how many: the application ends those by its own time limit. A session that waits for a page which does not come is not signed off either. A stop is given ten seconds by Docker and thirty by Kubernetes unless the deployment says otherwise, and the server is given eight of them. [What was measured](../design/computer-use-agent/12-in-the-server.md#in-cugas-container-image) |

In an image of your own, install the browser with `playwright install --only-shell chromium`, and
the system libraries that CUGA's `Dockerfile.ubi` lists for it.

## What it does not do

- It works in one tab of Chromium. A link that would open another tab opens in the same one.
- It does not drag, does not put more than one file into one field, and does not keep the rows
  of a list that holds only the rows in view.
- It does not reach what a page shows only while the pointer is on a picture. A menu that opens
  when the pointer is on its heading is opened by a click on the heading.
- It shows the model one part of a page that holds more than a screen does: a screen is
  `screen_limit` characters. The agent goes through such a page with the keys `page_down`,
  `page_up` and `end`, a part at each call of the model, and a list of three hundred rows takes
  about fifteen. It reads 400,000 characters of a page's text, and says so of a page that says
  more.
- Of a list that holds only the rows in view it shows those rows. What a row or a link says
  beyond 300 characters is cut, with a mark that says so.
- It keeps no file larger than 100 MB that a page gives: such a file is given up on while it
  arrives.
- A frame of another site inside a page is not read unless that site is named under `allowed`. The
  agent is told that a part of the page comes from that site.
- It does not try to pass a check for whether the visitor is a person. It stops and tells the user.
- A question that a page asks in a box of the browser's own while the session is opened or closed
  is answered no. Nobody is there to answer it.
- It reads no page outside the site of `start` and the sites under `allowed`, and acts on none. A
  link, a form or a redirect that leads elsewhere asks the other site for nothing. That keeps
  the session on the application. It does not limit what a page of the application asks for by
  itself: its pictures, its scripts and its own requests go where the page sends them.
- It asks before a change on the application, and not before the agent's other tools. What a
  screen says can mislead a model. An agent that also has a tool that sends, pays or changes
  something needs a Tool Approval policy of CUGA's on that tool.
- Under a supervisor an agent can read through the application and cannot change anything: its
  approval is not passed up to the supervisor's user.
- The way an approval is asked costs one model call more than the action itself.

## When something goes wrong

| What the agent or the log says | What it means |
| --- | --- |
| `No session is open yet. Call web_look to open it` | Nothing is wrong: the model opens the session with its first call. With `open_early` the session is open before |
| `There is no session with the application: ...` | The session could not be opened, or was lost. The word after the colon is the kind of failure. The log has the reason |
| `Opening one failed ... and is not tried again for 30 seconds` | A model that is told "no session" tries again at once. The application is not reached again that soon |
| `The sign-on was refused ... not tried again for another ... seconds` | The stored user or password is wrong. Nobody is signed on for ten minutes, since every try counts against the account. After you put it right: `use.allow_opening()` |
| `... sessions with ... are open and in use, and no more may be open at once` | Every session is in use right now. Raise `most_sessions`, or lower `idle_seconds` |
| `Not done: approvals are switched off in this deployment` | CUGA's policies are off or the approval policy was switched off. Nothing that needs approval is done until it is on |
| `Not done: this agent needs a conversation id` | A tool of the environment was called outside a run of the agent, as when code of your own calls it. `invoke` and `stream` name a conversation themselves when they are given none |
| A page titled `Not allowed` | The application tried to open a site that is not under `allowed`. Nothing was asked of that site, unless the message says that a redirect led there: then that site was asked for its page, and nothing of the page was read. Name the site under `allowed` if it belongs to the application |
| `the record of what is done is kept in memory` (the server's log, at its start) | Add `journal` to `site.yaml`: see [Run it for real](#run-it-for-real) |
| `Application startup failed`, after a line such as `order-desk: site.yaml: journal: the record cannot be kept in ...` | The server does not start while the files of an application cannot be used. The line names the application, the file and the setting. A container of CUGA's image stays up for nearly four minutes after it, and then ends |
| `two of the agent's environments give the same names to their tools` | Two applications of one kind: give one of them a `prefix` in its `site.yaml` |
| `A part of this page comes from ... and is not read` | The page shows a frame of a site that the session may not use. Name the site under `allowed` if it belongs to the application |
| `The page asked for a file. This session has no folder of files to give` | Name a folder under `uploads` in `site.yaml` |
| `The page gave a file, "...". This session keeps no files` | Name a folder under `downloads` in `site.yaml` |
| `The page gave a file, "...". It is larger than this session keeps, and was not kept` | The file is larger than 100 MB. Nothing of it stays on the disk |
| `The folder of files to give holds ... files. The first 60 are listed` | Nothing is wrong: the agent chooses a file that is not listed by its name. Keep in the folder under `uploads` only what it may send |
| `Only a part of this page is shown: it holds more than a screen shows. Before this part: ...` on a screen | Nothing is wrong: the page holds more than `screen_limit` characters, and the agent is shown it part by part. It goes on with `page_down`, back with `page_up`, and to the last part with `end` |
| `This page says more than can be read: its text is read as far as a reading holds ...` | The page says more than 400,000 characters. What stands after that is not read |
| `The pointer is on ..., and that showed what was hidden there: nothing was clicked` | Nothing is wrong: the element is the heading of a menu that opens when the pointer is on it, and the menu is shown now. A second click on the heading clicks it |
| `Messages: The program has ended.` | Nothing is wrong: the program on the terminal was left, or ended by itself. An exit status that is not 0, or the signal that ended it, is told with it. The next action starts it anew |
| `... lines have scrolled off the screen since the last action, and the first ... of them are not shown` | The answer was longer than the agent is told at once. It reads the end of it. Ask the program for less at a time |
| `the program ended before it showed a screen, with exit status ...` in the log `cuga.computer_use` | The `command` of the site did not start the program. What the program said last stands after it |
| `the program reads whole lines, and a line holds at most ... bytes on this system` | A text that the terminal would cut, or never hand on: by itself, or after what was typed at the cursor since the last key. Nothing of it was sent |
| `Executable doesn't exist at ...` or `Chromium distribution 'chrome' is not found` in the log `cuga.computer_use` | The site asks for a browser that is not installed: one with a window, or the installed Chrome. See [In CUGA's container image](#in-cugas-container-image) |

## Read on

- [The example](../examples/computer_use/README.md): run it, describe an application of your
  own, draft a procedure, measure a set of tasks.
- [The design and its results](../design/computer-use-agent/README.md): why it is built this way,
  what was measured, and every decision with its reason.
- [In the server](../design/computer-use-agent/12-in-the-server.md): what the server does and
  does not do, in full.
