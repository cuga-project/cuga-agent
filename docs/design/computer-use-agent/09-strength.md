# Computer-use agent: strength (milestone M6)

Status: built and measured 2026-12-16 on CUGA v0.4.7 (`5c461f97`). The plan asked for one measured
experiment per item, and for an item to be kept only if it improves success, model calls or time
with no loss of safety. Four items are kept, one is built and left switched off, and three are not
built. The first item was not on the plan's list: it came from the first run on a real
application, which failed. The tests number 427 without a browser and 62 with one.

## Findings

1. On a real web application that the agent had never seen, the real model ran into its step
   limit. Two things were wrong. The reader did not see what a person sees on a real page, and a
   step's reply said "the screen changed" without saying what changed, so the model looked at the
   screen again after every click. With both put right it finished the task 4 times out of 4.
2. A procedure can be drafted from a run that the model took step by step. On the same real
   application the recorded run took 12 model calls and 27,000 input tokens. The procedure drafted
   from it, after a person added two lines, took 3 calls and 5,700 tokens, for other items and
   another customer.
3. Letting the model plan several actions in one call did not pay with this model. It saved three
   calls on one task, cost one to four more on others, and one run used 134,000 input tokens. It
   is built, tested, and off unless a deployment turns it on. A list that is held to the screen
   the model is shown did pay, on 2026-12-23: see "Several steps for the screen that is shown".
4. A check that looks at the screen can now be put into the gate. One is shipped: before a step
   that code takes under a standing approval changes something, the screen has to show the record
   the procedure was started for. It costs 39 microseconds.
5. Nothing is to be built for the prompt cache on our side. The model service keeps the start of a
   prompt by itself. About half of a prompt was such a start when this was measured, and it would
   be 87% with the screen placed after the history, which is the first proposal of issue #1286.
   Since 2026-12-21 this branch sends the screen after the history. The share was not measured
   again.

## What was done with each item

| Item | Built | Measured | Kept |
| --- | --- | --- | --- |
| Reading a real page as a person reads it | yes | A real application, a real model: from not finished to 4 of 4 | yes |
| A reply that says what changed | yes | The same task, in turn: 13 model calls and done, against 19 and not done | yes |
| Procedure drafts from recorded runs | yes | 12 calls to 3, 26 seconds to 11, 27,000 tokens to 5,700 | yes |
| A check in the gate that sees the screen | yes | 39 microseconds a decision. Its scenario, by tests | yes, as an option |
| Short plans from the model | yes | Mixed: see below | built, off by default |
| Several steps for the screen that is shown (2026-12-23) | yes | 150 model calls to 109 over seven tasks, every answer right both ways | built, off by default |
| The prompt cache | nothing to build | Half of a prompt was a kept start when this was measured, 87% possible | the screen is after the history since 2026-12-21, not measured again |
| Images | no | | |
| Provider-specific fast transports | no | | |

## Reading a real page

The reader of M4 was written against our own test application. Two public sites were read with it
before anything was changed, and this is what it showed.

| On the page | What the reader of M4 gave | What it gives now |
| --- | --- | --- |
| A form laid out as a table, labels in the cell before the field | Every row of the form as an entry of a list, and the fields called `customer.firstName`, `repeatedPassword` | Fields called First Name, Confirm. No rows |
| Text in plain containers: a price, a total, "Thank you for your order!" | Nothing. Only paragraphs, list items and small headings were read | The text, block by block, in the order of the page |
| A link that is a picture | `link ""` | The picture's own words, or else where the link leads |
| A menu that is closed | All its links | Nothing: what nobody can see is left out |
| Six buttons "Add to cart" | Six buttons with one name | `Add to cart (Backpack)`: each is told apart by the box or the row it stands in |
| A cart button that shows the number of its items | `button "2"` | `button "Cart, 2 items"`, the name its author gave it |
| A choice | Its current value | Its current value and what it offers |
| An error marked only by `class="error"` | Text among text | A message |
| A box of the browser's own that asks "are you sure?" | The driver could not read the page while it was open | It is answered no, and the next reading says what was asked. Since 2026-12-23 it is held open and shown as a screen with its answers |

The rules, each with a test on a page of the test application that is written the way such pages
are (`/classic`):

| Rule | How |
| --- | --- |
| A field is called what a person would call it | Its label; else the words beside it; else the cell before it in a table; else a short block of words above it. A colon and a star at the end are dropped. The name its author gave the field in the code comes last |
| A row that lays out a form is no entry of a list | A row is listed when it holds no field that takes words and is not made of headings. A row that holds a box to tick or a button is listed when it says two things or more beside them, a number and a name, say. With one it is a line of a form |
| Text is read wherever it stands | Block by block. What an element or a message already says is not said again. What a link says stays inside its sentence, and a line that holds only links is left out |
| What nobody can see is not read | A part that is hidden, switched off for use, or marked as hidden from assistive tools, with everything in it |
| Things that are called the same are told apart | By the first cell of their row, the heading of their box, or the shortest of what the links and pictures in a small box say. Each gets that name when the names tell at least two of them apart. Where all would get the same name, nothing is added |
| A page's question in a box of the browser's own is answered no | Saying yes would let a change through that nobody was shown. The question and the answer are a message of the next reading. A box that only says something is closed and told. That was the rule until 2026-12-23. Since then the box is held open and is a screen, and yes is an action that the gate decides on: [07-web.md](07-web.md) |

A reading takes 1.8 to 2.6 ms where it took 1.2 to 1.7 ms.

## A reply that says what changed

After an action the model gets one line, and the new screen with its next call. Where the state
stayed the same, that line said "The screen changed." On our order desk that was rare. On the shop
it follows every "Add to cart", and the model answered it by looking at the screen again, one model
call each time.

The line now names up to three elements that differ, each with the id it has now:

```text
Done: click on button "Add to cart (Backpack)". Changed: [e2] button "Cart, empty" is now
"Cart, 1 items"; [e6] button "Add to cart (Backpack)" is now "Remove". State: shop.
```

Since 2026-12-24 the line also says which part of a page is shown, where a page holds more than a
screen shows and a key brought another part of it: "The next part of the page is shown now." A key
that turns a page leaves everything else as it was, so nothing else in the line would say that the
key did anything ([17-long-pages.md](17-long-pages.md)).

Measured in turn on the shop, the same task, the same profile, the reader as it is now:

| Reply | Runs | Model calls | Result |
| --- | --- | --- | --- |
| "The screen changed." | 2 | 21 and 19, then the step limit | Not finished. A look after every click |
| What changed | 4 | 13, 13, 13, 12 | Finished, 25 to 33 seconds, 27,000 to 30,000 input tokens, one approval, the right total |

## The run on a real application

The application: a public practice shop that a vendor of testing tools keeps for trying
automation on. It is a static site, so its cart and its orders live in the browser and nothing is
stored on a server. The names of its items are shortened here. The agent was given
its address, how to sign in, six address patterns for its pages, and one rule: only the button that
places the order changes something. The task: "Buy one Backpack and one Bike
Light. Ship to Dana Levi, zip code 62701. Tell me the total that was charged and what the shop
said at the end."

The model added both items, opened the cart, filled in the form, and stopped before "Finish". After
the approval it answered with the total of $43.18, the item total and the tax, and the shop's
closing words. All of them stand in plain containers that the reader of M4 did not read.

## Procedure drafts from recorded runs

`use.draft(thread_id, name=..., parameters={...})` reads the journal of a conversation in which the
model took every step, and returns a procedure, signatures for states that nobody had described,
and notes for the person who reviews it. `parameters` names the values of that run which change
from run to run.

What the recorder does:

- Every action that reached the application is a step, with the state before it, the element by
  its role and its name, and the state after it. An action that failed or was refused is left out.
  So is a typing that the next typing into the same field replaced: the last text is the one that
  stayed.
- A value that was typed, or that is part of the name of an element, is put back as a reference to
  its parameter: `Add to cart (${first_item})`.
- Where the application said something after a change, that message becomes a check, with the
  parameters as references and every number left open.
- A state that the profile did not know gets a name and a signature from its address, with the
  numbers in the address left open. So a run with no profile at all gives a profile and a
  procedure, and a test takes that way on both test applications.
- The notes say what the recorder cannot know: steps that went round in a circle, a change with
  nothing to check it by, and that nothing is read from the last screen.

Measured on the shop, with the real model:

| Run | Model calls | Seconds | Input tokens |
| --- | --- | --- | --- |
| The model takes every step. This run was recorded | 12 | 26 | 26,900 |
| The drafted procedure, for two other items and another customer, twice | 3, 3 | 12, 10 | 5,700 |

The draft had the nine steps of the run and five parameters. The review added two things that
only a person can know: which line holds the total, and which words close the order. Nothing else
was changed. Code then read the total, $62.62, and the model reported it.

Two small additions came with it. A procedure can keep a value from a line of the screen's text,
not only from a message or an element. And the person who is asked to approve is told what the
procedure has read so far: "Read so far: total=62.62."

## A check in the gate that sees the screen

The gate has taken further checks since M1, and a check can only make a verdict stricter. Until
now a check saw the action and not the screen, so it had nothing to judge by. It now gets the
screen and the values the procedure was started with.

One check is shipped, `shows_what_it_was_started_for`. An approval names a procedure and its
parameters, not a screen. Before a step that code takes under such an approval changes something,
the check looks for the parameters on the screen. When one is missing, the step asks, and the
person is told why and sees the screen. Two tests show it under a deployment that vouches for its
procedures: without the check an order that the procedure was not started for is cancelled, and
with it the run stops and asks.

- An approval of this very action on this very screen stands against every check, so a person is
  not asked twice for the same thing.
- One decision of the gate takes 0.6 microseconds by the rules alone, and 39 with the check on a
  screen of 60 rows and 3,000 characters.
- A small decision model in that place, which the plan names, was not tried: none was at hand.

## Short plans from the model

`ComputerUse(plans=True)` gives the model one more tool, `<prefix>_steps`, which takes up to ten
actions in one call. Code takes them in order. Each step is held against the screen as it is at
its turn: its element has to be there, once, by its role and its name; what the step before said
to expect has to show; and an action that changes something asks as it does on its own. With a
scripted model the cancellation takes 4 model calls in place of 12 on the text screens, and 4 in
place of 10 on the web.

With the real model, the tool offered in two wordings, runs taken in turn with runs without it:

| Task | Without plans | With plans |
| --- | --- | --- |
| Cancel an order, web | 10, 10 | 13, 14, then 11, 10. The tool was used in one run of four |
| Cancel an order, text screens | 12 | 13, 17, then 12. Used once |
| Enter a new order, web | 8 | 5, 5. Used both times: a form is filled in and sent |
| Totals of two orders, web | 13 | 10. Not used |
| Buy two items at the shop | 13 | 32 calls and 134,000 input tokens |

This model seldom uses the tool, looks at the screen more often when it is there, and went far
astray once. So plans are off by default. They stay in the code behind the setting, with their
tests, for a model that plans better. Only one model could be tried.

## Several steps for the screen that is shown

Tried on 2026-12-23 and brought into the code the day after. The owner asked for three things
before one tool call per step is reopened: runs taken in turn with and without, the words of the
instructions tried as well, and a rule for when several steps are taken at once.

**The rule.** `ComputerUse(plans="screen")`, or `plans: screen` in a site file, gives the model
the tool `<prefix>_steps` in a narrower form. Code keeps the rule, whatever the model sends:

1. A list is for the screen that the model is shown. A step names its element by the id of that
   screen. A step cannot name an element by role and name, and cannot say what to expect.
2. Before each step, code holds the screen as it is now against the one that was shown: the same
   title, the same place, the same state of the profile, and under the id the same element.
   Where that fails, the step and the ones after it are not taken, and the model is told why.
3. Each step passes the gate as a single action does. A step that needs approval stops the list,
   and the person is asked about that one action.
4. So the step that leads to another screen is the last one taken. Ten steps at most.

CUGA's rule of one tool call per step is not reopened by this: the list is one tool call.

**Why a tool and not several tool calls in one reply.** Eight requests of real runs were kept
and sent again in six forms, three times each, 144 requests. Where the instructions allowed
several tool calls in one reply, the model wrote in its thinking that it would type the number
and click "Find", and sent one call: 0 of 9. With the list tool it sent both, 3 of 3. On three
screens with one thing to do it sent one call in every form, 54 of 54.

**Runs in turn, the web order desk, GLM-5.3-Flash.** 18 runs each way over seven tasks. Every
answer was right both ways, and nothing was changed that should not have been.

| Task | One action per call | With the list |
| --- | --- | --- |
| Enter a new order | 7 calls | 4 |
| Cancel an order by steps | 9 | 6 |
| The sum of two orders | 8 | 6 |
| Cancel an order, and the user refuses | 8 | 5 |
| Cancel two orders | 18 | 12 |
| The cancelled orders in a list of three pages | 4 | 5 |
| The customers of the first page | 6 | 6 |
| All 18 runs | 150 calls, 307 seconds | 109 calls, 248 seconds |

A new order without the list: open the form, type, type, type, click "Create order", the
approval, the answer. With it: open the form, one list of four steps that stops at the click for
the approval, the approval, the answer.

**The words.** Two wordings of the one line that tells the model when to use the list ran end
to end, 12 runs each. "When the screen shown has several things to fill in, take them in one
call" took 63 calls. "Whenever you already know two or more actions for the screen shown now"
took 61, and once the model planned across screens from memory: code took the first step and
refused the second. Both were right every time. The narrower one is in the code.

**A real site.** In a practice shop the purchase up to the approved last click took 6 tool calls
with the list against 10 without, in every run: the two things in one call, and the three fields
and their button in one call. One approval in every run.

**The code as it was brought in, 2026-12-24.** It has one rule more than the trial had: a screen
that the profile knows as another state is another screen, also at the same place. Three tasks
of the desk were run twice each way again: 12 of 12 right, 48 model calls without the list and
30 with it. The purchase in the shop with the list, twice: right both times, in 7 model calls,
and the total was read from the record of earlier screens
([10-speed-and-evaluation.md](10-speed-and-evaluation.md)). The day before, with the list and
without that record, no answer of five had named the total.

**Not tried.** Text screens and the terminal with a real model, the server and its chat page,
rules under which nothing asks, and any second model. Two or three runs for each task and way.
So the setting is off unless a deployment turns it on.

## The prompt cache

Measured with a scripted model on the cancellation in twelve calls: 31% to 63% of each prompt is
the same as the start of the prompt before it, 53% at the median. The rest is read anew on every
call, because the screen stood at the end of the system message, before the history, and changes
with every step. With the screen after the history it would be 72% to 90%, and 87% at the median.

The model service keeps such a start by itself: of 2,943 prompt tokens it reported 2,880 as read
from its cache on the third call that began the same way. So the saving was there to be had, and
what held it back was where CUGA let a hook put its text. That is the first proposal of issue
#1286. Since 2026-12-21 this branch has it, and the screen is sent after the history. The shares
above were not measured again.

## Not built

- **Images.** A tool's reply is text in CUGA's loop, so a picture cannot reach the model without a
  change there. On the real pages that were tried, the stronger reader gave the model what it
  needed.
- **Provider-specific fast transports.** They need a provider that offers one, and one model
  service was allowed.

## Breaking the rules on purpose

75 lines that carry a rule of this milestone were broken, one at a time, in a copy of the code.

| What | Lines | Caught | |
| --- | --- | --- | --- |
| The reader, the browser's boxes, the reply that says what changed | 33 | 33 | 2 were missed at first |
| Plans, drafts, things called the same, a value from a line of text, what was read so far | 34 | 34 | 1 was missed at first |
| The check in the gate and what the person is told | 8 | 7 | The eighth was a clause that changed nothing. It was taken out |

The three that were missed at first: the label from the cell before a field, which another rule
covered on the test page; a line break between two words; and two boxes with the same heading,
which must not both get that heading as a name. Each has a test now.

## Limits

- One real application was tried, and it is a practice site. Its pages are well made: fields have
  names, buttons are buttons.
- A page's question in a box of the browser's own was always answered no, so an application that
  asks "are you sure?" that way could not be told yes. Since 2026-12-23 it can:
  [15-finishing.md](15-finishing.md).
- Not handled then: a frame inside a page, uploads and downloads, dragging, menus that open
  on hover. All but dragging are handled since 2026-12-23: [07-web.md](07-web.md). A second tab
  or window is opened in the session's tab since 2026-12-20
  ([07-web.md](07-web.md#limits)).
- A draft is as good as the run it was taken from. Its detours are pointed out, not removed.
- A drafted signature is an address pattern. Two pages at one address are one state to it.
- Two rules of the driver have no test of their own, because what they guard against is this
  process being late, which a test cannot make happen: a late answer is waited for one more turn,
  and the wait for two frames takes half of a wait at most.
- The check in the gate looks for the parameters as text. A screen that shows a record under
  another form of its number does not satisfy it, and the step asks.

## Spent on the real model

About 677,000 input tokens for this milestone: 243,000 on the shop, of which 102,000 in the two
runs that did not finish; 425,000 on plans, of which 134,000 in one run; 9,000 on the cache. The
runs on the shop had a step limit, and an approval gives a run a new one, which is one of the
defects of [03-baseline.md](03-baseline.md). The scratch harness has a limit of its own on model
calls since then.

## How to run

```bash
uv run pytest tests/unit/computer_use tests/browser
```
