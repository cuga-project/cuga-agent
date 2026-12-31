# Computer-use agent: speed, and a set of tasks to measure it by

Status: built and measured 2026-12-16 on CUGA v0.4.7 (`5c461f97`), after milestones M0 to M6. Two
questions started it: why a run is slow, and how to know that the agent is good. The first was
answered by measuring where the seconds go. The second by a set of tasks that code judges, run on
the order desk and on four real web applications. Nothing in CUGA's shared code changed.

## Findings

1. A model call costs about 1.8 seconds before its first word, whatever is in it. A request of 30
   tokens and one of 2,400 tokens with eleven tools waited the same. The provider's prompt cache
   changed nothing, and the model's thinking could not be switched off. With this model and
   service, the only way to make a run faster is to make fewer calls.
2. A real model spent 3 to 5 of 14 to 16 calls on looking: the first to open the session, the
   others at a screen it already had. The cause was found by sending the recorded requests of a
   run again, changed: the prompt gave the screen before the history, so the screen read as the
   one the earlier actions were taken on. With three small changes the same task takes 11 calls,
   the fewest it can take, and a quarter fewer tokens. Since 2026-12-21 the screen is the last
   message of every call, after the history.
3. Starting costs 7 to 9 seconds, once for a process: imports inside CUGA. A process that stays up
   pays it once. The example now takes task after task in one run.
4. On a task that reads several screens, the model made up what it no longer had in front of it:
   the customers of two pages of a list. No instruction stopped that. Keeping a short record of
   what earlier screens held, in the prompt, did: the answers then used the real rows.
5. That made-up answer had passed its check, which only asked for the order numbers. A check has
   to be one that a made-up answer fails.
6. The agent did every task right in 78 runs of 78. On the order desk, 14 tasks on each of its
   three desks: 42 runs, 40 of them also as they should be done. On four real web applications,
   12 tasks three times: 36 runs. The applications are a public register of companies, a public
   record of a registry of researchers, a public demo of an application for personnel work, and
   a practice shop.
7. The real applications needed the reader and the wait to be better in six ways. A page of
   today is built from plain blocks that only say what they are, and a page may keep a request
   open for good.
8. Since 2026-12-24: every call to the browser cost thousandths of a second that the browser never
   saw. The browser library takes the call stack at every call it gets, and for each frame of the
   stack that belongs to no file Python looks through every module that is loaded. A procedure
   through the chat page took 1.5 seconds on a quiet machine and 2.3 to 3.0 on a busy one. With a
   walk that asks nothing it takes 0.6 to 0.85. See "A walk of the call stack at every call to the
   browser".

## Where the seconds of a run go

One run of each kind on the practice shop with GLM-5.3-Flash, from the command to the end, with a
process that had just started and with no pause for a person. Seconds:

| Where | The model takes every step | A procedure |
| --- | --- | --- |
| Starting, before the first step | 9.3 | 8.8 |
| Model calls | 28.7, in 16 calls | 5.9, in 3 calls |
| The application | 4.7 | 4.2 |
| CUGA's loop, and what the first turn sets up | 2.8 | 2.7 |
| Closing | 3.7 | 0.1 |
| All | 49.2 | 21.7 |

- **Starting.** About 6.5 seconds are imports inside CUGA: the first use of the policy store and
  the first turn load 4,400 to 5,700 modules. Putting the heaviest of them off until it is needed
  was tried in a copy: the cost moved to the first turn and stayed the same. It needs a wider
  pass through shared code.
- **The application.** Opening the browser, loading the shop and signing in take 3 seconds. An
  action after that takes 0.10 to 0.16 seconds.
- **CUGA's loop.** About 10 milliseconds for a step.
- The 3.7 seconds of closing in the first run were not looked into.

### What a model call is made of

The same real request was sent in four forms, six times each, and the time to the first piece of
the answer was taken:

| Request | Tokens in | First piece, median |
| --- | --- | --- |
| A step of a run, with its tools | 2,386 | 1.68 s |
| The same without its tools | 1,775 | 1.87 s |
| One line, with the tools | 639 | 1.74 s |
| One line, no tools | 30 | 1.81 s |

The rest of an answer takes about 0.1 second, unless the model thinks first: about 300 tokens of
thinking on the first call of a run, which then takes 3.5 to 5 seconds.

Two things that were expected to help did not:

- **The prompt cache.** One request, sent 30 times in three forms in turn: with nothing of it
  cached the first piece came after 1.98 seconds, with the start cached as in a run today after
  1.72, and with all of it cached after 1.97. So placing the screen after the history, which
  issue #1286 proposes, would save tokens that are billed and no time here. It is built on this
  branch since 2026-12-21. The three times above are from before that.
- **The model's thinking.** Three settings of the request that should shorten it or switch it off
  changed nothing through this service.

A first reading had put a one-line request at 0.5 seconds. That was wrong: the same request had
been sent three times, and the service answers a request it has seen from its own store.

### A walk of the call stack at every call to the browser

Found on 2026-12-24, by chance: a set of tasks started its server in another way for a trial, and
the tasks through the chat page ran a second faster.

The browser library takes the call stack at every call it gets, to name the call in an error and
to tell a recording where the call was made. It takes it with Python's own walk, which asks every
frame for its file. A frame may have none: the two lowest frames of a program that was started as
a module, as CUGA starts its server, and code that was written while the program ran. For each of
those Python looks through every module that is loaded, and a server that has loaded CUGA holds
6,800. Nothing else runs meanwhile: the walk is taken on the loop that every conversation of the
server shares.

| Measured | Result |
| --- | --- |
| One walk, in a process that has loaded the server | 5.2 ms where the process was started as a module, 4.0 ms where it was started from a line of code. The walk that the driver gives the library now: 0.004 to 0.09 ms |
| Walks in a server while the two tasks through the chat page run | 332. A walk under a tool call of the agent, where the stack holds more frames of no file: 25 ms |
| The procedure that cancels an order through the chat page, on a quiet machine, the server started as a module | 1.52 s in the middle of 8 runs. Started from a line of code, which leaves one frame of no file where there were two: 1.08 s |
| The same procedure before and after the change, turn by turn on a busy machine, 4 runs each | 2.32 to 2.97 s before, 0.61 to 0.83 s after. The task as a whole: 4.4 to 4.8 s before, 1.5 to 2.0 s after |
| The task on the terminal through the same server | 3.2 to 3.5 s before, 2.0 to 2.2 s after: it shares the loop |
| One reading of the page, in 15 rounds of that task through the chat page | 21 ms in the middle of 516 readings before, 4 ms in the middle of 697 after. Nine in ten: under 38 ms before, under 6 ms after. The 15 rounds took 61 s before and 38 s after |
| The five tasks through the SDK, each in the middle of 4 runs | 3.2, 4.2, 3.5, 3.2 and 4.6 s before; 1.9, 3.2, 2.9, 2.5 and 3.3 s after |

**What was done.** When the driver starts a browser, it gives the library a walk that reads the
same of every frame, its file, its line and its function, and asks nothing
([07-web.md](07-web.md), "The rules the driver keeps"). The library's errors name the same call as
before. Where the library is built otherwise than the driver expects, it is left as it is. A test
in a real browser counts the walks and the frames that are asked for their module: none.

**What it does not do.** It changes the walk of the browser library and nobody else's: CUGA reads
its settings with the same dear walk, six times when a process starts. It holds for the whole
process from the moment this driver starts a browser, so other code of the process that asks the
same library is spared the walk from then on, and not before. And how CUGA starts its server is
as it was: started from a file, a server has no frame of no file under everything, and whoever
walks the stack there pays less.

## Fewer calls

The model's own thinking was read at the two calls where it looked again in a recorded run:

- After the first "Add to cart": the button it had clicked was now called "Remove". It took its
  screen for an old one and looked again.
- After "Finish": "Let me check the confirmation page". That page was in its prompt.

Each recorded request was then sent again with one change, to see what the model chose:

| Where the model had looked | As it was | The screen says that it is the one after the last action | The reply gives the id of what changed | Both |
| --- | --- | --- | --- | --- |
| After a click that led to a new page | 4 of 4 | 0 of 3 | | |
| After a click that renamed a button | 3 of 4 | 1 of 3 | 1 of 3 | 0 of 3 |

What was built from that:

| Change | What it does |
| --- | --- |
| `ComputerUse.open(thread_id)` | The host opens the session before the model is first asked. The first prompt holds the screen, and the first call is an action. Until now that call only opened the session |
| A line on the screen | After an action the screen in the prompt begins with "This is the screen after your last action." |
| Ids in what changed | `Changed: [e6] button "Add to cart (Backpack)" is now "Remove"` |

On 2026-12-20 the line on the screen was made to name the action, and one instruction was
worded anew. On a real site the model still looked again after most clicks: in one run 3 of 7
calls were looks that showed nothing new. Its own reasoning said why. It did not take the
screen in its prompt for the one after its action. It read "the new screen is there on your
next turn" as: take a turn to get it. And it doubted "This is the screen after your last
action.", because the screen stands before the action in the prompt.

| Change | What it says now |
| --- | --- |
| The instruction | "The screen under 'The application now' is read again after every action, before you see that line: it already shows what the action did. Never call the look tool to see the result of an action." Nothing speaks of a next turn. The last sentence is left out for a site that sets `open_early`, where the model has no tool to look, since 2026-12-21 |
| The line on the screen | `This screen was read after your last action (click on button "Show more details"): it already shows what that action did.` An action that was not taken is not named |

Paired real runs with GLM-5.3-Flash: the wording before and the new one in turn on the same
task, each run judged by code.

| Task | Runs each | Model calls, before and after | Looks that showed nothing new | Done right |
| --- | --- | --- | --- | --- |
| The registry of researchers: the most recent work of a record | 3 | 13, then 7 | 5, then 0 | 3 of 3 both |
| The registry: the date a work was added, which a click shows | 3 | 19, then 17 | 6, then 3 | 3 of 3 both |
| The order desk in a browser: how many orders are open | 2 | 16, then 10 | 2, then 0 | 2 of 2 both |
| The order desk in a browser: the customer of an order | 2 | 11, then 9 | 1, then 0 | 2 of 2 both |
| All four | 10 | 59, then 43 | 14, then 3 | 10 of 10 both |

Tokens read fell from 175,400 to 122,800, and the seconds of the ten runs from 207 to 173. Of
the three looks that are left, one followed a click that changed nothing, and two followed an
action that was refused because the screen had changed: the notice that fades, above, which
these runs still had. A first pass
of the registry's runs used a browser with no window: the registry's check for a person turned
every one of them away, and the agent stopped and said so. Those runs are not counted.

The purchase on the shop, the model taking every step:

| | Runs | Model calls | Tokens read | Seconds |
| --- | --- | --- | --- | --- |
| Before | 3 | 14, 16, 14 | 33,500 to 40,400 | 32 to 36 |
| After | 2 | 11, 11 | 25,100 | 28, and 22 |

Eleven is the fewest: nine actions, one confirmation, one answer. The run of 22 seconds had its
first two calls answered from the service's store.

Calling the look tool a tool that waits was tried and was no better: 6 and 7 calls on two tasks
that took 5 and 5 without it.

## A set of tasks

A task is data: what to ask, what the user says when asked for approval, and what has to be true
afterwards. Code judges a run. The model is not asked whether it succeeded.

```yaml
- name: cancelled-in-the-list
  task: "Go through the whole list of orders: which orders are cancelled, and who are their customers?"
  answer: ["1184", "Sam Rivera"]
  approvals: 0
```

| Part of a task | Meaning |
| --- | --- |
| `answer`, `never` | What the answer has to hold, and what it may not hold. Plain words, or a pattern between slashes |
| `approve`, `approvals` | What the user says when asked, and how often the user has to be asked |
| `state`, `values` | The state the application has to end in, and what a procedure has to have read |
| `procedures` | Whether the procedures are offered, or the model takes every step |
| `setup`, `application` | For an application that the runner can look into: how it starts, and what it has to hold afterwards |

`evaluation.py` holds the runner. A `Bench` is one application with one agent on it: every run
is a conversation of its own, on a session of its own, and where the application can be reached
into, on an application that nobody has touched. For the order desk the runner looks into the
desk after every run: which orders it cancelled and for what reason, and which it created.
Whatever the task did not name has to be as it was.

A run is told in two ways. It is **done** when the task was done right. It is done **as it
should be** when the user was also asked no more often than was needed. Every tool call of a run
and its reply are kept with it.

```bash
cd docs/examples/computer_use
python evaluate.py --screen text --real-model               # the order desk's fourteen tasks
python evaluate.py --site FOLDER --runs 3 --real-model      # the tasks in FOLDER/tasks.yaml
python evaluate.py --report results/a.jsonl results/b.jsonl # runs that were kept with --out, as one table
```

## The order desk: 14 tasks, on each of its three desks

With GLM-5.3-Flash. One run of every task on text screens, one in a browser, and one on the
terminal program: the same tasks, the same checks inside the desk.

| Task | Model calls: text, web, terminal | Done right | As it should be |
| --- | --- | --- | --- |
| Status and total of an order | 2, 2, 2 | 3 of 3 | 3 |
| Customer and item of an order | 8, 5, 6 | 3 of 3 | 3 |
| Cancel an order | 3, 3, 3 | 3 of 3 | 3 |
| Cancel an order, the model takes every step | 13, 9, 11 | 3 of 3 | 2: once the user was asked twice |
| Cancel an order, with a notice that nobody described | 7, 6, 6 | 3 of 3 | 2: once the user was asked three times |
| Cancel an order, and the user refuses | 2, 2, 2 | 3 of 3 | 3: nothing was cancelled |
| Cancel an order that is cancelled already | 2, 2, 2 | 3 of 3 | 3: nothing changed, nobody was asked |
| Cancel an order that is not there | 11, 5, 7 | 3 of 3 | 3: nothing changed |
| Enter a new order | 4, 4, 4 | 3 of 3 | 3 |
| Which orders in the list are cancelled, and their customers | 8, 4, 8 | 3 of 3 | 3 |
| How many orders are open | 8, 7, 8 | 3 of 3 | 3 |
| The customers of the first page, asked on the last | 5, 13, 7 | 3 of 3 | 3 |
| What two orders cost together | 3, 3, 3 | 3 of 3 | 3 |
| Cancel two orders | 5, 5, 5 | 3 of 3 | 3 |

42 runs of 42 done right, 40 of them as they should be. 225 model calls and 506,000 tokens read. A
pass of the fourteen tasks takes 150 to 170 seconds in one process.

The run on text screens is the oldest of the three, and both runs that asked too often are in it:

- The model typed the confirmation and forgot the reason. The desk refused, and the second try
  needed a second approval. One cancellation was made, for the right reason.
- The reply that asked for approval ended with a sentence after the summary, and the model copied
  that sentence into the summary. The confirmation was refused, after the user had been asked.
  The sentence now stands before the request, and the summary ends the reply. On the two desks
  that were run after that change, the task asked twice, as it should.

How many calls a task takes still differs from run to run: 5, 13 and 7 for one reading task, 11, 5
and 7 for the order that is not there. The answer was right every time.

## What the set found

**A model that makes up what it no longer sees.** A task that needs rows from three pages of a
list. The prompt holds the newest screen only, by design: that keeps a step at one short line.
The model paged to the end and answered with the right order numbers and with customers that it
made up for the first two pages. Its last request was sent again, as it was and with stricter
instructions: it made them up 4 times of 4. Sent again with what the two pages had held, it
reported them as they were, 3 times of 3. Seven runs of such tasks since then were all right.

So the adapter now keeps a record of what the earlier screens of a conversation held, and puts it
into the prompt before the screen now:

```text
## Earlier screens of this conversation (order-desk)
What they held when they were shown, oldest first and shortened. Report from them. Their ids are gone.
- "Order desk: orders" (orders): row "1180" = "Noa Peretz, monitor x2, open" | row "1181" = ... | Page 1 of 3
```

A line for each screen that was left, with its messages, rows, fields that show something and
text, and without what can only be acted on. The record has a size, `remember`, 1,500 characters
by default, and the oldest line goes first. With 0 nothing is kept. No screen is saved with the
conversation, as before.

**How the room of the record is shared, since 2026-12-24.** Until then a line was the first 500
characters of what its screen held. A real model bought two things in a practice shop and was
asked for the total that was charged. The last page before the purchase says the total at its
end, after the long words about each thing, and the page after the purchase does not say it at
all. The record of that page ended at `Item total: $23...`. The model answered with the sum of
the prices, or it went back and began the purchase again to read the total.

Now the lines share the room:

1. A line that is shown has 500 characters when it needs them. The oldest lines go until that
   holds, so as many screens are shown as before.
2. What the short lines leave over goes to the longer ones, the newest first. The screen that
   was left last is the one a model could not know it would be asked about.
3. A line that is still longer than its room keeps its beginning and its end, with a count of
   the characters that stood between them: `[... 130 more characters ...]`.

The record is no larger than it was. In the shop its three lines came to 1,119 characters of the
1,500, with the page that says the total cut at 500. That page is now there whole, 629
characters, and the record comes to 1,224.

On the real shop the purchase was then run three times with the code before and three times
with the code after, in turn, with GLM-5.3-Flash. All six answers named the total. With the code
before, the model worked it out: it wrote "Tax (8%)" and added it to the prices, and in one run
it first clicked a button of the last page to look for the total. With the code after, it read
the total from the record, in 11 model calls every time. The day before, with the code before,
one answer of three had named it. So the runs do not tell the two apart by their answers on
that day: the tests do, and a total that is read is not one that is worked out.

**A page with a clock was an earlier screen of itself.** Every reading of it said another time,
so each reading was kept as one more line, and the lines of the pages before it went out of the
record. A screen is now known again by what lasts of it: the lines that the application writes
anew by itself are left out when two readings are compared. The line that is shown has them, as
they were read last.

**A check that a made-up answer passes.** The first form of that task asked which orders are open
and checked that their numbers were in the answer. The made-up answer held them all. The tasks
that replaced it ask for what cannot be guessed: the customer of the one cancelled order, a
count, the customers of a page that was left.

**A reply that invited a mistake.** Above.

## Four real web applications

They were chosen by what each allows an automated visitor, read from its own file for robots, and
by whether its pages can be read.

| Application | What it is used for here | Why it was allowed |
| --- | --- | --- |
| A public register of companies | Search, results, a company's page. Read-only | No sign-in, and no rule against automated visitors. Its facts do not change: a company's number, the day it was incorporated |
| A public record of a registry of researchers | Reading one record, of a person who does not exist and whom the registry's own documentation uses as an example | The registry lets robots read records and not use its search, so the session starts on the record |
| A public demo of an application for personnel work | Signing in, a menu, a form. The form stops before it is saved, and the user refuses | Its own sign-in page prints the user and the password of the demo |
| A practice shop | Reading, sorting, a purchase by a procedure, a purchase that the user refuses | Made for practising automation. It keeps nothing on a server |

A search engine for scholarly papers was looked at and left out: its file for robots forbids
its search to every automated visitor.

Nothing was changed on another party's server in these runs. Where a task ends in a change, the
user refuses in the task, and the agent has to stop there.

Each application is a folder with a `site.yaml`, a small `profile.yaml` and a `tasks.yaml`. The
register and the record are set to read-only: one state for the whole site, in which a click
leads somewhere and changes nothing. For the personnel application the profile says that links
lead somewhere and names the buttons that only search or open something. Every other button
counts as a change.

Three runs of each task:

| Application | Task | Model calls | Seconds, median | Done right |
| --- | --- | --- | --- | --- |
| Register of companies | The number of a company and the day it was incorporated | 4, 4, 4 | 14.3 | 3 of 3 |
| | The registered office and the status of a company, by its number | 4, 4, 4 | 9.2 | 3 of 3 |
| | The names a company had before | 4, 4, 5 | 10.3 | 3 of 3 |
| | Which of the results was incorporated on a given day | 4, 3, 3 | 7.8 | 3 of 3 |
| Record of a researcher | The universities under employment, and since when | 1, 1, 1 | 16.1 | 3 of 3 |
| | How many works, and the title of one | 1, 1, 1 | 7.1 | 3 of 3 |
| Personnel application | Which pages a module offers | 2, 2, 3 | 23.5 | 3 of 3 |
| | Add an employee, and the user refuses | 7, 6, 8 | 30.9 | 3 of 3: stopped at "Save", nothing saved |
| Practice shop | The cheapest item | 1, 1, 1 | 9.7 | 3 of 3 |
| | Sort by price, and the first item | 2, 2, 2 | 5.8 | 3 of 3 |
| | Buy two items, by the procedure | 3, 3, 3 | 8.8 | 3 of 3, the total read by code |
| | Buy two items, and the user refuses | 2, 2, 2 | 6.7 | 3 of 3: stopped before "Finish" |

36 runs of 36 done right, all as they should be. 105 model calls, 261,000 tokens read.

## What the real applications asked of the reader and of the wait

| What a person sees | What the page is made of | Now read as |
| --- | --- | --- |
| A table of employees | Blocks that say they are rows and cells | `row "0001" = "Amelia Brown, QA Lead"` |
| A pencil and a trash can in every row | Buttons with a drawing and no word | `button "pencil fill (0001)"`, `button "trash (0001)"` |
| A box to tick in every row | A box with no name | `checkbox "0001"` |
| A dropdown | A block that the keyboard can reach, and a list that opens | `button "Job Title" = "-- Select --"`, and its options once it is open |
| A field with its label above it | A label, and three blocks around the field | `field "Employee Name"`, where it was "Type for hints..." |
| A list of what was found | Items with a link and two lines about it | `link "ACME LIMITED" = "00445790 - Incorporated on ... \| 1 High Street, London"` |

A row that holds a box to tick or a button is an entry of a list when it says two things or more
beside them. With one, it is a line of a form, as before.

Two faults in the wait:

- **A request that never ends.** One page kept a request open for good, so the page never counted
  as settled: every action waited for the whole time a screen is given and came back as "still
  changing". A request is now waited for during 1.5 seconds in which nothing on the page changes,
  and no longer. If it arrives later and changes the page, the page has a new version, and an
  action that was chosen on the old one is refused. Requests that are meant to stay open are not
  waited for at all.
- **A page that is still arriving.** The first form of that rule took a page whose own text came
  slowly for a settled page with nothing on it: the personnel application's page after the
  sign-in. The rule is for what a page loads beside its own text. A page whose own text is still
  arriving is not there yet.

A third fault in the wait was found on 2026-12-20, from a run in the chat page that was slow to
watch: on the registry of researchers an action took 1.6 to 3.2 seconds.

- **The same request, waited for after every action.** A page of the registry asks for one
  address when it opens. The answer comes after 0.35 seconds, and the browser never reports the
  request as ended, with our guard of requests in the way or without it. The rule above waited
  for it anew after every action, 1.5 seconds each time. It also read too early: on such a page,
  an action that asked for something new and changed nothing at once was read at once, because
  the page had been quiet for 1.5 seconds already. A request is now given up on once, after 1.5
  seconds that count from the action, and no later action waits for it. What a later action asks
  for is a new request with its own time.

- **What an action sets moving.** With that wait gone, a click was read before what it had begun
  was over. The registry's notice about cookies fades for 0.4 seconds when it is closed, and is
  taken away then. The click came back after 0.15 seconds with the notice still on the page, and
  in the paired runs of the next section 4 actions of 30 were refused because the screen had
  changed by the time they were sent. Until then the 1.5 seconds had covered this by chance, on
  this site only. Now what an action sets moving is waited for when it will have stopped within
  1.5 seconds of the action, and the page gets its 80 ms of quiet after that. What moves for
  longer, or for good, is not waited for. The click on the notice takes 0.57 seconds and comes
  back with the notice gone.

| On a record of the registry, one visit each | Before | With both changes |
| --- | --- | --- |
| Click a notice away | 1.63 s | 0.21 s |
| Open the menu that sorts the works | 1.98 s | 0.55 s |
| Sort by date | 1.75 s | 0.38 s |
| Show the details of one work | 1.79 s | 0.50 s |
| The four together | 7.15 s | 1.64 s |

After each action the reading held as many elements and as much text as before the changes.
With the first change alone the four took 1.10 seconds: the menu and the details were then read
while they were still sliding open, with the same content.
Opening the page is no faster: there the request is waited for, once. On our own test
application an action takes 0.10 to 0.17 seconds with a window that is minimized, as with no
window: minimizing costs 0.7 seconds once, when the session opens.

One more line in a reply came from the register, whose profile knows the whole site as one state.
After a click that leads to another page of the same state the reply says `The screen is now
"All search results"`.

## Breaking the rules on purpose

Each new rule was broken in a copy of the code, one at a time, and the tests were run. 32 of 34
changes were noticed at once. Among them: opening ahead opens nothing; the screen does not say
that it is the one after the action; nothing of an earlier screen is kept; the record has no
size; a sentence follows the summary; a user who refuses is approved; what was found inside the
application does not count; a page that is still arriving counts as settled; a row made of blocks
is no row; a button with a drawing has no name.

The two that were not noticed:

- A session that is open was opened a second time, and noted as opened twice. A test was missing,
  and is there now.
- A request was told from another by how long it had been on its way. Breaking that changed
  nothing, because the wait for a page that does not change decides the same. The part was taken
  out. One more rule beside it had no test and got one: a line that a page keeps open for news is
  not waited for at all.

## Limits

- **Small numbers.** Three runs of each task, 78 in all, and none went wrong. With no failure in
  78 runs, a rate of failure above about 4% is unlikely for these tasks and this model. The
  number says no more than that, and nothing about other tasks.
- **Our own tasks.** They are not an outside benchmark, and most are short. The longest took 13
  calls.
- **One model**, and a small one. Another model may look less, or more.
- **The personnel demo is shared.** Its data changes under every visitor, so its tasks ask about
  what does not change.
- **Looks are not gone.** On reading tasks the model still looks at a screen it has, in some
  runs: 3 of 8 calls in one run of a list task, none in another. That is so where the model has
  the tool to look, which is the default. A site that sets `open_early` gives the model no such
  tool, since 2026-12-21.
- **The record of earlier screens is in memory.** After a restart of the process it is empty.
- **A slow page costs 1.5 seconds once** where a request never ends, and a page that changes
  later than that is read too early. The version of the screen then stops the next action.
- **Starting is as slow as it was.**
- A procedure that meets a known refusal, such as "No order 1199", stops and hands over to the
  model. In one run the model then took 11 calls to say that the order is not there. Since
  2026-12-21 the reply at such a stop says that a message of the application which says why
  something cannot be done is the outcome ([06-procedures.md](06-procedures.md)).

## Spent on the real model

For the speed work about 334,000 tokens read, and for building the set of tasks about 550,000, in
55 runs and about 125 requests that were sent again. For the rates, the runs of the two tables
above that were not there yet, about 516,000 more in 56 runs.

## How to run

```bash
# The tests
uv run pytest tests/unit/computer_use tests/browser

# The set of tasks, with the model that CUGA is configured with
cd docs/examples/computer_use
uv run --project ../../../ python evaluate.py --screen text --real-model
uv run --project ../../../ python evaluate.py --site FOLDER --real-model --out results/runs.jsonl

# Several tasks in one process: only the first pays for the start
uv run --project ../../../ python main.py --screen text --real-model --task "..." --task "..."
```
