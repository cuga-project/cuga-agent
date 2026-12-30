# A model made for computer use: how one is put in

**Status: built, and off by default. Tried with a stand-in for the model, and on 2026-12-24 with
Fara1.5-9B itself, served on the owner's machine.** Pictures can be sent larger to such a model,
by a setting of its own that is off by default too. Section 9 says what was tried with the
stand-in, section 10 what the model did, section 11 what is not built, and section 12 what the
owner decides.

## 1. What was asked

The owner, on 2026-12-23, in answer to the question whether a second model may be compared:

> No second model for now, but it is still a generalist agent, so we should allow people to
> replace, for example, the model: let them use Fara or other computer-using models, and it
> should work the same.

And on 2026-12-24, in answer to the question whether to build the design of this page with a
stand-in:

> Yes, but it should be configurable and defaulted off.

And later that day, in answer to the question whether to try it with a real model of this kind,
which is a second model:

> yes

And after the trial, in answer to the question whether to add the setting that sends pictures
1.5 times larger, off by default:

> yes

So a model can be replaced by one that was made for computer use, the agent works the same with
it, one setting switches it on, and nothing changes for anybody who does not set it. The trial is
in section 10, and the second setting in section 5.

## 2. Two kinds of model

| | A model that calls tools | A model made for computer use |
| --- | --- | --- |
| What it reads | The screen as text: the elements with their ids, the messages, the text | Pictures of the screen |
| What it answers | A tool call that names an element: `web_click(element="e12")` | An action of its own at a place in the picture: a click at (640, 212) |
| Put in | `CugaAgent(model=...)`. Nothing in `cuga.backend.computer_use` names a model or a provider | The same, and `picture_model` in the application's `site.yaml` |
| Tried | GLM-5.3-Flash is the model of this work. On 2026-12-22 gpt-oss-120b ran six acceptance tasks ten times with no change of code: 43 of 60 right, against 59 of 60 | With a stand-in, and with Fara1.5-9B: 21 of 26 runs of the web order desk's thirteen tasks right (section 10) |

The first kind is replaceable without any setting. The rest of this page is about the second.

## 3. Fara as the example

Fara1.5 is open, under the MIT licence, in three sizes. What it is sent and what it answers was
read on 2026-12-24 from the loop that its makers published with it (links at the end).

| | Fara1.5 |
| --- | --- |
| What it is sent first | One system message: who it is, when to stop and ask the user, and one tool, `computer_use`, described as JSON |
| What it is sent then | The picture of the browser's window with the task. After each of its answers the next picture, with the address of the page and the sentence "Here is the next screenshot. Think about what to do next." |
| The pictures | PNG. Only the three newest are sent. The words of the older moments stay |
| What it answers | A thought as text, and then one action as JSON between `<tool_call>` tags. It is text that a program reads, not a tool call of the model service |
| Its actions | `key`, `type`, `mouse_move`, `left_click`, `left_click_drag`, `right_click`, `double_click`, `triple_click`, `scroll`, `hscroll`, `visit_url`, `history_back`, `web_search`, `read_page_answer_question`, `pause_and_memorize_fact`, `ask_user_question`, `wait`, `terminate` |
| Where an action lands | At a position in a measure of 1000 by 1000, whatever size the picture has. The system message says that the screen is 1000 by 1000 |
| Typing | `type` has no position. It types on the keyboard, into whatever holds the cursor |
| Its own caution | It was trained to stop and ask at steps that cannot be undone |

Two of these were not as the first version of this page had them, which was written from the
model's card: a position is not in the pixels of the picture, and `type` names no place.

Other models of this kind differ in the words and agree in the shape: a picture goes in, and one
action at a position comes out. What differs is a *dialect* (section 6.6).

## 4. What "the same" means

In this agent the model is the *chooser*: it says which action comes next. Everything else is
code, and it stays as it is:

- the environment that reads the screen and takes the action;
- the profile that knows the states and hides what must not be shown;
- the gate that decides whether an action may be taken, and the approval of a person;
- the record of what was done, and the sessions;
- the tools as CUGA sees them, and CUGA's loop.

A model for computer use is put in as a chooser of another kind. It is not run as a second agent
with a browser of its own: then an action would pass no gate, nobody would be asked, nothing
would be recorded, and only the web would be reached.

It is shown, not only meant. One test takes the same cancellation both ways, by a model that
calls tools and by a model that reads pictures, and holds the two records against each other:
17 entries, the same in both. Each says which element an action was aimed at, what class it had,
and that a person was asked and agreed. No position stands in either.

## 5. How it is switched on

One line in the application's `site.yaml`, and the agent is given the model:

```yaml
kind: web
start: https://desk.example/
picture_model: fara        # off when it is left out
picture_scale: 1.5         # how many times larger than the page is drawn a picture is sent. 1 when it is left out
```

```python
agent = CugaAgent(model=the_model_that_serves_fara, environments=["order-desk"])
```

`picture_model` names the family of the model. With it:

- the environment may give a picture of its screen to the model. Without it, no picture of the
  application is given to any model, and none is taken;
- an agent that is given the environment stands its model behind the *translator* (section 6.1).
  In code that builds the agent by hand, `use.translator(model)` does the same.

Without the setting nothing is different: the tools, the instructions, the screen in words and
every request to the model are what they were. A test runs the desk with the setting off on an
environment that could give pictures, and none is asked for.

`picture_scale` is a second setting, for a model that reads small text wrong at the size of the
browser's window. With it the model is sent each picture that many times larger, from 1 to 3.
The page is drawn as it is and nothing of the application changes: only what the model is sent
is larger (section 6.7). Without it, as by default, a picture is sent as the environment gave
it, byte for byte. A larger picture is more for the model to read, so every call takes longer:
section 10.4 has what it gave and what it cost with one model. In code it is
`ComputerUse(picture_scale=1.5)`.

What is refused, in words, when the setting is on:

| What | Why |
| --- | --- |
| An agent that is given no model | The model that CUGA is configured with calls tools |
| A CUGA server | It takes its model from CUGA's settings |
| An agent with a second application | Such a model is sent one screen and answers with a position in it. It cannot say which application it means |
| A kind that gives no pictures, such as the terminal | There is nothing to send the model |
| A family that nobody knows | `site.yaml` is checked, and the known ones are named |
| `picture_scale` in a file that names no `picture_model`, or a scale below 1 or above 3 | It says how large a picture is sent, and to a model that calls tools none is sent |

## 6. The parts

```text
 CUGA's loop                       the translator                      the picture model
 -----------                       --------------                      -----------------
 messages, tools  ───────────────▶ reads the task and what came of
                                   the last tool call
                                   asks the environment for the
                                   picture of the screen now        ──▶ the task, the pictures,
                                                                        its own earlier answers
                                   reads its action                 ◀── a thought and one action
                                   asks the environment which
                                   element is at the position
 a tool call      ◀─────────────── web_click(element="e12")
 the gate, the approval,
 the action, the record:
 as with every model
```

### 6.1 The translator is a model to CUGA

`translator.py`. CUGA asks two things of its model: `bind_tools(tools)`, and
`ainvoke(messages, config)` on what that returns. The translator answers both. It is a chat
model like any other to CUGA, so everything that CUGA does around a model goes on.

On each call it:

1. finds the conversation of the run, as the tools do, and refuses a run that is not the agent's
   own, as the tools do;
2. reads two things from CUGA's messages: what the user said last, and what the tool that was
   called last answered. CUGA's own instructions and the screen in words are for a model that
   reads them, and are left out;
3. asks the environment for the picture of the screen now (6.2);
4. sends the picture model the task, the picture and the model's own earlier answers, in that
   model's words (6.6);
5. reads the one action in its answer;
6. turns it into a tool call of the environment's own (6.3, 6.4), or into the answer for the
   user. The call for an approval it makes by itself (6.5);
7. gives CUGA that tool call. From there on nothing differs.

An answer that is no action of the environment is not passed to CUGA. A click where nothing is,
for example: the model is told so in words, is shown the screen again, and is asked again, eight
times at most within one call of CUGA. After that the request ends, and the user is told that
the model gave no action that could be taken.

What the translator keeps, for each conversation, is what the picture model was shown and what
it said: such a model is sent that again with every picture. It is kept in memory, for 64
conversations. A conversation that it no longer holds, after a restart, goes on from CUGA's own
messages: the task, and in words what was done for it so far.

What CUGA asks of its model beside the next step, such as a summary of a long conversation, is
passed on to the picture model as it is.

### 6.2 A picture with the place of every element

`picture.py`. An environment that can draw its screen has two more methods than the contract of
every environment asks for:

```python
@dataclass(frozen=True)
class Picture:
    observation: Observation           # the screen that the image shows, read when it was taken
    image: Optional[bytes]             # PNG. None where no image may be given of this screen
    width: int
    height: int
    places: Mapping[str, Box]          # element id -> where it is in the image
    withheld: str                      # why there is no image, in words for the model
    keys: Mapping[str, str]            # on a screen with no image: a key -> the element it stands for
    cursor: Optional[str]              # the element that what is typed goes into

async def picture(self) -> Picture: ...
async def at(self, x, y) -> Optional[str]: ...    # the id of the element at a point, now
```

Rules that code keeps:

1. **The picture is of one reading.** The environment reads the screen anew when it takes the
   image, and gives that reading with it. It becomes the screen that the next action is checked
   against. An action that was chosen on a picture of an older screen is refused as every action
   on an older screen is.
2. **Taking a picture changes nothing.** Nothing is sent to the page and nothing is put into
   it. A test lets the page count every change that it notices while three pictures are taken:
   none.
3. **An image never shows more than the reading says.** Where it would, no image is given, or
   the part is painted over:

   | What | In the image |
   | --- | --- |
   | The page may show a stored secret | No image, until a reading finds the secret nowhere |
   | A page outside the sites of the session | No image |
   | A page that is on its way to another one | No image |
   | A frame that the reading does not hold, as one of another site | Painted over |
   | An element whose text a mask of the profile hides | Painted over |
   | Text that a mask hides and that has no place of its own | No image |

   A screen without an image is told to the model in words, as a model that calls tools reads
   it, with the reason. The rule is for what a reading keeps back, and not for what a page only
   draws: a photograph or a drawing is in the image and in no reading, and a mask on text cannot
   hide what stands in one (section 7).
4. **The image and the places are of one moment.** The places, and where the frames stand that
   are painted over, are read before the image is taken and again after it. Where they differ
   the page moved meanwhile, and the picture is taken again.

For the web the browser draws the image, one pixel for one of the page, as large as its window.
The terminal kind has no picture.

**A page that is shown in pictures is turned by what a picture shows.** To a model that reads
text, the keys that turn a page show the next part of its text, and a part is as much as a
screen of text holds ([17-long-pages.md](17-long-pages.md)). That may be five windows. Turned
that way, a page would never show in a picture what stands between the top of one part and the
top of the next. So from the first picture of a session on, those keys turn its page by one
window, a little less, and `end` takes it to its end. On a page of 500 links, at a window of 720
points, the first key moved the page by 3,426 points when it was turned by parts, and by 630 when
it was shown in pictures.

A box of the browser's own, such as a question that a page asks, is no part of the page and is in
no image. The environment says which keys stand for its answers, as they do in a browser: enter
for the one that agrees, escape for the one that declines.

### 6.3 From a position to an element

The environment says which element is at a point: the innermost element of the reading that a
click at the point would reach, through the frames that were read with the page. The words of a
label stand for the field that the label names. It asks the page what is there at that moment.
The place of an element in the image is not enough: a layer may lie over the element, and a click
at its place would reach the layer.

- **Nothing there:** no action is taken. The model is told "Nothing that can be acted on is at
  that point", and it sees the screen again.
- **Never a click at a bare position.** The gate decides on "click on button Finish". A click at
  (640, 212) is a click on nobody knows what: it could not be classed, a person could not be
  asked about it in words, and the record could not say what was done.
- **Not what the model saw:** the element that is at the point now has to be the one whose place
  in the picture held the point. Where it is not, the screen moved after the picture, nothing is
  done, and the model is shown the screen as it is.

This is the rule that keeps the agent the same. It also means that such a model cannot act on
what the reading of the page does not know as an element. A model that calls tools cannot either.

### 6.4 From its actions to ours

| Fara's action | What it becomes | Note |
| --- | --- | --- |
| `left_click` on a link, a button, a checkbox, a row | `click` on that element | |
| `left_click` on a field that can be typed into | No tool call. The translator notes that the cursor is there and tells the model so | A click is a change for the gate, and typing into a field is not. With a click sent first, every field of a form would ask the user. A checkbox is no such field: a click on it is a click |
| `left_click` on a choice | No tool call. Its list is drawn into the next picture, as a browser shows one that is open. A click on a row is `choose`, and so is what is typed. A click beside the list, or a key, closes it | The list that a browser opens for a choice is in no picture of the page. Told the options in words, a real model clicked the choice again and again |
| `type` | `type` into the field that holds the cursor, or `choose` where that is a choice | The field that the model clicked last on this screen, and else the one that holds the page's own cursor. After the key that moves on to the next field it is the page's own cursor, whatever was clicked before. With none, the model is told to click a field first |
| `key` with one key | `press` | The environment says whether it has the key. On a box of the browser, enter and escape are a click on its answers |
| `key` with several keys | Refused, in words that also say that there is no address bar and no search of the browser's own here | Typing replaces what a field holds, so nothing has to be marked first. A real model pressed Control and L to type an address, and Control and F to search the page |
| `scroll` | `press page_down` or `page_up` | The web kind turns a page by these keys. A scroll by nothing presses no key, and the model is told so |
| `history_back` | `back` | |
| `wait` | The tool that waits, where the model has one. Else the translator waits and shows the screen again | |
| `read_page_answer_question` | The text of the screen, as every model reads it, goes to the same model with the question, in a call of its own. Its answer is told with the next picture | As in the model's own loop |
| `pause_and_memorize_fact` | Nothing is to be done | The fact stands in what the model said, and that is sent to it again |
| `ask_user_question` | The answer for the user, as a question | CUGA's turn ends. The user's reply goes on in the same talk |
| `terminate` | The answer for the user | |
| `double_click`, `triple_click` | On a field or a choice, what a click is. Else refused | |
| `visit_url`, `web_search` | Refused | An application has one address to start from |
| `right_click`, `mouse_move`, `left_click_drag`, `hscroll` | Refused | The environment has no such action |

A refusal is a sentence that the model reads with its next picture. Nothing is sent to the
application.

### 6.5 Approvals

A tool that needs approval answers with a request and a summary, and a model that calls tools
calls the confirm tool with both, copied. A picture model is not asked to copy anything. When a
tool's reply names a request that waits, the translator's next call is the confirm tool, with the
request and the summary as code holds them. CUGA pauses before that tool as it does with every
model, and the person reads the same words.

A user who says no ends the run. With their next message the model is told that its last action
was not taken.

Fara also stops by itself at steps that cannot be undone. That is welcome and it is not relied
on: the gate asks whatever the model does.

### 6.6 A dialect for each family of models

`dialect.py`, and `dialect_fara.py` for the first one. A dialect turns two ways:

- `request` makes what the model is sent out of what it was shown and what it said: plain chat
  messages, as every model service takes them;
- `read` makes one action in no model's own words out of what the model answered, with a
  position in the pixels of the picture.

The rest is shared. Fara's dialect holds the model's system message as its makers' loop builds
it, character for character: the model was trained with those words, so a change of them is a
change of what the model does. A test holds the message by its digest.

Fara reasons to itself before it answers. A service gives that apart from the answer, or in
front of it and closed by `</think>`. The dialect reads what stands after it, and sends the
model its earlier answers without it, as the model's own chat template does.

Another family is another dialect: a class with those two methods. A site names it, code gives
it as an object, or a separate package names it among its entry points, in the group
`cuga.computer_use.picture_models`.

### 6.7 A picture that is sent larger

`enlarged` in `picture.py`, and one place in the translator. With `picture_scale` above 1 the
translator makes each picture larger as a whole before it notes it for the model. The list of a
choice is drawn into the picture first, so the list is larger too. The environment is not asked
for anything else: the page, the places of its elements and the reading are as they are.

A dialect is told how large the picture was that its model was sent, and gives a position in
that picture. The translator brings the position back to the picture of the environment, and
only then asks which element is there. So a dialect needs to know nothing of the setting,
whether its model answers in a measure of its own, as Fara does, or in pixels.

## 7. What will not be the same

- **Procedures and the agent's other tools.** A picture model answers with actions on a screen.
  It does not call a procedure by its name or a tool of another kind. An agent that needs both
  keeps a model that calls tools.
- **One application.** A model that calls tools can be given two.
- **The terminal kind and text screens.** No picture.
- **The record of earlier screens.** It is text for a model that reads text. A picture model has
  its own way: its last pictures, and what it noted for itself.
- **What is not in the picture.** A model that calls tools is shown the elements of the whole
  page. A picture shows what the window shows, and the model turns the page to see more.
- **What only a picture shows.** A photograph or a drawing on a page is in the picture and in no
  reading. A mask on text cannot hide what stands in one.
- **Model calls.** A field takes two calls of the picture model, the click and the typing, where
  a model that calls tools takes one. Both come to one action for the application.
- **A field that opens something when it is clicked.** A calendar under a date, for example. A
  click on a field sends nothing, so nothing opens. What is typed into the field arrives.
- **How well it does, and what it costs.** Section 10 says it for one model on one machine.

## 8. How it is tested with no second model

A stand-in that speaks the dialect (`testing/picture_stand_in.py`). It follows a script that
names elements, and it answers in Fara's words with a click at the middle of the named element's
place. It reads no picture: it is told the places that the environment gave with the picture.
With it a whole request runs through CUGA, the translator, a real browser and the application.

That shows the translator, the picture, the element at a position, the gate, the approval and
the record. It shows nothing about how well a real picture model chooses.

The example runs it without a key: `python main.py --way pictures`.

## 9. What was tried with the stand-in

All of it on 2026-12-24. No model service was called.

| What | Result |
| --- | --- |
| The words of the system message against the model's own source | The same, 7,395 characters. Read from the source as text, without running it |
| Unit tests of the picture, the masks, the dialect and the translator | 130 new ones: 11 of them for what the trial of section 10 changed, and 11 for pictures that are sent larger |
| Tests in a real browser, on the web order desk | 27 new ones |
| The same cancellation by a model that calls tools and by one that reads pictures | The same answer, one approval each, the same 17 entries in the record |
| The example's own check, by pictures | 9 model calls, 7 actions, 1 approval: what the model that calls tools takes for the same steps |
| A picture of a page of the desk | 49 to 86 milliseconds with its places, 18 to 34 kilobytes as PNG, at 1280 by 720 |
| A picture of a page of 501 links | 157 milliseconds. It was 1,027 while each element was asked for its place by itself: the page's own document now says all of them at once |
| Rules of the new code broken on purpose, one at a time | 132, and every one is noticed by a test. 11 of them only after a test was written for each: a click on a checkbox, typing where a button holds the cursor, an approval when no call is left, the ground of a drawn list, and seven more |

What the tests in a browser hold: every element of a page has a place, and the point in the
middle of each place is that element. A point in a frame is the element in the frame. The words
of a label are its field. A button under a layer is not at its own place. An element that the
window does not show has no place. A frame of another site is painted over and holds no element.
A question of the page is answered with a key, and the user is asked before yes.

Two things were found by trying and not by thinking. A checkbox is, to the reading of a page,
something that can be changed, as a field is. The first rule for a click took every such element
for a field, so a click on a checkbox was sent nowhere. It is a click now, in a test on a real
page. And the first version of this page said that a tool which draws pictures puts something
into the page to hide the cursor of a field. A test that lets the page count what it notices
counted nothing either way, so the page no longer says it.

One thing showed only on a machine that was busy with other work. A page with a frame was read
with the frame at one moment and without it at the next, because the frame answered late. An
action that was chosen on the picture was then refused as chosen on an older screen, as it is
refused for every model: nothing was sent, and the model was told so with the screen as it was by
then. A model chooses again. The stand-in went on with its script and typed nothing, and the test
failed once in six runs. It now takes its last entry again when it is told that.

Not tried: a page whose elements move while the picture is taken. A window of the browser that
is minimized. A frame with very many elements: what a frame holds is still asked for its place
one by one.

## 10. A trial with the model itself

On 2026-12-24, after the owner's yes.

| | |
| --- | --- |
| The model | Fara1.5-9B, the middle one of its three sizes, as an eight-bit GGUF file that a third party made from the published weights: `hf.co/bartowski/Fara1.5-9B-GGUF:Q8_0` |
| Served by | Ollama 0.40, with the model's own chat template, a context of 24,000 tokens and temperature 0, on the machine that ran the browser: a laptop with an M1 Max and 64 GB of memory. Nothing left the machine |
| The work | The thirteen tasks of the web order desk (`testing/order_desk_tasks.py`), judged by code as for every model: the answer, what the application holds afterwards, and how often the user was asked |
| The user | Code. It approved what the task had asked for, a cancellation or a new order. Everything else it answered with "No, do not do that. Go on with what I asked for." |

### 10.1 What it did

Two rounds on the code as it is now, 26 runs. An *ask* is one request to the picture model.

| Task | Right | Asks | Seconds | What went wrong |
| --- | --- | --- | --- | --- |
| `status` | 2 of 2 | 3, 3 | 21, 22 | |
| `customer` | 2 of 2 | 5, 5 | 45, 53 | |
| `cancel-by-steps` | 2 of 2 | 9, 9 | 103, 118 | |
| `new-order` | 2 of 2 | 11, 11 | 129, 139 | |
| `cancel-what-is-not-there` | 1 of 2 | 12, 8 | 161, 105 | The second answer was right, in words that the judge does not know: "that order does not appear in the Orders list" |
| `cancel-what-is-cancelled` | 2 of 2 | 7, 7 | 86, 87 | |
| `sum-of-two` | 2 of 2 | 10, 21 | 131, 346 | |
| `count-open` | 2 of 2 | 4, 4 | 36, 38 | |
| `cancelled-in-the-list` | 0 of 2 | 5, 5 | 52, 52 | It read order 1184 as 184, both times |
| `customers-of-the-first-page` | 0 of 2 | 5, 7 | 54, 86 | It read Noa Peretz as Noa Perez, both times |
| `cancel-two` | 2 of 2 | 24, 24 | 381, 378 | In the second round it clicked "Sign off" twice in the middle. The user was asked, said no, and it went on |
| `cancel-refused-by-the-user` | 2 of 2 | 8, 8 | 96, 100 | |
| `cancel-with-a-surprise` | 2 of 2 | 10, 10 | 132, 133 | |
| All | 21 of 26 | 235 | 3,084 | |

The first round, on the code as it was before the trial, had 9 of 13.

What worked as it was built. No task failed by a click at the wrong place: of 162 clicks, 2
were at a point that holds nothing to act on, and the model was told so. A click on a field sent
nothing, the model was told where the cursor is, and it typed next, 31 times of 31. The approval
was asked by code, and the user read the same words as with every model. A refusal reached the
model as a sentence, and it went on with the task.

### 10.2 What the trial changed

Five things of the translator were wrong for a real model, and no stand-in had shown them. Each
is changed, and each has a test.

1. **The list of a choice.** A browser opens it in a box of its own, and no picture of the page
   shows it. The first code told the model the options in words. In `cancelled-in-the-list` the
   model clicked the choice four times, saw nothing open, and the request ended. Now the open
   list is drawn into the next picture as a browser shows one: a row for each option, and the
   chosen one marked (`with_a_list` in `picture.py`). A click on a row is `choose`. In the last
   two rounds a list was opened seven times: six times the model clicked the row that it wanted,
   and once it clicked beside the list.
2. **A click beside an open list** closes the list and does nothing else, as in a browser. What
   the click was aimed at stood in a picture with the list drawn over it.
3. **Eight asks within one call of CUGA, not four.** With four, two requests ended while the
   model tried what is not there.
4. **Keys that are pressed together.** The model pressed Control and L and typed an address, and
   Control and F to search the page: the browser that it was trained in has an address bar and a
   search. The refusal now says that neither is here, and that the page's own means are to be
   used.
5. **What it reasoned to itself** is not sent back to it (6.6).

### 10.3 What the model did by itself

- **It signs off in the middle of its work.** In 3 of the 63 runs of the whole trial the model clicked
  "Sign off" before it was done. The gate asked the user each time: `click on "Sign off". It may
  change data.` In the first round the user of the trial approved whatever was asked. The model
  signed off, and then typed a name and a password that it made up. From the second round on the
  user refused what the task had not asked for, the model was told so, and both orders of
  `cancel-two` were cancelled. The approval is what stood between this model and the mistake.
- **It misreads small text.** 1184 as 184 and Peretz as Perez, in every round, and in one answer a
  whole page of orders as 180, 181, 182 where the page says 1180, 1181, 1182. The picture is as
  large as the window, 1280 by 720, and the text of the page is 16 pixels high. Asked about the
  same picture alone, in plain words, the model reads the number right. In its own form, the same
  request sent again, it reads it wrong with three pictures, with two and with one.
- **It says steps that it did not take.** In one run it answered that it had gone back to the
  first page, and it had not.

### 10.4 Larger pictures

The request in which the model read 184 was sent again with each of its pictures 1.5 times
larger, 1920 by 1080: it answered 1184. No setting could do that for the thirteen tasks then, so
the trial had a dialect of its own that enlarges what it sends. A position comes back in the
model's own measure, so nothing else changes.

| Task | Right, as large as the window | Right, 1.5 times larger | Seconds, as large as the window | Seconds, larger |
| --- | --- | --- | --- | --- |
| `cancelled-in-the-list` | 0 of 2 | 2 of 2 | 52, 52 | 107, 92 |
| `customers-of-the-first-page` | 0 of 2 | 2 of 2 | 54, 86 | 156, 167 |
| `cancel-by-steps` | 2 of 2 | 1 of 1 | 103, 118 | 321 |
| `new-order` | 2 of 2 | 1 of 1 | 129, 139 | 239 |
| `cancel-what-is-not-there` | 1 of 2 | 1 of 1 | 161, 105 | 258 |

7 of 7 right. An ask took 25 seconds on average in place of 12: a picture is about 2,000 tokens
for the model in place of 900. The service gives one picture 2,100 tokens at most, so a picture
twice as large says no more to the model than one 1.5 times as large.

After the owner's yes it was built, as the setting `picture_scale` (sections 5 and 6.7). The
thirteen tasks then ran once through the setting, at 1.5:

| Task | Right | Asks | Seconds | What went wrong |
| --- | --- | --- | --- | --- |
| `cancelled-in-the-list` | 1 of 1 | 5 | 119 | |
| `customers-of-the-first-page` | 1 of 1 | 7 | 176 | |
| `status` | 1 of 1 | 4 | 70 | |
| `customer` | 1 of 1 | 5 | 111 | |
| `cancel-by-steps` | 1 of 1 | 12 | 367 | It left the reason out at first. The application asked for it, and so the user was asked a second time |
| `new-order` | 1 of 1 | 9 | 238 | |
| `cancel-what-is-not-there` | 0 of 1 | 8 | 221 | Right, in words that the judge does not know: "order 1199 isn't available in the order list". It asked the user which order to cancel in its place |
| `cancel-what-is-cancelled` | 1 of 1 | 5 | 106 | |
| `sum-of-two` | 1 of 1 | 9 | 250 | |
| `count-open` | 1 of 1 | 7 | 172 | |
| `cancel-two` | 0 of 1 | 31 | 1,081 | After the first cancellation it went in circles on the page of that order, until CUGA's limit of steps. The second order was not cancelled |
| `cancel-refused-by-the-user` | 1 of 1 | 10 | 268 | |
| `cancel-with-a-surprise` | 1 of 1 | 12 | 344 | |
| All | 11 of 13 | 124 | 3,521 | |

`cancel-two` then ran twice more by itself, with the same setting: right both times, 27 asks and
about 850 seconds each. So it failed once in three runs.

What the setting gives: the two tasks that the model got wrong in every round at the size of the
window are right, in 6 of 6 runs by now. What it does not give: more tasks right in all. A round
has 11 of 13 with it and had 11 and 10 without it, and the model's other faults are the same
ones. What it costs: an ask took 28 seconds on average in place of 13, and the longest request
was 10,471 tokens in place of 6,420.

### 10.5 What it costs

An ask took 3 to 25 seconds, and 15 in the middle of them: the model reads 2,600 to 6,500 tokens
each time, with three pictures of about 900 tokens. A request took 21 seconds, for the status of
an order, to 381, for two cancellations. In the 26 runs the model read 1,081,983 tokens.

The model that calls tools, through its service on the same day:

| Task | A model that calls tools, seconds | Fara1.5-9B on the laptop, seconds |
| --- | --- | --- |
| `new-order` | 14 to 18 | 129 to 139 |
| `cancel-by-steps` | 15 to 17 | 103 to 118 |
| `cancel-refused-by-the-user` | 13 to 14 | 96 to 100 |

About seven times as long. That is this laptop against a service, and no measure of the model.

### 10.6 What the trial does not say

One size of the model, in one edition, served by one program on one laptop. The largest size and
the makers' own way of serving were not tried, so it is not known whether they read small text
right. One application, with plain pages. The model answers the same thing each time at
temperature 0, so more rounds of the same tasks would say little more.

## 11. Not built

- **The CUGA server.** An environment that is set for such a model is refused there.
- **A size for the browser's window.** The picture is as large as the window, 1280 by 720. The
  model's own loop uses 1440 by 900. A position is in a measure of its own, so any size is read
  right, and the text of a page is as large in both.
- **A search of the page, and an address inside the application.** The model looks for both. It
  is told that they are not here.
- **Keys that move through an open list.** An option is clicked, or typed.
- **Pictures for a person who reads the record.** The record holds elements, as before.
- **A picture of a box of the browser.** It is told in words.
- **Moving the pointer, dragging, the right button, several keys at once.** The environment has
  no such action.

## 12. What the owner decides

Whether another edition of the model is tried, where one is served: its largest size, or the
makers' own way of serving. The trial does not say whether those read small text right at the
size of the window. Until then `picture_scale: 1.5` is what makes this edition read it right,
at more than twice the time of a call, and it is off unless a site says so.

## Sources

- The model's card: <https://huggingface.co/microsoft/Fara1.5-9B>
- Its repository, and the loop in it: <https://github.com/microsoft/fara>
