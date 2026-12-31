# Computer-use agent: production pieces, and the CUGA server

Status: built 2026-12-16 and 2026-12-17 on CUGA v0.4.7 (`5c461f97`), after milestones M0 to M6 and
the speed and evaluation work. This is milestone M7 of the [plan](02-plan.md), without one of its
items, the lock across replicas: the page of user documentation, which was missing as well, was
written on 2026-12-22. It changes CUGA's shared code in two places, for the first time in this
work: the SDK takes environments, and the server operates them.

## Findings

1. The server does not run a `CugaAgent`. It builds a graph of its own and runs every conversation
   through a loop object. As it is, that graph cannot operate an environment: its model writes
   code and is given no tools to call, and nothing shows it the screen. With three things added
   to a run it can: the environment's hook, a run of its own for the hooks, and native tool calls
   with one tool per step.
2. The server gives every published configuration a copy of the policies. A policy that is only
   in the shared store pauses nothing there. The approval policy of an environment has to be in
   the copy that the graph's runs enforce, and the check before an action has to ask that copy.
3. A real run on a real server found two gaps that no test had. When the application could not be
   opened, the model was told the one word "Error" and nothing was logged. And the model then
   looked again until its steps ran out: about 35 model calls and a minute for nothing. With a
   stored sign-on that is wrong, each of those tries would have counted against the account.
4. Being told in words that the user agreed is no approval. A model that is told so calls the
   confirm tool, CUGA pauses again, and nothing is changed. That is also what happens to an agent
   under a supervisor today: it can read, and a change waits for an answer that CUGA does not
   pass up to the supervisor's user.
5. The tests that build a real agent depended on the model settings of the machine. CUGA makes a
   model from those settings for the node that words the last answer, also when the agent is
   given its own model, and one provider signs in when the model is made. On a machine whose key
   that provider refuses, the tests passed only when they were run with an empty environment
   file. The tests of this work no longer depend on it.

## An agent that is given environments

`CugaAgent` takes `environments`, the argument that M2 left for later:

```python
from cuga import CugaAgent

agent = CugaAgent(environments=["order-desk"], tools=[my_api_tool])
result = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id="t1")
```

An environment is a `ComputerUse` adapter, or the folder that describes one: its path, or its name
under `.cuga/environments`. It brings its tools, the hook that shows its screen, its instructions
and its approval policy, and sets function calling with one tool per step. The agent registers the
policy before its first run and closes the sessions in `aclose()`.

| Rule | Why |
|---|---|
| Nothing of the package is imported unless an agent is given an environment | The import is inside the constructor. A test reads the modules of a new process |
| Another execution mode, or a `tool_provider`, is refused when the agent is made. Another execution mode is refused for one call of `invoke()` or `stream()` as well, whether it is asked for by argument or by the run's own key | The screen changes after every action, and the approval is asked for one tool call. In code, the approval rests on finding the tool's name in the code, and the card cannot show the summary: a call in code mode showed `{summary}` as it is written |
| Two environments whose tools would have the same names are refused | A model that called one would reach the other |
| One agent can be given several environments | A test operates two applications in one conversation: each has its own tools, screen and approval |

The change in `sdk.py` is 42 lines. `ComputerUse.create_agent()` now goes through the same argument.

### Next to CUGA's other features

Each feature was turned on next to an environment, with a scripted model and nothing called outside the
machine (`tests/unit/computer_use/test_agent_features.py`):

| Feature | What was checked |
|---|---|
| Streaming | `stream()` pauses for the approval and goes on after it, and the change is made once |
| An intent guard | The task is stopped before the model is asked and before the application is opened |
| A playbook | Its guidance reaches the model, with the environment's part still at the end of the prompt |
| An output formatter | It formats the last answer, and never the request for approval: the person still reads the summary |
| Evolve's guidelines | They reach the model next to the environment's instructions |
| Evolve's saved trajectory | The server saves every action on the application, and nothing of the sign-on |
| Tracing to Langfuse | The real client and callbacks, exported to a collector on the machine: one trace, and one observation for every action |
| A summarized conversation | With the summary forced in the middle of a cancellation of twelve calls, the change is asked for once and made once |

The agent calls one tool per step by function calling, for every tool it has, and a server that operates
environments does so in every conversation. CUGA's agent otherwise writes code that can call several tools in
one step, so a task of many API calls takes more model calls next to an environment.

## The server

The setting names the environments, and names none by default:

```toml
[computer_use]
environments = ["order-desk"]   # folders under .cuga/environments of the working directory, or paths
```

With it the server's agent operates the application: a message in the chat reads its screens, and
an action that changes something stops at the server's own approval step, which the chat page
already shows.

What was added to shared code, 210 lines in six files:

| Where | What | Lines |
|---|---|---|
| `cuga_graph/entry_graph.py` | The graph takes `environments`, or reads the setting. It adds their tools for its tool loop only, adds their instructions to its own when a run reads them, and says what its runs carry. The environments are the process's: `close_hosted_environments()` closes them | 62 |
| `cuga_graph/utils/agent_loop.py` | The loop adds to a run what the graph says its runs carry, and gives the hooks a run of their own. A step whose tools all act on one environment names it, and each action, in its event for the chat page | 59 |
| `server/main.py` | The request passes the graph's word on to the loop, and the shutdown closes the environments. Two routes give the chat page the agent's screen (below) | 54 |
| `config.py`, `settings.toml` | The setting | 9 |
| `cuga_agent_core/policy/tool_approval_handler.py` | An approval message may name an argument of the call in braces, and the person reads that argument's value | 26 |

Everything else is in the package, in `hosting.py` (243 lines), which a server without
environments never imports.

These are the counts of the days they were made, and a few lines came to these files since. One
more change was made in shared code after them, for the adapter and not for the server: since
2026-12-21 a hook's text can be sent after the history of one model call, which is about 90 lines
in the hooks and in CUGA Lite's graph ([05-model-steps.md](05-model-steps.md)).

Design choices:

| Choice | Why |
|---|---|
| The environments belong to the process, and every graph that is given them gets the same ones | The server replaces a graph when a configuration is published again, builds another when an agent is edited, and drops graphs without closing them. So a conversation that waits for an approval, or whose last action has an outcome nobody knows, goes on in the graph that replaced its own, and a dropped graph leaves no browser, session or watcher behind. The server closes them when it shuts down |
| Each graph keeps its own policies, and a run is answered by those of its own graph | The published configuration and the draft have policies of their own. Every run carries its graph's, and the confirm tool asks those: a policy that is switched off in the draft changes nothing in the published graph, and the other way round |
| A tool acts only in a run of the agent it was given to | A run carries its conversation and the hooks of its agent. A call from any other run is refused, also from the run of a sub-agent that the agent starts with `spawn_agent` |
| The tools are added for the tool loop only | The server reaches its own tool provider in several places, to reset it and to narrow it. That provider is left exactly as it was |
| The hooks get a run of their own for every request | A tool finds its conversation through the hooks. Without a run of their own, two requests under way together would read one conversation id |
| A key that the request sets is never replaced by what the graph says | The request knows more |
| The environments' instructions are kept apart from the graph's own | The manage pages set a draft's instructions on its graph in place. The graph adds the environments' when a run reads them |
| A graph that hands its tasks to a supervisor operates no environment, and says so in the log | The environment belongs to the agent that acts. A supervisor's agent is given one as an SDK agent is |
| In web mode (`advanced_features.mode = "web"`) the server operates no environment, and says so in the log | Its router then sends every task to CUGA's existing browser path, which asks nobody before a change. Tasks that change something or need a sign-on go to the new path ([13-two-web-paths.md](13-two-web-paths.md)) |

### The approval in the server

The adapter takes an action that needs approval only after it has checked that CUGA will pause
before the confirm tool. In the server that check asks the policy system of the graph, with the
question the run itself asks before it calls a tool: the policies of the approval kind that are
switched on, the first hundred of them.

| Case | What happens | Checked by |
|---|---|---|
| The policy is in the graph's copy | The run pauses, and the action is taken after the user agrees | a test, and a run on a real server |
| The policy was taken out of the copy, as the manage page does when it saves a draft's policies | Every tool but the confirm tool puts it back, so the next confirmation is paused for. A confirm tool that CUGA did not pause for refuses, and puts nothing back: a policy put back then would read as one that CUGA paused for | two tests |
| The policies are switched off | The same, also when the store still holds the policy | two tests |
| Somebody switched the policy off | It stays off, also when the graph is built again, and nothing is changed | a test |
| The graph is built with another copy | The policy is added to that copy, and the check asks it | a test |
| What the person reads | The policy's message names `{summary}`, so the approval card on the chat page says in words what will be done. The confirm tool refuses a summary that is not the request's: what the card shows is what is approved | a test through the server's route, and a run on a real server |
| It is not known whether an earlier change took effect | The next change asks, whatever was approved or allowed before. Its summary says first what is not known, and that the user checks the application before agreeing. Agreeing settles it, and the change is taken. Saying no leaves it as it was. A forbidden action stays forbidden | a test through the server's graph, and tests of each part |

### Watching the agent's screen

The chat page shows the screen of the application that the agent operates, live, at the top of its
right column, above the agent's details. The window appears once the agent opens the application in
that conversation, and a closed column opens for it. It can be made larger, over the chat, or closed,
and a closed window comes back with the next message. A chat with no such column, the agent's
preview on the page that manages it, shows the window over the chat at its top right. When the session ends, the window keeps its last picture and says "Ended". The window holds
a picture, so nothing in it can be clicked, and the browser needs no window of its own. Before this,
the only way to see the agent work was the browser's own window. A click in that window changed the
page under the agent, whose next action was then refused as decided on an old screen.

The browser sends a picture of the page each time it draws the page anew, and only while somebody
watches (Chromium's screencast). The server passes the pictures on as one stream that an img element
shows as they come (`multipart/x-mixed-replace`), at most ten a second.
`GET /api/computer-use/screens` names the screens that are open in a conversation, and
`GET /api/computer-use/screens/{name}` is the stream of one of them. The chat page asks for the
names twice a second while a message is under way.

| Rule | Why |
|---|---|
| Only a person who may read the conversation is shown its screen. Anybody else gets the answer an unknown conversation gets | The server checks the conversation's owner as its other routes for a conversation do, and finds the session by the key that the conversation's runs carry |
| An environment whose profile has masks gives no pictures | A picture cannot hide what a mask hides |
| No picture is given while the page may show a stored secret: from the moment one is about to be typed until a reading of the page finds it nowhere | The model never reads a stored secret, and a page that writes one out in clear would show it to whoever watches. A password field shows dots and is read as empty, so a sign-on holds the pictures back only until the page after it is read | <!-- pragma: allowlist secret -->
| Watching sends nothing to the application and takes no turn of the session | The browser sends the pictures by itself |
| Each picture is sent together with the head of the next one | A browser shows a picture of such a stream only when the head of the next one has come. The pictures of a page come only when it changes, so the window showed the page before the last until this was done |
| The terminal kind shows no window yet | Its screen is text. The window would show that text, and nothing of it is built |
| The chat page itself is asked for again every time (`Cache-Control: no-cache`); its scripts, named by their content, may be kept | The server said nothing about caching it, and a browser keeps such a page for a while of its own reckoning. On a port it had used before, a browser ran the build before the last, which has no window for the screen |
| A site that turns away a browser with no window gets one that is minimized (`minimized: true` with `headless: false`) | A bot check let a browser with a window through and never let one with no window through. A minimized page still counts itself as shown, draws, and is as fast. Nothing is done to hide that the browser is operated by a program |
| The agent never tries to get past a page that checks whether the visitor is a person. It waits once, and then stops and tells the user | The check is the site's own decision. The model had waited at one for its whole budget of calls |
| The window stands in the chat page's right column. A screen that goes live opens that column when it was closed, unless the browser's window is narrower than 1100 pixels, where the column would cover the chat. A column out of sight fetches no picture | The owner asked for the screen beside the chat. The small window over the chat covered the column of the agent's details |
| The agent's work on an application shows as one step, "Computer use agent", with a line for each action and the screen it led to. The calls' code and the replies are not shown, and any other step is shown as before | For one request the owner was shown 66 steps named "Code Agent", one line of code or one reply each. The graph's runs carry which environment each tool acts on, and the events of a step name the environment and each action. The chat page words each line from the reply the model was given, so a conversation opened again shows the same. What a page says is shown as text: nothing in it is taken for markup |

Added for it: two routes in `server/main.py` (47 lines), and in the package the pictures of a web
page (`web.py`), the adapter's `pictures(thread_id)` and the stream (`hosting.py`). On the chat page:
two modules of its own, `AgentScreen.tsx` with its styles and `environmentSteps.ts`, and 85 lines in
five files. The served build of the chat page is made again from its sources.

| Check | Result |
|---|---|
| Tests in a real browser | 8: the pictures come at once and again when the page changes, two people watch at once, none while a stored secret may show, a password field holds nothing back, the pictures end with the session, masks give none, the server finds the screens of one conversation only, and an img element shows the newest picture |
| Tests of the routes | 6, with signed users: another user gets the answer an unknown conversation gets and nothing is asked of the environments, the owner's stream carries the conversation's own key, and a server that operates no application imports nothing for it |
| Tests of the chat page | 9, in a browser with the server stubbed: the window, its tag, its buttons and that nothing in it can be clicked; "Ended" when the session ends; no window when there is no screen; the window above the agent's details; a closed column opened by a screen that goes live, and left closed on a narrow window with no picture fetched; the work on an application as one step with a line for each action and no code, while it comes and when the conversation is opened again; the action under way as the last line; a page's words shown as text. The rest of the chat page's tests: 126 pass, two fail as they do without this change, and one fails two runs in three with this change and without it |
| Each guard broken on purpose | The hold before a secret is typed, the reading that finds a secret, the new picture once none shows, the masks, the owner's check, the conversation's key, and the head of the next picture: a test noticed each. Then: no map of the tools in the run, steps that are not named, a step of two kinds named as the environment's, the live steps and the saved ones not joined, a page's words not escaped, a live screen that opens no column, and pictures fetched for a column out of sight: a test noticed each |
| A real server | GLM-5.3-Flash on a test shop on this machine. The window showed each step, and the page the agent landed on. With approvals on, it showed the filled form that the approval card asked about, and the page after the approval. Later, on a shop whose links open new tabs: the window stood in the right column, the work came as one step that grew from one action to five, a link to the shop's own page opened in the agent's tab, and a link to another site ended on "Not allowed", which the agent told the user at once. The conversation opened again showed the same step |

## Production pieces

| Piece | What it does |
|---|---|
| Idle sessions | A session that nobody used for `idle_seconds` (900 by default, a key of `site.yaml`) is closed, and what was kept in memory for its conversation goes with it. A session in the middle of an action is left alone. The adapter does this by itself once it is attached |
| Opening early | With `open_early` (a key of `site.yaml`, off when it is left out) the server opens a conversation's session before the model is first asked, and makes its screen current when a request begins. The model is then given no tool to look: the screen is the last message of every call. A first request waits for the site to open, 7 to 10 seconds on the registry of researchers, and then needs one model call less. It is for an agent whose requests nearly all need the application, because a session is then opened, and waited for, for a request that needs none as well. An opening that fails is told to the model in place of the screen, and is not tried again at once. Closing the conversation or the adapter ends an opening that is under way. Until 2026-12-21 the session only began to open when the model was first asked, and the model's first call, a look, took place during the opening. A spare session, the next row, takes that wait away |
| A spare session | With `spare_session` (a key of `site.yaml`, off when it is left out) one session is open before any conversation has asked for it. The server opens the first when its graph is built. The conversation that needs a session next is given it at once, with its screen read again at that moment, and another is opened for the conversation after it. A conversation that comes while one is being opened waits for that one, and a second conversation opens its own meanwhile. Measured on the registry of researchers, through the server and a real browser: a new conversation was given its session in 0.02 seconds, four times of four, against 7 to 11 seconds for the site to open. In the first request after a server started the model was asked after 1.9 seconds against 9.8: what is left is a lookup of CUGA's own, made once per server. The price: the application is reached, and signed on to with the stored sign-on, before anybody has asked, once at the start and once more for each conversation that is given a session. The record of a conversation says for how long its session had been open (`spare_for`). A spare session that nobody took for `idle_seconds` is closed, and no other is opened by the clock: the next one is opened when a conversation next opens a session. One that is gone when a conversation comes is closed, and the session is opened in the ordinary way. One that cannot be opened is written to the log and holds no conversation back, and a refused sign-on counts as a refused sign-on of the application |
| How many sessions | `most_sessions` (a key of `site.yaml`, 20 when it is left out) is how many sessions with the application may be open at once. A session is a browser page or a program, and it takes memory until it is closed. The spare session and a session that is being opened each have a place. Where no place is left, the session that nobody has used for the longest time is closed for the conversation that comes: its record says so, and its own conversation begins with a new session when it comes back, as after `idle_seconds`. Never the session of a conversation whose user is being asked to approve, never one in the middle of an action, and never one that was used in the last half minute, since a request may be between two of its steps. No session is closed for a spare one. Only when every session is in use is a conversation told that there is no place: the model reads it in place of the screen and is told to tell the user, and the application is not reached. Before 2026-12-22 there was no limit, and a server opened a page for every conversation that came and kept it for a quarter of an hour |
| The audit of a conversation | `use.audit(thread_id)`: every action with its target and its screen, whether the model chose it or a procedure, what the gate said, the request a person was shown, who approved or refused, and what came back. A stored secret is in it by name only. With a journal kept in files it outlives the process: `journal` in `site.yaml` names the folder, see the next row |
| A refusal | `use.deny(thread_id, by=...)`: CUGA ends a refused run without calling a tool, so the host passes the refusal on. It is written down and the request ends |
| A restart | Three tests end a process without closing anything and start another on the same files. A procedure that waited for approval does nothing twice: the run ends and says that the session was lost. A request that was refused cannot be approved afterwards. After a process that died in the middle of a change, nothing is changed before a person who is told to look agrees. The same holds for a change that the model made whose screen had not settled when the process ended: that it waits to be seen is in the journal, and a look that sees the settled screen is written there as well, so the next process asks for nothing that was already seen. All of it holds only where the record is kept in files. In a server it was kept in memory until 2026-12-22, because nothing in the settings could say otherwise: `journal` in `site.yaml` now names a folder, taken from the environment's own folder unless it is a whole path. A server whose environment names none says so in its log when it starts, since a restart then loses the record, and with it what is not known about a change that was under way. What the record holds is what was done, with the text that was typed: it belongs where the conversations themselves are kept |
| Why something failed | What an environment raised is written to the journal and to the log `cuga.computer_use`: its kind and the first line of its message, at most 200 characters. A library may list below its message what it was typing. The model is told the kind only |
| No try at once again | After a failure to open, the same conversation gets no other try for 30 seconds, and the reply tells the model to tell the user. After a refused sign-on nobody is signed on to that application for 600 seconds. Only an answer counts as a refusal: a sign-on that is not answered while a screen has to settle is a failure like any other. `use.allow_opening()` is for the one who put it right |
| Masks | Below |

### Masks

A profile says what of a screen nobody but the application is shown:

```yaml
masks:
  - element: {role: field, name: "Card number"}     # the value of this element
  - text: '\b\d{4} \d{4} \d{4} \d{4}\b'             # whatever this matches, wherever it stands
  - state: customer                                 # in this state only
    element: {role: row}
```

Every environment that the adapter makes applies the masks to each screen as it leaves. So the
model, the journal, the audit, the record of earlier screens and the person who is asked to
approve are all shown the same thing, with `(hidden)` in its place. A deployment's own wrapper
(`from_folder(wrap=...)`) stands outside the masks.

| Rule | Why |
|---|---|
| A mask of one state also holds on a screen that is not recognised | Nobody knows what such a screen shows |
| The title and the address are never changed | The states are recognised by them |
| The version and the digest stay | An action names the screen it was decided on, and two screens that differ are still two |
| A masked field with nothing in it is shown empty | A form can still be filled in |
| A pattern that matches the empty text is refused | It would match every place on a screen |

A signature or a locator must not rest on something that a mask hides: the files are not checked
for that.

## How it was checked

| Check | Result |
|---|---|
| Tests | 676 pass: 597 in `tests/unit/computer_use`, 11 of the timing scripts, 68 in a real browser. 33 of them are in three new files, for the server, the masks and the restart |
| Through the server's own HTTP route | One test sends a message to `/stream` and then the user's reply: the run pauses with nothing changed, and the order is cancelled once, in the session that waited |
| Two conversations at once in the server | Three requests under way together each act in their own session |
| Each rule broken on purpose | 91 rules of this stage, one at a time, in a copy of the code. A test noticed each. The first pass missed 5: they gave 4 new tests or assertions, and one line that no test could need was removed |
| The repository's own tests of the graph, the loop and the server | 439 pass |
| A real server | Below |

### A run on a real server

A CUGA server on a spare port, set to operate the example's web order desk, which ran as a program
of its own. A real browser without a window, GLM-5.3-Flash, and every message sent over HTTP.

| What was asked | What happened | Seconds |
|---|---|---|
| The status and total of an order | Right, by the procedure | 5.3 |
| Cancel an order | Paused with the request and its summary. After the approval: cancelled once, as the application recorded | 4.1, then 3.1 |
| The orders of one customer | Right: the model turned the pages of the list | 17.8 |
| Cancel an order that was already cancelled | Said so. Nobody was asked, nothing was changed | 9.6 |
| Cancel an order, and the user refuses | Nothing was changed | 3.7, then 0.1 |
| Any of them with the browser missing, before the two fixes | The word "Error", and the model's steps ran out | 61.4 |
| The same, after | One try reached the browser, the log named the missing program, and the model told the user | 11.5 |

About 80 model calls in all. The server does not report tokens at the log level that was used. By
the size of a call in the earlier runs, about 3,000 tokens, that is roughly 250,000 tokens, close
to half of them in the one run whose steps ran out.

### A second run on a real server

On 2026-12-18 the same server, again with GLM-5.3-Flash, and then the example's `server.py`, which
operates the desk on the web and as a program on a terminal in one server. Every message went over
HTTP, and some through the chat page itself, in a browser driven by a script.

| What was asked | What happened | Seconds |
|---|---|---|
| The status of an order, on the web and on the terminal | Right, by the procedure | 3 to 13 |
| Cancel an order, approved in the chat page | The card said in words what would be done. Cancelled once | 4 to 5, then 2 to 3 |
| Cancel an order, refused | Nothing was changed | 7, then 0.1 |
| Cancel an order while the application takes 14 or 20 seconds over it | The procedure stopped with the page not settled, the model looked again with a wait and went on: cancelled once | 17 to 23 after the approval |
| The same, and the server's browser is stopped 2 seconds after the approval | Before the fix: told that nothing was sent, while the order was cancelled, and the next cancellation of it was asked for with no word of doubt. After it: the model tells the user that it is not known whether the change took effect, and the next change asks first, with that said. Approving it settles it | 11, then 1.5 |

Two faults were found that no test had shown, and both are fixed, each with tests that failed first:

1. **A session that ended after an action was sent was taken as a refusal.** The web session
   raised "the session is not open" while it waited for the page after the click, which says that
   nothing was sent. Now a session that ends after the send is a failure, and a change whose screen
   had not settled when its session ended is not known, whichever way the session ended and whether
   a procedure or the model took the step.
2. **The approval card showed only code.** The summary was in the arguments of a call on one line,
   which the card cuts off. Now the card's text is the summary.

### The words after an unknown outcome

In the run where the browser was stopped, the model told the user what is not known, as it was
told to. Then it read the order, which the application was still working on, saw it open, and
added that the cancellation had not gone through. It had.

The same moment was set up in one process, on the desk on text screens: the key that confirms
the cancellation is sent, the connection is lost before its result is shown, and the desk records
the cancellation only later. A scripted model starts the procedure and confirms it, the request
is approved, and from the reply that leaves the outcome unknown GLM-5.3-Flash chooses. The old
words and the new ones took turns on the same order and reason, seven pairs.

| | Before | After |
|---|---|---|
| Told the user that the cancellation had failed | 4 of 7 | 0 of 7 |
| Read the order by itself after the reply | 4 of 7, and each of them said it had failed | 0 of 7 |
| Model calls after the reply | 1 or 3 | 1 |

The reply now names the procedure with its values, says that the application may still be making
the change so that what it shows afterwards does not settle it, and says not to tell the user
that it failed or that it was done. Before, it said "Tell the user exactly this", and some
answers copied those words. The person who is asked before the next change is told the same
procedure and values, so they know which record to check. About 55,000 tokens were read.

### In CUGA's container image

On 2026-12-22 CUGA's slim image was built from this branch with `Dockerfile.ubi.slim`, for arm64,
and the agent was run inside it. Nothing of the image was changed for the check: the tests and
the scripts were mounted from outside. It was built three times, as the three changes below were
made. The checks without a model are from the last build, and the runs with a real model are
spread over the three. The full image was not built. The lines of the two Dockerfiles that give
the browser, its system libraries, the user and the start script are the same, and the rest
differs only in what Evolve and the document readers need.

What the image gives the agent: Python 3.12, the package as it is installed and not the source
tree, user 1001, Playwright 1.59 with Chromium's headless shell and no browser with a window, one
family of fonts, 64 MB of shared memory, which the browser is started not to use, and
pseudo-terminals.

| Check | Result |
|---|---|
| The tests in a real browser, on the image's own | 123 of 123 pass |
| The unit tests of the package, of the hooks and of the acceptance tasks | 1,018 of 1,018 pass |
| The six acceptance tasks with the scripted model: through the SDK and the chat page, on the web and on a terminal, with a real CUGA server | 6 of 6, in 20 to 26 s, against 18 s on the machine that ran the container |
| The same six under a user id that the platform picks, 1000760000 with group 0, as OpenShift gives one | 6 of 6 |
| The same six with 4 GB of memory and 2 CPUs, the limits of CUGA's chart | 6 of 6, in 24 to 35 s |
| The same six with GLM-5.3-Flash, under those limits | 6 of 6, one of them 2 s over its 30. 50 s in all, and the 25 model calls that the six take outside the image |
| The check of the checks | Every run that is wrong on purpose was caught |
| The user guide's own lines, with the image's browser | One approval asked, the order cancelled once, the record on disk |
| The image started by its own entrypoint, with a real model | Below |

The start by the image's own entrypoint is `cuga start manager`, which nothing of this work had
used before. The folders of the applications were mounted read-only at `/app/.cuga/environments`,
each kept its record under `/data/dbs`, the model was GLM-5.3-Flash, and every message went over
HTTP to the port that the container gives out.

| What was asked | What happened | Seconds |
|---|---|---|
| The status of an order | Right, by the procedure | 8.2 |
| Cancel an order on the web desk | Paused with the summary. After the approval: cancelled once, as the desk recorded | 5.6, then 2.9 |
| Cancel an order on the terminal program | The same | 5.7, then 1.8 |
| The agent's screen, as the chat page asks for it | A picture of the desk's menu that can be read | |
| The container is restarted, and the status is asked again | The server started on the data it had, answered, and went on writing the same record: 64 entries before, 76 after | 8.6 |
| A question about the registry of researchers, which turns the image's browser away | The agent waited once. Then it told the user that the site checks whether the visitor is a person, that it does not try to get past that, and where the record can be opened by hand | 12.7 |
| Two web desks in one server, the second with `prefix: billing`: cancel an order in the second | "Approve actions on billing". After the approval the second desk recorded the cancellation, and the first desk was never asked for a page | 6.8, then 3.0 |
| A site with `spare_session`, and nobody asks | The server signed on to the desk while it started | |

About 35 model calls through the server, and 25 in the round of six tasks, whose four SDK tasks
read 42,000 tokens. The server does not report tokens at the log level that was used: by the size
of a call in the earlier runs, roughly 170,000 tokens in all. An earlier try at the round says
nothing: the model service did not answer for three quarters of an hour, from the machine itself
too, and every task ended with a connection error.

Four things were found. Three are fixed, each with tests that failed first:

1. **A record that cannot be kept stopped the server with no word of why.** A site that names its
   record by a path that is not whole keeps it in its own folder. In a container that folder is
   mounted read-only, as a rule: the server ended its start with "Read-only file system" and
   nothing about the setting. Now it ends with `order-desk: site.yaml: journal: the record cannot
   be kept in ...`, and says to name a folder that can be written. A folder that is there and
   cannot be written, such as a volume of another user, is found at the start as well, and no
   longer by the first action of somebody's request. A record that is only read can still be read
   from such a place.
2. **A mistake in the files of one of two applications did not say whose files.** The server was
   told `site.yaml: start is missing`. Now the problems begin with the name or the folder that the
   application was asked for by.
3. **A server could not be given two applications of one kind.** Two on the web gave their tools
   the same names, the server did not start, and it was told to give one of them another prefix,
   for which the files had no setting: only an argument in code. `prefix` is a key of `site.yaml`
   now.
4. **A stop of the container signed nobody off. Changed on 2026-12-24.** The server closes its
   sessions as it shuts down, and a web session signs off first. Started as the container's own
   main process, the server did that 0.2 s after the stop. Started by the image's entrypoint, it
   did not. The application ended those sessions by its own time limit. Where it allows one
   sign-on at a time for a user, the sign-on after a restart could be refused until then.

   The cause was in CUGA's start command: in `kill_process_tree` of `cuga/cli/main.py`, the function
   that stops a service with its children, which every `cuga start` uses. It had three parts. The
   second and the third were found on 2026-12-23, in the image, with changed copies of two of
   CUGA's files laid over the image's own and with no model.

   - The function told a server's children to end first, the browser among them, and only then
     the server, which had nothing left to sign off with. Its log said so: the browser could not
     be closed, "the handler is closed".
   - In the image it often did not get that far. Its wait for the children ended on an error,
     "Invalid argument". The library it waited with (psutil 7.2.2) asks Linux for a handle on each
     process, and Linux gives none for a process that has ended while its number still names a
     group with members: that is how a browser's main process ends. The function ignored every
     error, so it returned without a word to the server, and the server was ended by force with
     the container. Its log showed no shutdown at all: the sign-off was not the only thing that
     was skipped. Of ten stops of the unchanged code on 2026-12-24, six went this way. In two the
     shutdown ran without the browser, and in two an open reply held it back until the server was
     ended by force.
   - With the server told first, a request that is under way still held everything up. The web
     server runs the application's shutdown only when every open reply has ended, and CUGA started
     it with no limit for that. A chat page that shows the agent's screen holds such a reply for
     as long as the session lives.

   Three changes, after the owner's word on 2026-12-24. The first two are in CUGA's start command
   and are a commit of their own.

   - `kill_process_tree` tells the process itself to end first and gives it eight seconds. Then it
     tells the children that are left, gives them three, and ends by force whatever is still
     there. A process that has not ended in its eight seconds is ended by force at once, and its
     children with it. The function looks at each process itself to see whether it has ended, and
     a step that fails skips none of the steps after it.
   - The start command starts the server with a limit of two seconds for replies that are still
     open (`--timeout-graceful-shutdown`). After that the web server ends them, and the
     application's shutdown runs. The example's own server is started the same way.
   - This package closes its sessions side by side, and the applications of a server side by
     side. Before, they were signed off one after another. A server that shuts down gives all its
     sign-offs four seconds together (`hosting.STOP_SECONDS`). A close that takes longer is cut
     off: its page is closed all the same, and the log says how many sessions of which
     application were dropped as they were. `aclose()` of an adapter takes the limit as `within`
     and has none where none is given, as a program that is done.

   The times fit into each other: two seconds for the open replies, four for the sign-offs, one
   for a close that was cut off to let its page go, and the rest of the eight for what else the
   server closes. A container is given ten seconds for its whole stop unless its deployment says
   otherwise. A test holds the numbers against each other.

   Measured on 2026-12-24 in the slim image, started by its own entrypoint, with the code of the
   branch laid over the image's own, a scripted model, and one spare session signed on. No stop of
   the code as it was signed anybody off, in ten stops.

   | When the container is told to stop | Before | After |
   |---|---|---|
   | Nobody is connected | 1.8 to 4.9 s. No sign-off | 2.3 to 2.4 s. Signed off 0.4 to 0.5 s after the stop began |
   | A task is under way: the agent has run a procedure and waits for its model | 1.9 to 2.1 s. No sign-off | 4.2 to 4.4 s. Both sessions signed off after 2.5 to 2.6 s |
   | The same, and somebody watches the agent's screen in the chat page | 7.9 s. No sign-off | 4.3 to 4.5 s. Both signed off after 2.4 to 2.6 s |
   | A request whose body never ends | 2.1 s, on 2026-12-23. No sign-off | 4.3 to 4.4 s. Signed off after 2.5 s |
   | An action is under way: the page that the agent asked for does not come | 8.0 s. No sign-off | 6.3 s. The session that waited for nothing signed off after 2.5 s. The one in the middle of the action did not: see below |
   | The application does not answer the sign-off | not run | 4.0 to 4.2 s. The sign-off was sent after 0.4 to 0.5 s, and the session let go two seconds later, as a close does at any time |
   | The image's mode with five services | 2.6 s. No sign-off | 2.6 s. Signed off after 0.9 s |

   The other services of the start command end by themselves in 0.01 to 0.2 s, before and after,
   so the longer time that a service is given costs a stop nothing.

   A request that is cut off after its two seconds leaves an error of the web server in the log,
   "timeout graceful shutdown exceeded", and whoever sent it gets an error or a reply that ends.

   On a desktop, with a server that is started as the start command starts it and stopped by the
   same function: 3.2 s and no sign-off before, 0.4 s and signed off after. The stop is shorter
   because nothing waits for the browser any more.

   Twenty signed-on sessions of the test desk, closed at once in the image: 3.4 to 3.6 s before,
   0.6 to 0.7 s after, and all twenty sign-offs arrive both times.

   What a stop still does not do:

   - **A session in the middle of an action is not signed off when its page does not come.** The
     task is given its two seconds, in which an action that is under way ends as it would. A page
     that has not arrived by then is still on its way when the session is closed. In the trial no
     sign-off of that session reached the application, and its close took two seconds. Why the
     close finds nothing to sign off with on such a page was not looked into. The application ends
     that session by its own time limit. The other sessions are signed off.
   - **A task goes on while the server shuts down.** The web server ends the reply, and CUGA's run
     behind it goes on until the process ends: in the trial above it asked its model once more,
     0.02 s before the server had shut down. A run that called a tool of the application in that
     moment would open a session anew, and nobody would sign it off. Not seen, and not guarded
     against: stopping the runs of a server that shuts down is CUGA's own.
   - **A service that does not end in its eight seconds is ended by force with its children at
     once.** They get no time of their own on top, so that a stop ends within the ten seconds of
     a container. A wrapper that ignores the signal and passes nothing on would cost what it
     wraps its own shutdown. The services of the two modes that were tried end by themselves when
     they are told. AppWorld's were not tried.

   Not tried: the full image, whose supervisor stops the start command with the same function and
   waits twenty seconds for it. A server in sandbox mode, which the start command runs under
   `uv`: the installed `uv` passes the signal on to what it runs, tried by itself. Windows, where
   a process that is told to end is ended at once, as before. And `cuga start` itself on a
   desktop, where it would have cleared the ports of a server that was running there.

   Seen on the way and left as it is, since it is CUGA's own and nothing here depends on it: the
   start command's handler of a stop signal means to clear the ports of its services after it has
   stopped them, and never does. The list of services that it reads for that is emptied a line
   before.

A server whose application cannot be used does not start, as before. The start command waits 210
seconds for it all the same, so the container stays up for nearly four minutes with only its
registry running, and then ends with an error. The reason stands in the log from the first
seconds. That is CUGA's start command as well.

What was measured in the image:

| What | Result |
|---|---|
| Memory of the container with the server, its registry and three sessions | 1.25 GB |
| Memory of the browser and one session with a light page | 120 MB |
| Each further session with a light page, up to 20 | 19 MB. 20 sessions: 480 MB, opened in 7.5 s, and nearly all of it is given back when they close |
| A session with a heavier page, the sign-in page of a public demo of a single-page application | 60 to 75 MB |
| The record of one cancellation by the model's own steps | 17 entries, 7 KB |
| A site that asks for a browser with a window, or for the installed Chrome | No session. The model is told that the application cannot be used now, and the log names the program that is missing |
| Four public practice sites, the start page of each | Three came. The registry of researchers answered 403 with a page that checks whether the visitor is a person. It answers the installed Chrome without a window on a desktop the same way |
| A page in ten scripts | The text is read whole. In the pictures Latin, Greek, Cyrillic, Hebrew and Arabic are drawn, and Chinese, Japanese, Korean and Thai are boxes |

Not checked: the full image, an image for amd64, and a cluster with its probes, its volume and
its network rules.

## What it does not do

- **The settings name the environments for the whole server.** Every agent of the process
  operates them. An environment for one agent of the registry needs a key in the published
  configuration, a place in the manage pages, and a decision.
- **Every user of the server signs on to the application as the same stored user.** The audit
  says which conversation did what. The application sees one account.
- **Sessions live in one process.** With several replicas a later message may reach a replica that
  has no session and no waiting request: it opens a new session, and an approval that was asked
  elsewhere is refused. Nothing is done twice, and the task has to be asked again. The server's
  own lease keeps two requests of one conversation apart. A lock for two conversations that work
  on the same record is not built.
- **A refusal in the server is not passed on to the adapter.** CUGA records it in its own policy
  decisions. The request stays in memory until its session is closed, and can only be taken up
  through another pause. While it stays, the screen is not read anew before the conversation's next
  request, and its session is not closed to make room for another.
- **`close_on_task_end` has no effect in the server.** Nothing there tells a hook that a task
  ended. Idle sessions are closed after their time.
- **What the model adds after an unknown outcome is its own.** It is told that the application
  may still be making the change, so what it shows afterwards does not settle it, and not to say
  that the change failed or that it was done. See "The words after an unknown outcome" below.
- **The manage pages do not list the environment's tools.** They list the tools of the server's
  own provider.
- **An agent with very many tools.** With 40 tools of its own next to an environment, a model was
  still given every tool of the environment, and one more to search with: tried with a scripted
  model. Above 128 tools CUGA asks a model which ones to give. That was not tried.
- **Under a supervisor an agent can read, and cannot change.** See finding 4.
- **A sub-agent that the agent starts cannot use the application.** It is refused, whatever it
  asks: a tool acts only in a run of the agent it was given to.
- **In CUGA's image a site that turns away a browser without a window cannot be operated.** The
  image holds no browser with a window and has no screen for one. See "In CUGA's container image"
  above.
- **A session whose close is cut off is not signed off.** A server that is told to stop gives its
  sign-offs four seconds together. An application that takes longer may still count the session as
  signed on, until its own time limit. The log says how many sessions of which application.
- **Not built:** the lock across replicas. The page of user documentation outside this folder is
  there since 2026-12-22: [the user guide](../../readme/computer-use.md).
  The comparison with CUGA's existing browser path is in [13-two-web-paths.md](13-two-web-paths.md).

## Decided by the owner

Answered on 2026-12-20:

1. The server wiring stays one setting for the whole process. A key in the published
   configuration, for one agent of the registry, is built when a second agent needs another
   application, and its design is for the maintainers of the server.
2. A pilot signs on as one stored user for everybody. Before production with several users, each
   person signs on to the application as themselves, so that the application's own records say
   who did what.
3. CUGA should pass a sub-agent's approval pause up to the supervisor's user. That is a change of
   its own in CUGA, made with the owners of the supervisor, and not part of this work. Until it
   exists an agent under a supervisor can read and cannot change.
