# A page that holds more than a screen shows

Status: built on 2026-12-24. This is the first thing that [15-finishing.md](15-finishing.md) left
when its plan was done. What it does not do is at the end of this page.

The owner's words: "ok do the elements of a long page".

## What was wrong

A screen is what a model is shown of the application at one call: text of at most 6,000 characters,
or what the site sets as `screen_limit`. A page may hold more than that. Until now the reader read
all the elements of a page, and a screen showed the first of them that fitted, in the order of the
page, wherever the page was scrolled to. The rest was counted: "(401 more elements are not shown)".
No key brought them.

Reproducing that on the code as it was showed that the elements were one of four holes.

| What | How it showed |
| --- | --- |
| The elements beyond the first | A model was shown the same first elements on every screen. The keys that turn the page moved the text of the page, and not its elements |
| Text that a screen had no room for | A page whose text a reading held whole, up to 8,000 characters, was read whole wherever it stood. Where a screen had no room for all of it, the screen ended with "(text cut off)", and the keys moved nothing: the same screen came back |
| A block that says more than a line | A paragraph, or a record that is one block of lines, was read as one line, cut after 400 characters. Of a long paragraph a model got the beginning. The page that reported on part 6 said that the text of a long page could be read through: it could, as far as the beginnings of its paragraphs |
| What a name stands for, in a list of names | The pair was read as a field, whatever the length of what it holds. A page that explains things is written that way, and a field that holds more than 400 characters is shown by its beginning and its end |

Each was measured with one script, which presses `page_down` until the screen stops changing and
counts what a model was ever shown. Four pages were written for it, and one real page was read: a
long article of a public encyclopedia.

| Page | What a model was ever shown, before |
| --- | --- |
| 500 links in a list, and one more link at the foot | 201 of 501 elements. Never the link at the foot |
| A list of 300 orders, each with a button | The first 21 orders. The other 279 never |
| 150 links, then 6,400 characters of text | 29% of the text |
| A record of 400 lines in one block | Its first 400 characters |
| The real article: 533 elements, 31,000 characters | 183 of the elements, in 20 presses. The first 121 links again on every screen |

## What is done

One rule covers the four. A page that holds more than a screen shows is shown part by part. A part
is the elements and the text of one stretch of the page, as much as a screen holds, in the order in
which they stand. The keys that turn the page show the next part and the one before, and each part
begins exactly where the other ends.

The screen of such a page says so in a line of its own, above the messages of the page:

```
Screen: Order desk: a page that holds much
At: http://desk.example/many?what=table | state: orders | version 2
Only a part of this page is shown: it holds more than a screen shows. Before this part: 45 elements and 26 characters of text. After it: 512 elements and 18 characters of text. The keys page_down and page_up show the next part and the one before, and end shows the last.
Elements:
[e46] row "70023" = "Customer 23, open, Order 70023 is told here in sentence 1, at some length. ..."
[e47] button "Cancel (70023)"
[e48] row "70024" = "Customer 24, closed, Order 70024 is told here in sentence 1, at some length. ..."
```

And the reply to a key says which part is shown now: "The next part of the page is shown now.",
"The last part of the page is shown now.", "The part before is shown now." With nothing said, a
real model took a key that turned a page to have done nothing (see
[06-procedures.md](06-procedures.md)).

### In the core

The core does not know what a page is. It got one small thing: an observation may name the part of
its state that a screen shows.

| Rule | What it means |
| --- | --- |
| An observation holds all of the state, and may name a part of it | `Observation.part` is a `Part`: which of the elements and which lines of the text a screen shows, what the environment calls such a state ("page"), and what brings the other parts, in the environment's own words. Code still finds every element and every line, wherever the part stands: a signature of a state, a step of a procedure, the check of a gate |
| Another part is another screen | The part is in the digest of the observation, so the version rises when the part moves. A state that is shown whole has the digest it always had: a test holds two digests that were computed before this change |
| The screen shows the part, and says what stands around it | `render` writes the elements and the lines of the part, and the line above. A part that is larger than the screen, because it was measured for another one, is cut as before, and counted |
| An environment measures its parts with the screen's own measure | `render.room_in_parts` says how many characters a part may take, `render.takes` how many one element or one line takes, and `render.fits` whether a screen shows all of a state. The room does not depend on the version of the screen, on whether it has settled, or on what its state is called: see "What the tests found" |
| An environment is told how much a screen holds | The adapter shows screens of `screen_limit` characters, and the environment measures parts for them: the two go by one number. An environment that has `screen_limit` gets it set when the adapter makes it, behind the profile's masks. One that shows every state whole has none, and nothing changes for it |
| What an earlier screen held is the part that it showed | The record of earlier screens in the prompt holds what the model saw, and not the beginning of the page each time |
| A key that brings another part is told as that | `what_changed` in the stepper. A part that begins where it began is the same part, also when it holds more than it did: then the line says what changed on the page, or "More of the page stands after this part now." |

`parts.py` is new, and nothing in it knows of a kind of environment: the lines and the elements as
one sequence, how much of it one part holds going on from a place or ending at one, where the
application stands when something else scrolled it, and how the beginning of a part is found again
in a later reading.

### On the web

| Rule | What it means |
| --- | --- |
| The whole page is read | Every element, as before, and now all of the text: up to 400,000 characters, and a page that says more says so in a message. Which part a screen shows is decided outside the page, with the elements, so that a part is elements and text together |
| A block that says more than a line is several lines | Cut between two words, at 400 characters at most, and nothing is left out |
| In text that is kept as it was written, a new line is a new line | A record or a listing in one block is read line by line |
| What a name stands for is a field only where that is short | Up to 400 characters, which a screen shows whole. What says more is text, and is read as text |
| A line knows how many elements stand before it | So the lines and the elements are one sequence, in the order of the page, also with what a frame holds put in where the frame stands |
| A part goes by what a screen holds, and not by the window of the browser | The two are not the same measure. Of a grid of 900 small links the window shows all at once and a screen holds 293: no turn of the window brings the others. Of a list of 500 links the window shows 34 and a screen holds 185: a turn by the height of the window shows again most of what the screen showed. So the next part begins at the first line or element that this one did not show, and the page is turned to it |
| The page is turned along | What begins the part is brought to the top of the window, and of every box around it that scrolls by itself: a person who watches sees what the screen shows, and a list that loads when it is scrolled is scrolled |
| The end key shows the last part, as much as a screen holds | Counted back from the end, when the page has settled: a list that loaded more meanwhile is shown at its new end |
| A page that a screen shows whole is turned on | Nothing more of it is there to show, and nothing says that a part is shown. The key that goes on is pressed for what such a page does when it is scrolled. It is turned a page at a time, six at most, until it reads otherwise than it did or is at its end: so a list that holds only the rows in view still shows the rows of the next page, and not its last |
| Before a part is left, the rest of it is brought through the window | Many pages write what stands further down only when it comes into view, and a part may be longer than the window. Taken from the beginning of one part to the beginning of the next, the page never showed what stands between, and never wrote it. The page is turned a page at a time, six at most, until what comes after the part is in view |
| Where the page writes something on the way, the screen goes on with that | Into the part: the screen goes on there, and what stood before it was shown. At the end of a page whose last part was shown: a list loaded more, and what it loaded is the next part. Where the part begins: the part is shown again, three times at most, or a page that writes there whenever it is scrolled would be shown that part for good |
| What is new on a page is told from what says other words | An element is new when its node has no id yet, and a line when the element that holds it was first read after the screen was made. A line that counts the rows of a list, or a bar that says how far the page is scrolled, was not written: it says other words |
| A part begins where the keys took it | And is found again in the next reading by the element that follows its beginning, and the lines before that. Where no element follows, by the element before. Never by the end of the page: a list that loads more writes its rows there |
| Without that it begins where the page stands | At the top of a new page. Further down where the page was opened at a place, where going back brought it as it was left, or where something other than a key scrolled it since the last screen: a link that leads to a place on the same page, a script |
| Where a page stands is the first place after what was scrolled past | In the window, or in a box that scrolls by itself. What is pinned, as a bar that stays at the top however far the page is scrolled, says nothing about where the page stands |
| A part stays while the page shows some of it | A click brings its target into view, and that scrolls the page a little. The screen is still the one that was read |
| A page that stands where it stood keeps its part | Whatever the window shows: a key of this session may have left the page at its end, with the part far above the window |
| The same screen but for a clock has the same part | A part that begins where it began ends where it ended, when the page holds what it held but for what changes by itself: for as long as a screen shows all of it |
| A page is scrolled at once, whatever it asks for | A rule of its style that asks to be scrolled slowly, or a script that asks for the same. A page that is on its way for half a second was read in the middle of that, standing at neither place |
| A page that its own script moves frame by frame is waited for | From the moment the script asks to move it, by either of the two ways there are to ask, until the page has stopped for a moment: and no longer than what an action began is waited for. Such a script may begin so slowly that the page has not moved by a point after several frames. Scrolling that was under way before the action is the page's own, as a line of news that runs by itself |
| A reading is given the time that the page takes | A quarter of a second, as before, and three times what the last reading took where that is more, up to what an action is given. A page of very many elements answers, and takes longer over it on a machine that is slow |

## What was chosen, and what was not

**Parts by what a screen holds, and not by the window.** The window of a browser is measured in
points and a screen in characters. On a page of small links the window shows more than a screen
holds, and on a page of large pictures less. A turn by the height of the window leaves links out
on the first and shows the same lines twice on the second. So the driver counts.

**The order of the page, and not what is in view.** A part is a stretch of the page in the order in
which the page is written. Two columns side by side are read one after the other: the first to its
end, then the second. Reading what the window shows of both would follow the eye, and it needs a
rule for every way a page may be laid out. The order of the page needs none, and nothing is left
out whatever the layout.

**The environment measures, the screen shows, and one number serves both.** Three ways were
weighed. The screen could cut and tell the environment where it stopped: then two parties hold the
place, and a step that code takes, with no screen, has none. The core could turn the parts by
itself, with a tool of its own: then a page would be turned in two ways, by the keys for a list that
loads and by the tool for the parts, and the owner wants fewer tools, not more. So the environment
turns its own parts, by its own keys, and measures them with the function that the screen is
written by.

**The observation holds all of the page.** A part could have been all that an observation holds.
Then a procedure that clicks a link at the foot of a long page, which works today, would have to
turn the page first, and a signature that looks for an element would not find it. Code goes on
finding everything. Only what a model is shown is the part.

**A line of the screen, and no message.** That a part is shown is said by the screen itself, above
the messages. A message of the page is kept in the conversation with every reply, and this line
changes at every turn.

**No new action.** A model reaches any place of a long page with the keys it has. Whether it does
so in few enough calls is in "What was measured". A way to go to a word on a page at once, as a
person searches a page, was thought through and not built: it is the owner's to weigh, since it is
one more thing for a model to choose from.

## What the tests found

A test was written before each change. These faults were not planned for: tests and trials found
them.

| Found by | What was wrong | What was done |
| --- | --- | --- |
| A real agent with a scripted model on 120 orders | The version of a screen is written above its elements. When it went from 9 to 10, that line was a character longer, a part held one row less, and the screen that had just been shown was another one by the next reading: the model's next key was refused, "the screen changed" | A part is measured with a version of as many digits as one may have, and as of a screen that has not settled |
| Reading the code again | The same for a clock: on the first reading on which a page is known as one with a clock, the screen says so in two more lines | The same screen but for what changes by itself keeps the part it had |
| The desk's list that loads more | The beginning of a part was counted back from the end of the page where no element followed. Twenty rows came, and the part began twenty rows later | It is counted from the element before |
| A page that writes its sections when they come into view | Fifteen of sixteen sections were never written: the page went from the beginning of one part to the beginning of the next | The rest of a part is brought through the window before the part is left |
| The same list, once more | After the key that loads more, the page stood at its end and the part far above. The next reading took the page to have been scrolled by something else, and showed where it stood: forty rows were left out | A page that stands where it stood at the last screen keeps its part |
| A practice page with a list that never ends | Every part took four presses: the part was shown again whenever the list loaded | What a page writes after a part is nothing to stay for, and what a list loads at the end of the page is the next part |
| The test of a page that scrolls slowly, in the whole run | The page was read before it had begun to move: it passed three times alone and failed in the run | The page is scrolled at once, whatever it asks for |
| The test of what a reading holds | One block of 480,000 characters was read whole: the limit was looked at between two blocks only | It holds inside one block too |
| CUGA's container image, the first run | A page that a screen shows whole, with a list that loads more at its end. One page down did not reach the end with the letters of that system: nothing was loaded, the same screen came back, and the list seemed to have ended | A whole page is turned on until it reads otherwise or is at its end |
| The same image, the second run | A page of 900 links took longer to read than the quarter of a second that a reading was given. Every key was refused: "the page is on its way to another one" | A reading is given three times what the last one took |
| The same run | A page that a script moves frame by frame was read before it had moved by a point | What a script asks of the scrolling is noted when it asks |
| The same image, on a day when the machine was busy | Six tests of pages with frames failed, each with "the screen changed". Before an action the page is read once more, and a frame that took longer than the short wait of the frames was left out of that reading. That fault is as old as the frames, of 2026-12-23: a reading takes longer now, which shows it sooner | Before an action the page is read with every frame that answers in the time of an action ([07-web.md](07-web.md)) |
| Reading which test had noticed each broken rule | One rule was noticed by a test of something else. On a page that changes whenever it is scrolled, the page itself was not turned to where the next part begins: the part was right, and a person who watched saw another place | What comes after a part is found before the page is turned |

## What it does not do

- **A list that holds only the rows in view.** Such a list writes a row when it is scrolled to and
  drops it after. Its rows of the moment are read. On a page that a screen shows whole the keys turn
  the list by a page, as before. On a page that is shown in parts the keys go by the parts, and
  such a list is turned only where a part begins in it.
- **Going to a place at once.** A model goes through a long page a part at a time. One row among
  three hundred takes as many calls as parts stand before it, or the `end` key and the parts after
  it. Nothing takes it to a word on the page, as a person searches a page. See "What was measured".
- **What a row says beyond 300 characters, and the line about a link.** It is cut, with a mark that
  says so, as before. What a field holds beyond 400 characters is shown by its beginning and its
  end.
- **Two columns side by side.** They are read in the order of the page: the first to its end, then
  the second. A model that wants the second column of a page whose first is long turns the page
  until it comes.
- **A bar that stays where it is.** Its elements are shown with the part in which the page writes
  them, the first as a rule, and not with every part. A model that needs one of them from a later
  part acts on it by the id that it was read with: an element keeps its id.
- **The end key.** It takes the page to its end at once. What a page writes only when it is
  scrolled to, between where it stood and its end, is not written by that.
- **A mask of the profile that makes a line longer.** A part is measured before the masks of the
  profile are applied. A value that is hidden takes eight characters, whatever it took. A fiftieth
  of the screen is spare for that. Where it does not do, the screen cuts the end of the part and
  counts what it cut, as before.
- **A page that says more than 400,000 characters.** What stands after that is not read, and a
  message says so.
- **A page that its own script keeps moving** for longer than what an action began is waited for,
  one and a half seconds: it is read where it stands then.
- **Other kinds of environment.** The terminal shows a screen of its own size, and what left it is
  read with the next screen ([08-terminal-and-files.md](08-terminal-and-files.md)). The core lets
  any environment name a part. Only the web does.

## What was measured

**What a model is ever shown of a page.** One script presses `page_down` until the screen stops
changing, and counts. The first four pages were written for it. The others are real pages of four
public sites, which were read and not changed.

| Page | Before | Now |
| --- | --- | --- |
| 500 links in a list, and one more link at the foot | 201 of 501 elements | All 501, in 3 parts |
| A list of 300 orders, each with a button | 21 orders | All 300, in 16 parts |
| 150 links, then 6,400 characters of text | 29% of the text | All of it, in 2 parts |
| A record of 400 lines in one block | 400 characters | All 54,000, in 11 parts |
| A long article of a public encyclopedia: 533 elements, 31,000 characters | 183 elements in 20 presses | All of it in 11 presses. One part was shown twice: the page wrote a notice into it while it was turned |
| A table of 240 countries on the same site: 1,367 elements | 108 elements | All of them, in 14 parts |
| A practice page with a table of fifty rows | 17 rows | All 50, in 4 parts |
| A practice page with a long text under a bar that stays at the top | The first 400 characters of each paragraph: 4,000 in all | All 20,000 characters, in 4 parts |
| A practice page with a list that never ends, 70 presses | 27,000 characters | 142,000 characters: every press showed a new part |
| A very large page of a manual: 1,381 elements, 142,000 characters | 76 elements and 10,000 characters, and the screen stopped changing after 10 presses | All of it, in 46 parts |

**What it costs.** One reading of the article takes 41 ms where it took 33, and one of the very
large page 219 ms where it took 146: all the text is read now, and where each line and element
stands. One press of `page_down` takes 0.24 s on the article and 0.58 s on the very large page,
where it took 0.1 to 0.3 s: before a part is left, the rest of it is brought through the window.
A page that a screen shows whole costs what it cost.

**The real model.** GLM-5.3-Flash on nine tasks on long pages of the test desk: the link at the
foot of 500, item 317 of them, the total at the end of 300 orders, one order among them, a button on
the first part, a section of an article by its link, the last line of the article, a line far down
a record, a field far down a form.

| Run | Done right | Model calls | Tokens read |
| --- | --- | --- | --- |
| The code as it was, two of the tasks, with a low limit of calls | 0 of 2 | 14 | 49,548 |
| With this change, three runs of the nine | 27 of 27 | 26, 27 and 25 | 80,048, 83,896 and 77,949 |

With the code as it was, the model pressed `end` and `page_down` for the link at the foot, and every
reply said "The screen did not change". With this change it pressed `end`, clicked the link and
answered: three calls. For item 317 it pressed `page_down` once and clicked.

One order among three hundred took 6, 7 and 8 calls, and 22,000 to 29,000 tokens. Each time the
model first typed the number into a field of the page that is called "Find", which does nothing on
that page, and then went to the end and two parts back. A model looks for a way to search a page
before it turns it. Nothing here gives it one: see "What it does not do".

**The checks of the bar** in [15-finishing.md](15-finishing.md), on the code of this change joined
with the three commits that came into the branch while it was made.

| Check | Result |
| --- | --- |
| New tests | 100, in 85 test functions: 47 without a browser and 53 in a real one. Seven older tests of long pages and of frames were written anew with them, since the rule that each held is another one now. Each new test failed before its change, or fails when a rule of the next row is broken: 61 of the 85 were the first to notice such a rule, and the other 24 were run by themselves, against the driver as it was and against the rules |
| The package's tests, in a browser and without | 1,557 pass: 1,256 without a browser and 301 in one. There were 1,463. The first commit of this change, which is the core alone, passes by itself: 1,501 |
| Rules broken on purpose, one at a time | 164 rules, each broken by itself, and every one is noticed by a test. Not at first: of the 143 of the first round 23 were not noticed. Twenty of them got a test, and three decided nothing and were taken out. Three more were missed in the rounds after it, one in each, and got a test each |
| CUGA's unit job as its CI selects it | 5,632 pass. One fails, with these changes and without them: it needs a program for reading text from pictures that this machine does not have |
| The same tests in CUGA's container image, on another system | 301 pass in a browser and 1,253 without, and the three that need a real program are skipped there. What failed there on the way is in two tables of this page: "What the tests found" and "What else the last runs showed" |
| The seven acceptance tasks with the scripted model | 7 of 7, and 7 of 7 in the container image |
| The seven acceptance tasks with the real model | 7 of 7, 28 model calls and 49,494 tokens read. Before this change: 28 calls and 49,027 tokens. The description of the keys is a few words longer |
| Tokens for this change | 390,565 read, of 400,000 that were set aside |

**What else the last runs showed.** Four tests failed once each in the last runs, none of them
for a reason of this change. Each was looked into before it was set aside.

| What failed | Why | What was done |
| --- | --- | --- |
| The test of three conversations at once in the server, once in the container image, and once more in 300 repeats of it there. A conversation that asks about an order seemed to be shown the screen of the one that cancels | It was not: each had its own session. The stand-in model of the package's tests chose its plan by a word anywhere in the first message, and CUGA adds a summary of the earlier tool results to that message. The request id of the approval stands in it, 32 characters made by chance. It held the digits of the other conversation's order, and the stand-in followed that conversation's plan | The stand-in goes by what the user asked, with a test of its own. With such an id made on purpose, the test failed every time before, and passes now |
| A test of the terminal that measures time, once in CUGA's unit job: 1.71 s where 1.5 are allowed | When a tick of a clock and the answer to a key that changes no row are read from the program together, the answer is not counted, and the key waits for as long as an application is given to react: a quarter of a second, and one and a half in that test. Alone, the step took 0.22 s in 150 runs of 150. With a clock that ticks every 5 ms or faster it waited in 5 runs of 90. Nothing is read wrongly | Changed on the same day, after this page was written: the test, and not the rule. The rule about a row that a program writes anew by itself is of 2026-12-22 ([08-terminal-and-files.md](08-terminal-and-files.md)), and nothing tells a tick that comes with such an answer from a tick alone. The clock of the test rests around the answer now, so that the two are never read together. Beside sixteen busy processes the test failed 11 times in 100 as it was, and in none of 100 as it is |
| The two acceptance tasks through the chat page, once in the container image: the page could not be opened | The port of the server is chosen before the server starts, and the server takes it seven seconds later. Another listener of the same run had been given that port meanwhile, and its answer was taken for the server's | Changed on the same day, after this page was written. The other listener was the web desk of another task: the system had handed it the number that was found free for the server. A system hands out numbers from 32768 on, or from 49152, so the server gets a free one below those. Binding the port at once and handing it to the server was tried first and dropped: the server has to be started in another way for that, and the times of the tasks through the chat page moved with it |
| The acceptance task that cancels an order through the chat page, once on this machine while other tests ran beside it. The procedure stopped at a step: "the page is on its way to another one: wait for it" | A reading of the page did not answer within its quarter of a second, and code that runs a procedure does not wait and try again. The same stop came once in 30 rounds on the code before this change, with nothing running beside it, and in none of 30 with this change: it is not of this change. Twelve busy processes beside the tasks did not bring it about, in five rounds with each code | Changed on the same day, after this page was written: an action waits for a page that is slow to answer, for as long as an action is given ([07-web.md](07-web.md)). What held the reading up there is still not known. Beginning to watch the picture of the agent's screen, which only the chat page does, did not slow a reading down when it was tried by itself. Later that day every reading was found to take 21 ms in the middle where 4 do, for a walk of the call stack at every call to the browser, and that was changed ([10-speed-and-evaluation.md](10-speed-and-evaluation.md)). Whether it is what held that one reading up is not shown: none of 516 readings took a quarter of a second before that change |
