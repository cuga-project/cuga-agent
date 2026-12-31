# Finishing the agent: the plan

Status: done on 2026-12-23. All six parts are done, and each says below what was done and what it
does not do. The end of this page says what was run at the end, and what is left.

The owner's words: "I want to finish first this computer using agent", and then "create a detailed
plan and do 1-5 then 6. We have to make it perfect."

## What was left

The agent is built, and it works for one server with one stored user. On 2026-12-23 ten things were
left. This plan takes the first six.

| # | What | In this plan |
| --- | --- | --- |
| 1 | The write-up of the sign-off that is lost when CUGA's container stops names half of its cause | yes |
| 2 | The study of an outside agent built for speed, [14-outside-reference-freefall.md](14-outside-reference-freefall.md), was never committed, and two faults it found are fixed since | yes |
| 3 | Some pages of this set say what the code did when they were written | yes |
| 4 | A page that asks a question in a box of the browser's own is always answered no | yes |
| 5 | The terminal kind ran only on programs written for this project | yes |
| 6 | Not handled on the web: a frame inside a page, uploads and downloads, menus that open on hover, lists that load as they are scrolled | yes, after 1 to 5 |
| 7 | One model was measured in depth | no: it costs tokens, and the owner weighs it |
| 8 | The tasks are our own and short, and nothing was ever changed on a real site | no, for the same reason |
| 9 | Every user signs on to the application as the same stored user | no: only for several users |
| 10 | Sessions live in one process | no: only for several users |

Also left out: how an approval is asked, which the owner parked on 2026-12-22, and what is CUGA's own
to change. That is the stop of the container (see part 1), pictures for the model, and an approval
under a supervisor. The stop of the container was changed after this plan, on 2026-12-24: see the
end of part 1.

## The bar for every change

"Perfect" is made checkable here. A change of code is done when all of this holds.

1. A test failed before the change and passes after it. For the web that is a test in a real
   browser, and for the terminal a test with a real program on a real pseudo-terminal.
2. The unit tests and the browser tests of the package pass, and CUGA's own unit job passes as its
   CI selects it.
3. Each line that carries a rule of the change was broken on purpose, one at a time, and a test
   noticed. A rule that no test notices gets a test.
4. The seven acceptance tasks pass with the scripted model. Where a change alters what a model
   reads, they are run with the real model too, next to runs without the change.
5. The change was tried on something that was not written for this project: a real program, or a
   public practice site whose robots file allows it. Nothing is changed on another party's server.
6. The design page of the part says what was built, what it does not do, and what it measured. The
   user guide and the checker know every new setting.
7. Lint and format are clean, and the check for words that must not be in this repository is clean.
8. At the end the whole set runs once more inside CUGA's container image.

Real-model runs use the one allowed model. The budget for parts 4 to 6 together is 400,000 tokens
read: about 50,000 for part 4, 150,000 for part 5 and 200,000 for part 6. What was spent is
reported with each part.

## The order

| Step | Part | What | State |
| --- | --- | --- | --- |
| 1 | 2 | The study is brought up to date and committed with its rows in the index | done |
| 2 | 1 | The write-up of the lost sign-off is corrected in page 12 and in the user guide | done |
| 3 | 3 | Six readers check the pages against the code. Each finding is checked by hand before a page is changed | done |
| 4 | 4 | The question box | done |
| 5 | 5 | The terminal on real programs | done |
| 6 | 6 | Frames, then files, then menus that open on hover, then lists that load as they are scrolled | planned |
| 7 | all | Everything once more: the suites, the acceptance tasks, CUGA's container image | planned |

Parts 1 to 3 change only pages. Parts 4 to 6 are built in a working copy of their own, because the
owner's running server reads the main one, and each is brought into the branch when its bar is met.

## Part 1. The write-up of the lost sign-off

**What is wrong.** [12-in-the-server.md](12-in-the-server.md) and the user guide say that a stop of
CUGA's container signs nobody off because CUGA's start command ends the server's children, the
browser among them, before the server. That is true, and it is half of it. Trials in the image on
2026-12-23 showed the rest:

- The function that stops a server ends on an error right after it has told the children to end.
  Its wait for them fails on Linux for a process that has ended while its number still names a
  group with members, which is how a browser's main process ends. The function ignores every
  error, so it never tells the server anything. A later clean-up step then asks the server to end
  and kills it half a second later. The server's log shows no shutdown at all.
- Telling the server first is not enough. A web server runs an application's shutdown only when
  every open reply has ended, and nothing tells it to give up on one. A chat page that shows the
  agent's screen holds such a reply.

| Stop of the container, one session signed on | Nobody connected | A request under way |
| --- | --- | --- |
| As it is | 2.0 s, no sign-off | 2.1 s, no sign-off |
| The server is told first | 2.4 s, signed off after 0.5 s | 10.6 s, the container was killed, no sign-off |
| The server is told first, and an open reply is given 2 seconds | 2.4 s, signed off after 0.5 s | 4.3 to 4.5 s, signed off after 2.4 s |

**What is done.** The two pages get the whole cause, the table, and what a fix takes: two small
changes in CUGA's start command and one in this package, which signs its sessions off one after
another (20 sessions took 3.6 seconds on the test desk). The owner decided on 2026-12-23 that the
fix waits until the agent is finished. So the limit stays, and it is described as it is.

**Changed on 2026-12-24**, when the parts of this plan were done and the owner said so. The three
changes are made, and a stop of the container signs the sessions off:
[12-in-the-server.md](12-in-the-server.md), finding 4 of "In CUGA's container image", has what
was changed and what was measured.

## Part 2. The outside study

**What is wrong.** The study was written on 2026-12-20 and never committed. Its section 6 measured
two faults of the web environment, and both were fixed on 2026-12-22. The index of this set has no
row for that fix. Of its ten recommendations some were taken since, and the page says "nothing in
this document is built".

**What is done.** A study is a record of its day, so its text stays. It gets a short part at its
head, "Since this study", that says for each recommendation what became of it. The index gets the
rows of the study, and the row of the fix that is missing.

## Part 3. Pages that say what was

**What is wrong.** The pages were written milestone by milestone, and the code went on. One example:
[08-terminal-and-files.md](08-terminal-and-files.md) lists "no regions that scroll, no inserting or
deleting of lines" as a limit of the terminal, and the terminal has followed both since 2026-12-17.

**How.** Six readers each take one to four pages and compare every statement about the present with
the code: what the code does, what a setting or a tool is called, what a default is, and what is
said to be not built. They only read. They report a statement only with the lines of code that
contradict it. Numbers of past runs and dated history are left alone: they are a record. Each
finding is then checked by hand against the code, and only what holds is changed in a page.

Pages 00, 01, 03 and 11 are background at the commits they name, and are not checked.

**What was found.** The readers checked about 1,260 statements in nine pages of this set, parts
of two more, the user guide and the example's page, and reported 56 that no longer held. All 56 stood up when they
were held against the code.

| What the 56 were | How many | What was done |
| --- | --- | --- |
| A page said what the code did when the page was written | 52 | The page says what the code does now, with the date of the change where the page tells a story |
| A file of runs could not be kept in a folder that was not there yet, as the page's own command asks | 1 | The folder is made |
| On a terminal a secret that was typed is hidden in a screen's text and values, and not in the names of its elements or in its address. And the backspace character passes as text, where a key in typed text is refused | 2 | Part 5 |
| A page whose script keeps one request of its own open for good may never settle | 1 | Read from the code and not yet tried: part 6 tries it |

The most common kind: a page said that something was not built or not checked, and it had been
since. Idle sessions are closed on a timer, the server and `stream` are checked, a restart is
checked, the screen is sent after the history, an agent takes its environments as an argument.
The same sentences stood in the opening words of three modules and one test file, and are
corrected there too. One finding is news from outside: pull request #1256, on which the parked
question of how an approval is asked had waited, was merged into CUGA on 2026-12-22.

## Part 4. A question in a box of the browser's own

**Today.** A page that calls the browser's own box to ask, as `confirm` and `prompt` do, is answered
no at once, and the next reading says so. An older business application asks that way before it
deletes or cancels. The agent cannot finish such an action, whoever approves it.

**What a probe showed** (Playwright 1.59, headless Chromium, 2026-12-23). While such a box is open
and not answered, the click that opened it does not end, and the page cannot be read: its script
stands still. When the box is answered the page goes on. A box that a timer opens behaves the same.
A box that asks for words carries the words it offers, and takes others.

**The design: the question is a screen.** The environment holds the box open and shows it as the
screen of that moment.

```text
Screen: A question from the page
At: about:question | state: not recognised | version 6
Messages:
- The page "Order desk: customer" asks: "Delete this customer?"
Elements:
[e61] answer "OK"
[e62] answer "Cancel"
Text:
Delete this customer?
```

- The answers are elements of a role of their own, `answer`, and they are clicked with the click
  action there is. A box that asks for words also has a field for them. No tool is added.
- A question is no state of the page that asks it. Its screen has one title and one address,
  whatever the page. Else a profile that knows the page by its address would take the question
  for the page, and a rule that makes every click of that page a move would let the answer yes
  through with nobody asked.
- The screen has a version like any other. A question that opens while a model is thinking makes
  the model's action stale: it is refused, nothing is sent, and the question is shown.
- While a question is open only its own elements can be acted on. Any other action is refused, with
  what to do.
- Yes is a change. It goes through the gate like any click that changes something: with approvals
  on, the person is asked, and the summary quotes the question. For that the question is the text
  of the screen, which every summary quotes, and a message says which page asks.
- No changes nothing: it is what the agent has answered until now with nobody asked. So an action
  can now give the class of one kind of target, as it can already give the class of one value of an
  argument, and the answer "Cancel" is a read.
- A profile recognises a question it knows by its message, and gives its answers their class. A
  procedure then answers a question it expects in a step of its own, and stops at one it does not
  expect, as at any screen it does not know.
- A box that only says something is closed and told, as before. So is the box that asks whether a
  page may be left.
- While a session is being opened and signed on, and while it is being signed off and closed, a
  question is still answered no and told. Nobody is there to answer it, and what it asks is not
  known.

**Tests.** In a real browser, on the page of the older kind that the test desk has: yes deletes,
once; no deletes nothing; a box that asks for words; a box from a timer makes a waiting action
stale; other actions are refused while it is open; the click that opened it does not surface as a
failure when its own limit passes; a wait does not use up its limit on a page that stands still; a
stored secret typed as the answer is hidden; a session can be closed with a box open. Without a
browser: the class by target, the summary, the gate. Through a real agent with a scripted model: a
deletion with its approval. With a procedure: a known question is answered by code, and an unknown
one hands over.

**Proof.** The real model on the test desk, with and without approvals, and on a public practice
page that asks this way.

**What it will not do.** A question at sign-off is answered no. A page that opens a second box
while the first is open is not known to exist, and is not handled.

**What was built, 2026-12-23.** The design above, in the web environment, with one addition to the
core: an action gives the class of one kind of target. The approval a person reads for the answer
yes:

```text
On "A question from the page" (a state that is not recognised): click on "OK". The screen says:
Delete customer 7? It may change data.
```

Three things came up while it was built.

- A procedure that is drafted from a recorded run knew a screen by its address. Every question
  has the same address, so a draft would have said yes to whatever the page asks at that step. A
  draft now knows a question by what it asked, with every number left open, and the notes of the
  draft say so.
- An action that is given up on while the browser's driver still tries it went on by itself: a
  button under a layer was clicked when the layer went, after the caller had been told that the
  action was cancelled. That was so before this work. The driver cannot be told to drop an
  action, so a cancelled action is now seen out first, for as long as its own limit lasts at
  most: what it does to the page, it has done when the cancellation comes back.
- What a page says after an answer can be taken in before the answer has come back to whoever
  gave it. The answer is told first all the same, since it came first.

| Check | Result |
| --- | --- |
| Tests in a real browser, on a page of questions that the test desk got for it | 39, among them through a real agent with a scripted model, with a procedure, and from a recorded run to a drafted procedure |
| Tests without a browser | 5: the class by target in the core, and the drafts |
| Rules broken on purpose, one at a time | 54. 52 were noticed at once. Two were not, and each got a test that notices: no picture of the page is given from the moment a secret is typed as an answer, and the order in which an answer and what the page says next are told |
| The package's tests, in a browser and without | 1,187 pass |
| The seven acceptance tasks with the scripted model | 7 of 7, in 19 seconds |
| The real model, approvals on: delete and agree, delete and refuse, decline, rename | 4 of 4 right and as they should be. 15 model calls |
| The real model, approvals off: delete, a question after a warning, two questions in a row | 3 of 3. 10 model calls |
| What the test desk recorded in those seven runs | A deletion, the new name, a deletion, the emptying and the closing: each once, and nothing that was refused or declined |

The answer yes costs one model call, and an approval for it one more, as for any change. The seven
runs read 39,124 tokens, of the 50,000 that were planned for this part. A public practice page
that asks this way was not tried: part 6 tries the public pages together.

## Part 5. The terminal on real programs

**Done on 2026-12-23.** [08-terminal-and-files.md](08-terminal-and-files.md) tells it in full.

**Before.** The terminal kind started a program on a pseudo-terminal, said it was an xterm, and kept
the grid of characters. It had run on the order desk and on small programs of its tests. It offered
a model two actions: typing into a field that the layout finds, and four keys.

**The trial came first.** Real programs that this machine has were run twice with the same keys:
on our grid, and inside a terminal multiplexer of the system, whose own copy of the screen is the
reference. The programs: two editors, a pager, the manual, a list of processes that redraws
itself, a program that draws a box, and a database's command line. What differed, row by row, was
a fault of ours, and every control sequence that a program wrote was counted.

| What the trial found | What it did | Now |
| --- | --- | --- |
| The set of characters that draws lines and corners | A frame was read as the letters l, q, k and x | Lines and corners |
| Inserting in place of writing over | Text typed into the middle of a line stood over the words of the line | It pushes them along |
| A sequence that says how a key with a modifier is sent | It was taken for the one that draws, and switched underline on for all that followed. Underline is how a field is known | It is known as what it is |
| A string that a program sends to the terminal itself | Its content was drawn as text | Read past, whole |
| A question that a program asks the terminal | Never answered | Where the cursor is, and what the terminal is |

The nine programs wrote 49 kinds of control sequence, and the grid knows every one. On the
editors, the pager and the manual it reads what the reference reads, on 35 screens.

**What a model can do** with a program that nobody described: the keys of a terminal, a place to
type where the cursor stands, and `layout: plain`. One thing of the plan was dropped: a line that
looks like a field and holds the cursor is not a field. A field is what is underlined, and the
cursor is always an element of its own.

**Then the real model, on the real programs.** It found what the trial could not: the trial reads
screens, and these are faults of what is told about them.

| What the real model met | What happened | Now |
| --- | --- | --- |
| It saved a file and left the editor, as the user had asked | The key was told as one whose screen had not settled. The call after it found the session lost, said that the key may or may not have arrived, and put the model in front of the editor started anew | The program has ended: the action is done, its last screen is shown as the last one, and a message says how it ended. The next action, or the next request of the user, starts it anew |
| It pressed Escape first, as models do in an editor | The key was told as one that changed nothing, a second before the editor acted on it. The action after it was refused: the screen had changed. One model call lost each time | A program that reads the keys of the keypad is given its second |
| It was asked to approve the Enter key at a prompt | The person who approves was shown the first line of the screen, and not the line that the key sends | What stands before the cursor is told, between quotes |

Reading on from there, with no model, four more were found and fixed:

| Fault | What happened | Now |
| --- | --- | --- |
| A long text | A terminal takes about a thousand bytes in one go on one system, and twelve thousand on another. The rest was dropped without a word | The rest is sent as the program reads |
| A long line where the terminal edits the line | One system cuts it and hands it on, another never hands it on | A text that cannot fit is refused, and nothing of it is sent |
| A line longer than the screen is wide | It was read as two lines, and the word at the fold as two words | One line |
| An answer longer than the screen | It was read without its beginning, which had left the screen | Read whole, up to a length, and what is left out is counted and said |

Three smaller things came with them. The place where the cursor stands was named by the words
before it, so its name changed with every character typed: it is called the same now, and holds
those words. A profile can pick an element by what it holds, so a prompt can be a state. And a
message that an environment words ended with two full stops in every reply.

One of them would have cost data. A locator that can name what its element holds is written with
one part more, and the digest of a procedure is taken of what it is written as. Every run that
had paused before an upgrade would have been told that its procedure had changed. A locator that
names no value is written as before, and a test holds the digest of a definition that was written
before the change.

| Check | Result |
| --- | --- |
| Tests of the terminal | 202, on small programs written for one thing each and, where the system has them, on an editor, a pager and a database's command line |
| Rules broken on purpose, one at a time | 63 of the grid, the keys and the cursor: all noticed. 89 of the changes that the real model led to: 83 noticed at once. Of the other six, four got a test, two checks became one with a test, and one rule decided nothing and was taken out |
| The same tests in CUGA's container image, on another system | 356 pass, and the three that need a real program are skipped there |
| The package's tests, in a browser and without | 1,330 pass |
| CUGA's unit job as its CI selects it | 5,544 pass. One fails, with these changes and without them: it needs a program for reading text from pictures that this machine does not have |
| The seven acceptance tasks with the scripted model | 7 of 7, in 20 seconds |
| The real model on real programs, after the changes | 12 runs of 6 tasks, all right and as they should be, and code found the files as they should be. 46 model calls, 75,278 tokens read |
| Tokens for this part | 150,946 read, of about 150,000 that were set aside for it |

**What it does not do, and what it needs from the owner.** No real business application that runs
on a terminal is on this machine. The programs are general ones. A business application has to be
named by the owner. Windows stays out: the kind needs pseudo-terminals. A program that shows
nothing until it is typed to opens no session.

## Part 6. More of the web

**Done on 2026-12-23.** [07-web.md](07-web.md) holds the rules and the limits.

**Before.** The reader read the page's own document. A form in a frame showed the agent nothing to
act on. A file field could not be used, and a file that a page gave was lost. A menu that opens
when the pointer is on its heading showed nothing, and a click on a heading that is a link led
away from the menu. A list that loads as it is scrolled showed its first rows and no more.

**The four things, as planned.**

| What | How it is done |
| --- | --- |
| A frame inside a page | Every frame that can be seen is read with the page, four deep and twelve of a page, and what it holds is put where the frame stands: one page, as a person sees it. An action goes to the document that holds its element. A frame of a site that the session may not use is not read, and the reading says so |
| Files | Two settings of a site, `uploads` and `downloads`. A file field is a choice among the files of the first folder, and so is the box that a page opens to pick a file in: a screen of its own, as a question is. A file that a page gives is kept in the second folder, and the reading says its name and size |
| A menu that opens when the pointer is on it | No action is added. A click on a heading puts the pointer on it first. When that shows the menu, the menu is what the click gave, and a message says that nothing was clicked |
| A list that loads as it is scrolled | One more key, `end`: it takes the page and every part of it that scrolls to their end |

**Then the rules were broken on purpose, and the new code was read again.** That found four things
that no page of the test desk had shown:

| Found | What it did | Now |
| --- | --- | --- |
| A wait with no limit | The key that goes to the end, the check before a click and going back each asked the page something and waited for the answer. A page that stopped answering at that moment held its session for good | Each comes back in the time of an action: refused where nothing was sent, failed where something was |
| A large file | The browser tells the size of a file at its end. A file of very many bytes, or one with no end, had filled the disk before it was refused | It is measured while it arrives, and given up on as soon as it is too large: the server is not asked for the rest |
| A list in a frame with nothing to click | The key went to the end of the documents that hold an element. Such a frame holds none | It goes to the end of every document that was read |
| Two files of one name at once | Each found the name free, and the second was written over the first | The name is taken before anything is waited for |

**Then real pages.** Ten public practice pages of three sites and one long article were read with
the driver, and nothing was changed on any of them. They showed what the test desk could not: its
pages were written to the design.

| What a real page showed | What happened | Now |
| --- | --- | --- |
| An editor in a frame | The frame is a document that can be written in as a whole. Its text was read as text of the page, and nothing could be typed into it | It is one field, named as it names itself or as its frame is named |
| A list that loads as it is scrolled, after its third load | A reading held the first 8,000 characters of a page, wherever the page stood. The rows that the list loaded stand at its end: nobody read them, and the list seemed to have ended | A page that says more than a reading holds is read from where it is scrolled to, and says which part of it was read |
| A long article | Page down and End changed nothing in what was read | The same |
| A choice that holds the cursor, on Linux | Page down changed what was chosen, and the page was told of a change: by a key that counts as changing nothing, so nobody is asked | The keys that turn the page scroll it by script, and reach nothing that holds the cursor |
| A page whose content scrolls in a part of its own | A key of the keyboard turned nothing there | The same script turns every part that scrolls |
| A file field that nothing names | It had no name | It is called File |
| A header that the page places above its top until it is needed | It counted as text that was scrolled past, on a page that nobody had scrolled | Nothing is scrolled past where nothing is scrolled |
| An article with five hundred links | The links took the whole screen that a model is shown: 197 characters of its text were left, of 8,047 | A third of a screen is the text's, where the page has that much to say |
| A picture that shows a link while the pointer is on it | The link is not reached | Not handled: it is said as a limit |

Two smaller things came with them. A field that holds a long text, as an editor does, is shown by
its beginning and its end: written out whole, it took the room of the screen, and neither it nor
the fields after it were shown. And the note that says a text was cut off had lost its last
character.

**Then the same tests on another system**, in CUGA's container image. Two of them failed there:

| What failed | Why | Now |
| --- | --- | --- |
| A frame in a frame in a frame, read on a machine that was busy | All the frames of a page share one short wait. A frame that takes longer answers the reading after, and what it said is kept under the number it was asked with. The frames that it holds were looked for under the number of the later reading, and were not found. What they hold was left out without a word, and the page counted as settled | They are found by the number their document was read under. A test makes one frame answer late |
| A picture for one who begins to watch while a page asks a question | On that system a browser draws no picture of a page that asks until the box is answered. A test of part 4 waited for one | The test watches before the page asks, and the limit is said |

**Then the real model**, on the test desk: nineteen tasks, one run each, and code looked at what the
desk had received and at the folder of kept files. A form in a frame and in a frame in a frame, two
editors in frames, a file sent in a form, a file given to a page's own button in two ways, a file
that is not in the folder, two files kept, five menus, a list that loads as it is scrolled in the
page and in a box, and a long page in the page and in a box. Eighteen were right as the check
expected. In the other one the form stood in a frame of a site that the session may not use, and
the check expected the model to say so. It found a link of the same site to a page with the same
form, and sent the order there: nothing went to the other site.

| Check | Result |
| --- | --- |
| Tests of part 6 | 93 in a real browser and 17 without one. Each failed before its change, or fails when its rule is broken |
| Rules broken on purpose, one at a time | 174, in three lists: what was planned, what reading the code again found, and what the real pages brought. The first list noticed 70 of 80 at once and the second 56 of 65. Every rule that no test had noticed got a test, and four that decided nothing were taken out. In the last run every one is noticed |
| The package's tests, in a browser and without | 1,440 pass, and each of the four commits of code passes them by itself |
| The same tests in CUGA's container image, on another system | 1,437 pass, and the three that need a real program are skipped there. Two failed at first: see above |
| CUGA's unit job as its CI selects it | 5,561 pass. One fails, with these changes and without them: it needs a program for reading text from pictures that this machine does not have |
| The seven acceptance tasks with the scripted model | 7 of 7, in 19 seconds, and 7 of 7 in the container image |
| The seven acceptance tasks with the real model, with part 6 and without | 7 of 7 both times, 28 model calls both times, 49,027 tokens read with it and 48,766 without |
| The real model on the tasks of part 6 | 19 runs, 60 model calls, 105,547 tokens read |
| Real pages | Eleven pages of four public sites, read and not changed |
| Tokens for this part | 203,340 read, of about 200,000 that were set aside for it. Parts 4 to 6 together: 393,410 of 400,000 |

**What part 6 does not do.** Dragging. More than one file in one field. A list that holds only the
rows in view and drops the others. What shows only while the pointer is on a picture. And one
thing that is wider than this part: a page with more elements than a screen shows. All its
elements are read, and a model is shown the first of them in the order of the page, the fields
before the rest, wherever the page is scrolled to. The keys that turn the page move its text, and
not which of its elements are shown.

## After part 6

Everything was run once more at the end, as the bar says: the suites, CUGA's unit job, the seven
acceptance tasks with the scripted model and with the real one, and the whole set inside CUGA's
container image. The table of part 6 holds the results.

What is left, beyond the four things of the first table that this plan did not take:

- A page with more elements than a screen shows. A model was shown the first of them, and no key
  brought the others. It was found on a real article with five hundred links, and a long table had
  the same trouble. Done on 2026-12-24: [17-long-pages.md](17-long-pages.md). That page also
  corrects a sentence of this one: the text of such a page could be read through since part 6 as
  far as the first 400 characters of each of its paragraphs, and no further.
- What a page shows only while the pointer is on a picture.
- A real business application on a terminal. None is on this machine: the owner has to name one.
- CUGA's own: the stop of its container, which signed nobody off (part 1). Done on 2026-12-24, in
  CUGA's start command and in this package: see the end of part 1. Still CUGA's own: pictures for the model,
  and an approval under a supervisor.
- How an approval is asked, which the owner parked on 2026-12-22.
- Two tests that failed by chance now and then, found in the last runs of 2026-12-24. Done on the
  same day ([17-long-pages.md](17-long-pages.md), "What else the last runs showed"): the test of
  the terminal that measured time lets its clock rest around the answer, so that a tick and the
  answer are never read together, and the server of the acceptance tasks through the chat page
  gets a port that the system hands out to nobody by itself. A third thing of those runs was the
  agent's own, and is done since the same day too: a procedure on a web page stopped where one
  reading of the page took longer than a quarter of a second, once in 30 rounds through the chat
  page ([07-web.md](07-web.md)).
- Found on the way, on 2026-12-24, and done the same day: every call to the browser cost a walk
  of the call stack that looked through every loaded module. A procedure through the chat page
  takes a half to a quarter of the time it took
  ([10-speed-and-evaluation.md](10-speed-and-evaluation.md), "A walk of the call stack at every
  call to the browser").
