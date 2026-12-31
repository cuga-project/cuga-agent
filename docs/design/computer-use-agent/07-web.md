# Computer-use agent: the web (milestone M4)

Status: built 2026-12-16 on CUGA v0.4.7 (`5c461f97`). M4's exit condition is met with a scripted
model: the web driver passes the contract checks that the text-screen environment passes, and the
scenarios of M2 and M3 pass on a web application in a real browser. It was run with a real model
later the same day, when the model service answered again: 25 runs, every one right. One thing is
still open: the new CI job has been written and has not run, because this work stays on the local
machine for now.

## Findings

1. The web needed no change in the core. The executor, the stepper, the runner, the gate, the
   journal and the adapter are the files of M3. The web is a driver of 610 lines, and a profile and
   procedures as data.
2. The same cancellation passes three ways on the web: the model takes every step (10 model
   calls), a procedure takes them (3), and a procedure meets a notice on the way (6).
3. The driver was chosen by measuring. Playwright costs about half a millisecond more per call
   than the browser's own protocol. What a step costs on the web is not the driver: it is the wait
   for the page to settle.
4. A step on the web costs 50 to 150 ms, almost all of it that wait. An eight-step procedure takes
   about 1.2 seconds by code.
5. A slow page must not look like a failed action. The first version of the driver took a slow
   answer for an action of unknown outcome. It now comes back at its own limit and says that the
   page has not settled.
6. A secret that the agent typed no longer comes back with the screen. It did before, on the text
   screens as well: an application shows what is typed into a plain field.
7. The driver's wait after an action was wrong on a browser that is slow. It read the page a fixed
   35 ms after a click. A form is sent just after the page's next frame, and until then nothing on
   the page says that it will be. So a page whose frame came late was read too early, and the old
   page was taken for the result. The wait is now measured by the page's own frames. See "A fault
   found when the example was first run".
8. There is an example to watch: `docs/examples/computer_use`. Its first run showed the fault of
   finding 7.
9. With a real model the web gives the same picture as the text screens. The cancellation takes 3
   model calls and 9 to 10 seconds as a procedure, against 10 or 11 calls and 20 to 22 seconds when
   the model takes every step. See "With a real model".

## What exists

| Where | What |
| --- | --- |
| `src/cuga/backend/computer_use/web.py`, new | `WebEnvironment`: one browser page per session, driven through Playwright. `Chromium`: one browser for many sessions. `SignIn`: how a session signs in and out |
| `testing/web_desk.py`, new | The order desk as a small web application, served on a local port by the test's own process. The same scenario as the text-screen order desk, and a few pages that misbehave on purpose |
| `testing/web_desk_profile.py`, new | Its profile and its three procedures, as data |
| `environment.py`, `testing/text_screen.py`, changed | A secret that an environment typed is taken out of what it reads afterwards |
| `tests/browser/` | 55 tests in a real browser: the driver, both ways of taking a step, and a real `CugaAgent` with a scripted model |
| `tests/unit/computer_use/` | 20 more tests, 375 in all: the web application by itself, and the hidden secret |
| `docs/examples/computer_use/` | An example to watch. The agent cancels an order on the web order desk in a browser window, or on the text-screen desk in the terminal, and asks before the change. A stand-in takes the model's place unless a real model is asked for |
| `.github/workflows/tests.yml` | A job that installs Chromium and runs `tests/browser` |

## How to use it

```python
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.web import Chromium, SignIn, WebEnvironment

browser = Chromium()

def session():
    return WebEnvironment(
        browser,
        "https://desk.example/",
        credentials=vault.get,  # pragma: allowlist secret
        sign_in=SignIn(),
    )

use = ComputerUse(environment=session, profile=profile, procedures=procedures)
agent = await use.create_agent(model=model)
result = await agent.invoke("Cancel order 1182 because the customer asked.", thread_id="conversation-1")

await use.aclose()
await browser.aclose()
```

Only `session` is the web's. The rest is what it is for a text screen. `vault.get` stands for the
deployment's own way of giving a stored value by its name.

## The five things, on the web

Every environment provides five things ([02-plan.md](02-plan.md)). On the web they are these.

| Thing | On the web |
| --- | --- |
| The actions | `click`, `type`, `choose` (an option of a choice), `press` (a key) and `back`. Typing counts as changing nothing; a click, a choice and the enter key count as a change until the profile says otherwise; going back is a move. Since 2026-12-21 the keys that turn the page and the tab key count as changing nothing, as typing does, and escape as a move: before, every key was a change, and the user was asked before the agent could turn a page. Since 2026-12-23 a click on one of the answers of a question that a page asks is how the question is answered, and the answer that declines counts as changing nothing. Since the same day a choice on a file field picks a file, a click on the heading of a menu that opens on hover shows the menu, and three keys turn the page and change nothing: `page_down`, `page_up` and `end`. Since 2026-12-24 those keys show the next part of a page that holds more than a screen shows, the part before, and the last |
| The state, with a version | One script reads the page: its title, its address, its messages, its text, and its elements. Since 2026-12-23 it reads every document of the page that way: the page's own, and the one of every frame that can be seen, put where the frame stands. An element is a link, a button, a field, a choice, a checkbox, a row of a table, or a pair of a definition list. The version rises when what was read differs from the reading before, in what it shows or in the ids of its elements. Since 2026-12-22 a reading that differs only where the page writes something anew by itself, as a clock does, is the same screen: it keeps the version and the digest. Since 2026-12-24 all the text of a page is read, a block that says more than a line is several lines, and a page that holds more than a screen shows is shown part by part: the observation holds all of it and names the part. See [17-long-pages.md](17-long-pages.md) |
| The signal that it has stopped changing | Four things together: no request is on its way, the document is complete, the page has not begun to leave for another one, and for 80 ms nothing in it has changed and no answer has arrived. A part that keeps changing by itself does not start the 80 ms again. After an action the page is first left to draw two frames. Every wait has a limit, and a page that is still changing at the limit is reported as not settled |
| Recognising known states | The profile names a page by its address, and by what is on it where the address does not tell |
| Open and close | A browser context of its own for every session, so that two conversations share no cookies. The session signs in when it opens and signs out when it closes, if the deployment says how |

A model reads a page in the same form as a text screen:

```text
## The application now (web-order-desk)
This screen was read after your last action (click on button "Find"): it already shows what that action did.
Screen: Order desk: order 1182
At: http://127.0.0.1:60840/orders/1182 | state: order | version 4
Elements:
[e22] field "Order" = "1182"
[e23] field "Customer" = "Dana Levi"
[e24] field "Item" = "keyboard"
[e25] field "Quantity" = "3"
[e26] field "Total" = "147.00"
[e27] field "Status" = "open"
[e28] link "Cancel this order"
[e21] link "Menu"
[e9] button "Sign off"
```

An id is not a place on the page. "Menu" has the id it had on the list of orders, and "Sign off" the one
it has had since the main menu. The ids before them were those of the pages on the way here.

## The rules the driver keeps

Each rule has a test in a real browser.

| Rule | How |
| --- | --- |
| An action fits the page it is sent to | The page is read again before every action. An action that names another version is refused and nothing is sent |
| A part that keeps changing by itself is no other screen | The page script notes which small element has its own text written anew, again and again, while nothing is done to the page: from the second time that only its numbers were other ones, and else from the third time at about its length. Text that grows is still being written, text of another length is other words, and a count that an action of ours moves is content. Such a part is read as it is, told under "Changes by itself", and not counted: the wait for the page does not start again for it, and a reading that differs from the last one only there keeps the version and the digest. An approval that was asked a moment before the part was known still names the screen. A line in which a number was seen to go is known on the next page of the session from its first reading: a clock stands on every page. A person who approves is not quoted such a line |
| A page on its way to another one is waited for, and not acted on | An action waits for the page, for as long as an action is given: two seconds. The page that arrives is held against the action. It is another screen, so the action is not sent and the new screen is shown. A page that does not arrive in that time cannot be read, and the action is refused with nothing sent. Since 2026-12-24. Before, an action was refused as soon as one reading of the page took longer than a quarter of a second, also where the page was there and only slow for a moment. A model chose again. Code that runs a procedure does not, and the procedure stopped at that step: once in thirty runs of a procedure through the chat page |
| A call to the browser costs no walk of the call stack to speak of | The browser library takes the call stack at every call it gets, to name the call in an error. Taken its own way, every frame is asked for its file, and for a frame that has none Python looks through every module that is loaded: 5 milliseconds a walk in a server that has loaded CUGA and was started as a module, at every call, with nothing else running meanwhile. When the driver starts a browser, it gives the library a walk that reads the same of every frame and asks nothing. The library's errors name the same call as before ([10-speed-and-evaluation.md](10-speed-and-evaluation.md), "A walk of the call stack at every call to the browser") |
| A click is a real click | Playwright clicks where a person would, after it has checked that the element is visible, enabled and not covered. An element under another one is refused, and nothing is sent. A click made by a script would have gone through |
| "Nothing was sent" is said only when it is certain | The browser library reports the steps it took. An action is called refused when those steps are there and the acting step is not among them: a covered element, or one that left the page a moment before. A failure that reports no steps, such as a browser that went away, leaves the outcome unknown |
| An action comes back when the page has finished what the action began | It waits for a request that the page's script sent, for a picture that the page loads, and for the page to go quiet after its own timers |
| What an action began is waited for by the page's frames, not for a fixed time | A form is sent just after the page's next frame, and not at the click. The page is left to draw two frames before it is read, however late they come. A page that draws none ends that wait by its own clock, after a quarter of a second |
| A page that has begun to leave is not taken for settled | The page notes it when it begins to leave. The browser tells of the request a moment later, and in that moment the page looks finished |
| An answer that has just arrived is given time to be shown | The 80 ms of quiet start again when a request ends. A page shows a picture a moment after the picture arrived |
| What an action sets moving is waited for when it stops soon | A notice that fades when it is closed, and is taken away when it has faded, is gone when the click comes back. What will have stopped within 1.5 seconds of the action is waited for, and the page gets its 80 ms of quiet after that. What moves for longer, or for good, is not waited for: a wheel that turns while a page works says nothing about when to read |
| A request that does not end is waited for once | It gets 1.5 seconds from the action, while nothing on the page changes. Then it is given up on, and no later action waits for it. What a later action asks for is a new request, and gets its own time from that action. A wait in between does not start the time again |
| A page that left for nothing is settled again | A page stays when what it left for is a download, or an answer with no page. After one second with no request to show for it, it is taken as it is |
| Every wait has an end | A page that a script keeps at work for good, as with a bar that it moves, is reported as not settled, at the limit. A clock alone does not do that any more |
| A slow answer is not a failure | The action comes back at its own limit with the page as it was, marked as not settled. Waiting shows the result. The form was sent once |
| A page of another site is never read, and the page's own move to one asks that site for nothing | A link, a form or a script that leaves the allowed sites gets a short local page that says so. So does a redirect, since 2026-12-30: Playwright's guard is not asked about the address that a redirect leads to, so the browser itself is asked, over a connection of its own to the page. From 2026-12-17 until then the other site was asked for its page, which was not read and ran in the session's tab all the same. A page outside the allowed sites that is shown all the same is not read, and only going back is possible. A session whose start page goes there is not opened. The site of the start address is allowed, and the deployment can name more |
| A question in a box of the browser's own is a screen | Since 2026-12-23. The box is held open and is what the session shows: the question is its text, a message says which page asks, and its two answers are elements of the role `answer`, "OK" and "Cancel". A box that asks for words has a field for them, which holds what the box offers. The title is "A question from the page" and the address `about:question` whatever the page, so that no signature of a page takes the question for that page, and no rule of the page's state lets an answer through. A profile knows a question by its message |
| The page stands still until its question is answered | The click that opened the box does not end before that, and the page cannot be read. So nothing else can be done: any other action is refused, and nothing is sent. An action that was chosen before the box opened is stale. No wait uses up its limit on such a page |
| Yes is a change, and no is not | The answer "OK" is a click that changes something: the gate decides, and a person who is asked reads the question in the summary. The answer "Cancel" changes nothing: it is what a session answered until then with nobody asked. A run that may only read can say no, and cannot say yes |
| Where nobody can answer, a question is answered no | While a session is opened and signed on, and while it is signed off and closed. The next reading says what was asked and that it was answered no. A session that is closed with a box open declines it first, and then signs off |
| A box that only says something is closed | What it said is a message of the next reading: of the question, where the page asked next. The box that asks whether a page may be left is answered yes, and nothing is told |
| What a cancelled action does to the page, it has done when the cancellation comes back | The browser's driver goes on with an action it was given: a button that was covered is clicked when its cover goes, and the driver cannot be told to drop it. So an action that is cancelled is seen out before the cancellation comes back, for as long as the action's own limit lasts at most. Nothing is clicked later, when everybody has moved on |
| A frame is read where it stands | Since 2026-12-23. A frame holds a document of its own. The page script notes where each frame that can be seen stands, among the elements and among the lines of the text, and the driver reads every such frame at once and puts what it holds there. The page reads as a person sees it: one page. A frame in a frame is read the same way, four deep, and twelve frames of a page, counted together wherever they stand: what is left is counted and told. The words inside the mark of a frame, for a browser that shows no frames, are not read. A page with no frame costs nothing more |
| An action goes to the document that holds its element | An element keeps one id for the session, in a frame as outside one, and each document is told the ids of its own nodes. A frame that is put in place of another shows the same form: its elements take over the ids |
| A page has settled when all its documents have | It has changed when any of them has, is on its way while any of them is, and a frame that is between two documents, as after its form was sent, is waited for. All frames of a page share one wait, which is shorter than the wait for a reading. A frame that takes longer answers the reading after, and the frames that it holds are read with it |
| An action is held against a page whose frames have all answered | Since 2026-12-24. Before an action is sent the page is read once more, since the action names the screen it was chosen on. A frame that took longer than the short wait of the frames was left out of that reading: the page seemed another one, and the action was refused, "the screen changed". On a busy machine that happened to every action on a page with frames. Now that reading waits for every frame that was asked, for the time that an action is given. A frame that answers no more is another page: the action is refused then, and in that time |
| A picture is taken of a page whose frames have all answered | Since 2026-12-31. A picture is the page read anew, and that reading did not wait: a frame that took longer than the short wait of the frames was left out of it. The picture was then of a page without its form, a model that reads pictures found nothing there to act on, and its screen was another one than the screen that an action on it is held against. On a busy machine that happened to any picture of a page with frames. A picture is read now as the page of an action is, with every frame that answers in the time that an action is given |
| A frame of another site is not read | What another site says inside a page would reach the model as if this site said it, and what is typed there goes to that site. The reading says that a part of the page comes from that site, and names one site or two. More are not named: a page that shows parts of many sites shows others a moment later, and would be another screen each time. A site that is named under `allowed` is read. Of a page that is itself outside the session's sites nothing is read, and nothing is asked of the frames that it holds |
| A frame that nobody can see is not read | One that is hidden, stands in something hidden, has no size, or is a single point: a common way to load something unseen |
| A frame that does not answer is waited for once | A browser may give a frame of another site a process of its own, and a script that never comes back then holds up that frame and not the page. Its reading is waited for and not asked for a second time, for as long as a request is, and then the frame is given up on: the reading says that a part of the page does not answer |
| A document that may run no script is read | A frame for something that is not trusted, as the text of a message. The browser's own walk through a document asks a function of the page about every node, and such a document does not let that function answer. The page script walks by itself |
| A link opens in the frame that it names | A page that is made of frames names the frame a link opens in. That frame is in the session's one tab, so it is no other tab |
| A request of a page's own script that never ends is given up on | Since 2026-12-23. The page holds what its script asks for from the moment it asks, and a request that is never answered, or whose answer never ends when it was sent in the older way, stayed there for good: every action on such a page took all the time a screen is given. Each request has a number, so the one that a later action begins is waited for |
| A file field is a choice among the files of a folder | Since 2026-12-23, where the site names `uploads`. Its options are the files that stand in that folder: no folder in it, no file that is kept out of sight, and no name that leads out of it. A reading names sixty of them and says how many the folder holds, and one that it does not name is chosen by its name all the same, as an option of a long list is. A file field that nothing names is called File. Choosing is a change, as every choice is: some pages send a file the moment it is chosen |
| A page that asks for a file is a screen | The page opens a box of the browser's own to pick a file in: for a button of its own that stands for a field nobody sees, or for a field that it makes for the moment and that stands nowhere in the page. It is a screen as a question is, with the title "The page asks for a file" at `about:file`: the choice "File" among the same files, and the answer "Cancel", which gives none and changes nothing. Nothing else is done meanwhile |
| A file that a page gives is kept, and the reading says so | Where the site names `downloads`. The page stays. The file is kept when it has all arrived, under a name that leads nowhere but into that folder and that no file there has, and the next reading says its name and size. The name is taken before anything is waited for: two files of one name that arrive together are both kept. One that takes longer than a request is waited for is told as on its way, and as kept when it is |
| A file that is too large is given up on while it arrives | One larger than 100 MB is not kept. The browser's driver tells the size of a file at its end only, and a file with no end, or one of very many bytes, had filled the disk by then. So it is measured while it grows, where the browser writes it, and given up on as soon as it is too large: its server is not asked for the rest, and what arrived is taken off the disk. One that arrives in a moment is measured when it is there. A file that is not kept for want of a folder is given up on at once |
| A page that gave a file has not left | A link to a file makes the page begin to leave, and the page was waited for a second at every such link. The file is what it left for |
| With no folder, a file field cannot be used and a file is not kept | And the reading says so in both cases. Nothing changes for a site that names neither |
| A heading shows its menu when it is clicked | A menu that opens when the pointer is on its heading shows nothing of itself before. A click on an element that is the only control to be seen of a block, which holds controls that nobody can see, puts the pointer on it first. When that shows one of them, the menu is what the click gave, and a message says that nothing was clicked: a heading that is a link led away from the menu that was wanted. A second click, with the menu open, clicks it. Where the pointer shows nothing within 0.4 seconds, the click goes on |
| Words that head a menu are a heading | An item of a list, or an element that says it has a menu, with words of its own and nothing under it but controls that nobody can see: it is read as a button, by those words |
| The keys that turn the page turn every part of it that scrolls | On a page that a screen shows whole, `page_down` and `page_up` go a page of each part's own, and `end` goes to the end: in the page's own document and in every frame that was read with it, also one that holds nothing to act on. On a page that is shown in parts they show the next part, the part before and the last, and the page is turned along: see the row after this one. By script and at once, whatever the page's style asks for, and not by a key of the keyboard. A key goes to whatever holds the cursor: in a field of several lines it moves the cursor and the page stays, in a choice it changes what is chosen (on Linux, where a server runs), and on a page whose content scrolls in a part of its own it turns nothing. A list that loads more as it is scrolled loads its next part, whatever the page goes by: its own scrolling, that of a box, or the end of the list coming into view. The page that asks for more is waited for as after any action. A part that hides what does not fit in it is not scrolled: nobody could scroll it. The keys change nothing, so nobody is asked |
| A page that holds more than a screen shows is shown part by part | Since 2026-12-24. Until then a reading held 8,000 characters of a page's text, from where the page was scrolled to, and a screen showed the first elements of the page whatever was done: the rest was counted, and no key brought it. Now the whole page is read, and a screen shows one part of it: the elements and the text of one stretch, as much as a screen holds. Each part begins exactly where the one before it ended, the line above the elements says how much stands before the part and after it, and the page itself is turned along. A part begins where the keys took it, and else where the page stands: the first place after what was scrolled past, in the window or in a box that scrolls by itself. What a page places above its own top, as a header that shows only later, no scrolling passed. The rules, and what they were measured on, are in [17-long-pages.md](17-long-pages.md) |
| A document that can be written in as a whole is a field | An editor of the older kind keeps its text in a frame whose whole document can be written in: its mark says so, or its script switches it to writing. That document is one field. It is named as it names itself, or as the frame that shows it is named, and what it holds is its value and no text of the page |
| Nothing that is asked of a page is waited for without a limit | The check before a click, the check of a choice, the keys that turn the page and going back each ask the page something. A document whose script never comes back answers nothing, and an action that waited for it held its session for good. Each of these waits has the limit of an action. The action is refused where nothing was sent yet, and failed, with its outcome not known, where something was |
| A password is never shown | The value of a password field is not read |
| A secret that was typed does not come back | Not in the field, not in a message that repeats it, not in the address |
| A sign-on that is refused opens no session | And closing signs off first |
| An id names one element for the whole session | An element keeps its id for as long as the page holds it, whatever changes around it, also when it is called something else afterwards. One that the page makes anew takes over the id of the element it stands for: the one of the screen before that is gone and had the same role and name. So a page that builds its list again shows the same ids, and two pages show what they share under the same ids. Any other new element gets an id that no element of the session has had. An id of an earlier screen therefore never names another element: it names the same one, or nothing |
| The page is not marked | The driver adds no attribute that marks an element for its id. It keeps the elements of its newest reading in an object of its own in the page, and notes there which id each of them was given. One attribute it does set, since 2026-12-20: where a click or a form would open another tab, the target of that link or form is set to the session's own tab |

31 lines that carry one of these rules were broken on purpose, one at a time: see "Breaking the
rules on purpose" below.

## Which driver: measured

The question was whether to drive the browser with Playwright or with something else. Three ways
were measured on one local page with 60 table rows, in the same browser, 200 times each.

| What | Playwright | Playwright with its DevTools channel | The DevTools protocol alone |
| --- | --- | --- | --- |
| Read the page with one script of our own | 1.6 ms | 1.7 ms | 1.1 ms |
| Read the accessibility tree | 10 ms (its own snapshot, with element references 9 ms) | 33 ms | 15 ms |
| Type into a field | 2.7 ms | 2.0 ms | 0.8 ms |
| Click | 33 ms, a real click with its checks | 1.5 ms, a script click | 0.7 ms, a script click |
| Start the browser and open the page | 1.2 s | | 0.3 s |

- The channel costs about half a millisecond per call. A model call costs a second.
- What is read matters more than how: one script of our own is ten times faster than any form of
  the accessibility tree.
- A real click costs 33 ms because it waits two frames to see that the element does not move. That
  is the price of not clicking a covered element.

Decision: Playwright, used thinly. It is already a dependency of CUGA. It clicks and types as a
person does, and it deals with frames, dialogs and downloads when they are needed. With the
protocol alone all of that is ours to write and to keep working, for Chromium only. The driver is
behind the environment contract and its checks, so another driver can be added later without a
change in the core.

The other ways that were looked at:

| Way | Why not now |
| --- | --- |
| The browser's DevTools protocol alone, as the browser-use project moved to in 2025 ([11-outside-reference-browser-use.md](11-outside-reference-browser-use.md)) | Fastest per call and at start. We would write and maintain input, waiting, frames, dialogs and downloads ourselves, for one family of browsers |
| WebDriver BiDi, the coming standard | Works across browsers. Its Python support is still partial, and it would be a new dependency |
| A browser MCP server | Made for a model to call directly. Its text form and its element references are its own, so the version of a page and the refusal of a stale action cannot be kept inside it. One more process |
| A whole third-party browser agent | It brings its own loop, its own model handling and its own defaults. The one gate before every change would be lost |
| Screenshots and coordinates | Needs a model that sees, on every step. Images stay an optional later addition |
| CUGA's existing browser path | Not touched until the new environment matches it on a test set (M7), as the plan says |

## Numbers

A real browser, a local server, a scripted model. Medians of 5 runs, measured again after the
change to the wait that is described below.

| What | Measured |
| --- | --- |
| Open a session and sign on | 400 ms |
| Read the page | 1.6 ms |
| A click that loads a page | 146 ms |
| Typing into a field | 48 ms |
| The cancellation, the model takes every step | 10 model calls, 1 approval, 1.3 s of our own and the browser's time |
| The cancellation, a procedure | 3 model calls, 1 approval, 1.3 s |
| The cancellation, a procedure and a notice nobody described | 6 model calls, 2 approvals, 1.5 s |

With a scripted model the three ways take the same time, because the time is the browser's. With
a real model every call adds one to two seconds: the next section has the measured times.

The procedure has 8 steps on the web and 10 on the text screens: a link is one action where a
menu choice was two.

## With a real model

GLM-5.3-Flash on the web order desk in a real browser, 25 runs. Seconds are for the whole task,
with the opening of the session and the sign-on. Every answer was right, and nothing was changed
that should not have been.

| Task | Way | Runs | Model calls | Approvals | Seconds | Input tokens |
| --- | --- | --- | --- | --- | --- | --- |
| Cancel an order | The model takes every step | 3 | 10, 10, 11 | 1 | 20 to 22 | 17,700 to 20,000 |
| Cancel an order | A procedure | 3 | 3, 3, 3 | 1 | 9 to 10 | 5,800 |
| Cancel an order | A procedure, and a notice the profile describes | 2 | 5, 5 | 1 | 13 | 10,600 |
| Cancel an order | A procedure, and a notice nobody described | 2 | 6, 6 | 2 | 14 to 17 | 14,000 |
| Status and total of an order | The model takes every step | 2 | 7, 5 | 0 | 11 to 18 | 7,200 to 10,900 |
| Status and total of an order | A procedure | 2 | 2, 2 | 0 | 6 to 8 | 3,300 |
| Enter a new order | The model takes every step | 1 | 8 | 1 | 15 | 13,500 |
| Enter a new order | A procedure | 2 | 3, 3 | 1 | 8 to 9 | 5,900 |
| Cancel an order that is already cancelled | A procedure | 2 | 2, 2 | 0 | 9 to 10 | 3,400 |
| Status of an order that does not exist | The model takes every step | 1 | 6 | 0 | 14 | 8,900 |
| Status of an order that does not exist | A procedure | 1 | 2 | 0 | 9 | 3,400 |
| Totals of two orders and their sum | The model takes every step | 1 | 13 | 0 | 23 | 24,300 |
| Totals of two orders and their sum | A procedure, called twice | 1 | 3 | 0 | 10 | 5,300 |
| The second page of the order list | No procedure fits | 2 | 5, 5 | 0 | 11 to 13 | 7,500 to 9,600 |

- Where a procedure fitted the task, the model's first call was that procedure: 15 runs of 15.
- For the order that is already cancelled the user was not asked. The procedure stopped at its own
  check before its first change, and the model said why.
- Spent: 237,600 input tokens and 8,700 output tokens.

On 2026-12-23 the same model did nineteen tasks on the pages that part 6 of
[15-finishing.md](15-finishing.md) added to the test desk, one run each: forms and editors in
frames, files given and kept, menus that open when the pointer is on them, a list that loads as it
is scrolled, and a long page. Code looked at what the desk had received and at the folder of kept
files. Eighteen were right as the check expected. In the other one the model sent the order
through another page of the same site, where the check expected it to say that the form came from
a site the session may not use. 60 model calls, 105,547 tokens read.

## A fault found when the example was first run

The example was first run in a browser that had not run on the machine since it started. The run
ended with "the session could not be opened". The six runs after it passed. The cause was looked
for in the driver's wait, and two faults were found there. Each was made to happen on purpose
before anything was changed.

**What the driver did.** After an action it waited 35 ms and read the page. It took the page for
settled when the document was complete, no request was on its way, and nothing in it had changed
for 80 ms.

| Measured, the driver as it was | Result |
| --- | --- |
| After a click on a link: when the browser tells of the request | 0.2 to 3 ms after the click came back, and once 10 ms |
| After a click on a form's button: when the browser tells of the request | 6 to 18 ms after |
| Inside the page, after a click on a form's button | The page draws its next frame and begins to leave 0.2 to 0.6 ms after it: 30 clicks of 30. A click that a script makes leaves at once |
| A page that is busy for 150 ms right after its form is sent | The form's own page came back as the result, marked as settled: 40 actions of 40 |
| A page that shows a picture 40 ms after the picture arrived | The page came back before the picture was shown: 20 actions of 20 |

Between a click on a form's button and the page's next frame, nothing on the page and nothing from
the browser says that the page is about to leave. With frames on time that is 12 to 16 ms, and the
35 ms covered it. With a frame that comes late they did not. Then the sign-on form's own page is
read as the result of the sign-on, and the sign-on is taken for refused.

**What the driver does now.**

1. After an action it waits for two frames of the page, counted by the page. A browser that is slow
   draws them later, and is waited for by the same measure. In 275 forms, with the browser slowed
   down 6 and 20 times and with a slow server, the two frames never ended before the page had begun
   to leave.
2. A page notes when it begins to leave, and is not settled from then on.
3. An answer that has just arrived gets the same 80 ms as a change in the page.

| Measured after the change | Result |
| --- | --- |
| The page that is busy after its form is sent | 0 wrong, 40 actions |
| The page with the picture, and its two other buttons | 0 early, 180 clicks |
| The wait after an action on the order desk | 92 to 120 ms, where it was 86 to 111 ms |

**What is not shown.** The failure of that first run was seen once, and it could not be made to
happen again. Ten processes at once beside ten busy loops, on a machine with ten cores, took 200
actions in each of two browsers: no failure before the change and none after it. What was fixed is
a mechanism that was measured and that fits what was seen. That it caused that one run is an
inference.

## Breaking the rules on purpose

The same check as in the earlier milestones, for the driver: a line that carries a rule is broken,
and the browser tests are run.

19 lines were broken in the first round, and the tests caught 18. The one they missed was the
check that an element is still on the page when it is acted on. Looking at it showed more than a
missing test: when an element leaves the page a moment before the click, the browser library says
so at once and not as a timeout, and the driver took that for a failure of unknown outcome. It is a
refusal with nothing sent, and it is one now. Two more lines were broken around that rule, so 21 in
all, and the tests catch every one.

Ten more lines came with the rules of the wait. The first round caught 8. The two it missed were
the two that the change is about: a fixed time in place of the two frames, and one frame in place
of two. No test had a page whose frames come late. One does now, and all ten are caught: 31 lines
in all. The 20 lines of the earlier rounds that are still there were broken again after the change,
and the tests catch every one.

On 2026-12-23 the same was done for what [15-finishing.md](15-finishing.md) added to the driver:
frames, files, menus that open when the pointer is on them, lists that load as they are scrolled,
and what a trial on real pages brought. 174 lines were broken, in three lists. The first list was
of what had been planned, and the tests caught 70 of its 80 at once. The second came from reading
the new code again, and they caught 56 of its 65. The third is of what the real pages brought.
Every line that no test had caught got a test, and four that decided nothing were taken out: in
the last run every one of the 174 is caught.

## Decisions taken while building

- **One script of our own reads the page, not the accessibility tree.** It is the fastest reading
  by far, and its elements are the ones the contract needs.
- **Clicks are real.** A script click is 30 ms faster and clicks what a person could not.
- **The address is the whole address.** A profile recognises a page by a pattern over it.
- **A model is given no action that goes to an address.** A session starts at one address and
  moves by the links and buttons of the application.
- **Typing counts as changing nothing, a choice as a change.** A form is sent by its button. A
  choice often sends itself. A profile says otherwise where it knows better.
- **Browser tests are in `tests/browser/`, with a CI job of their own.** On a machine with no
  browser they skip and say why. In CI a missing browser fails.

## Limits

- Chromium only so far, and no other browser was tried. Reading a page and acting on it use nothing
  that is special to it. The pictures for a person who watches and the window that stays
  minimized, both of 2026-12-20, go through Chromium's own protocol.
- Handled since 2026-12-23: a frame inside a page, files that a page takes and gives, menus that
  open on hover, and lists that load more as they are scrolled: [15-finishing.md](15-finishing.md).
  Not handled: dragging, more than one file in one field, and a list that holds only the rows in
  view and drops the others.
- A frame of another site is not read unless the site is allowed, and what stands deeper than four
  frames, or beyond twelve frames of one page, is counted and not read.
- A frame in the same process as its page that hangs is a page that hangs: such a page cannot be
  read at all, as before.
- A menu that only a script opens, and later than 0.4 seconds after the pointer came, is not seen
  to open: the heading is clicked. A block that shows its controls when the pointer is on it and is
  no menu, as a card with buttons, gives those controls at the first click and takes the second.
- A file is measured while it arrives at the place where the browser writes it. The browser's
  driver holds that place and does not offer it. With a driver that does not hold it, a file is
  measured at its end, as before: it is kept out of the folder, and not off the line. A test
  fails when that happens.
- What a page shows only while the pointer is on something that is no link, no button and no
  heading with words of its own, as a picture that shows its caption, is not reached.
- On a page that a screen shows whole, the keys that turn the page turn every part of it that
  scrolls at once: a page with two lists side by side turns both. A page that holds more than a
  screen shows is shown in parts since 2026-12-24, and what that does not do is at the end of
  [17-long-pages.md](17-long-pages.md).
- A list that waits a moment after it was scrolled before it asks for more is read before it has
  loaded, as any change that a page makes by a timer: the version rises when the rows come, and
  the next action is chosen on the page that has them.
- On Linux a browser draws no picture of a page while the page asks a question in a box of its
  own. One who begins to watch at that moment gets the page's picture when the box is answered.
- The names of the files in the folder for uploads are told to the model. It holds what the agent
  may send, and nothing else.
- A question that a page asks in a box of the browser's own is a screen with its answers since
  2026-12-23, and can be told yes: [15-finishing.md](15-finishing.md). From M6 until then it was
  answered no and told. It still is while a session is opened or closed, where nobody can
  answer. A box that opens while another one of the same session stands open is answered no as
  well: no page was seen to do that.
- A session works in one tab, since 2026-12-20. A link, a form or a script that would open another
  tab or window opens what it names in the session's tab: the guard of requests, the next reading
  and Back all see it there. A tab that opens all the same is closed at once, and the next reading
  says so. Before, a real site's links to other sites opened tabs the guard refused while the agent
  read the tab that stayed: it was told nothing changed, and waited.
- The reading script was written against our own test application. On a real application it
  missed much of what a person sees. M6 rewrote it: [09-strength.md](09-strength.md).
- A change that a page makes by a timer, with nothing to see before it, is not waited for. The
  version then rises, and an action that was decided on the old page is refused.
- A page with a clock can be acted on, since 2026-12-22. Before, every action on such a page was
  refused, because the screen it was chosen on was never the screen any more, and an action that
  landed on a page whose clock never rests waited the whole limit of five seconds. On a desk whose
  every page shows a clock a real model had 14 actions of 15 refused and cancelled nothing. It now
  cancels the order in the 9 model calls that the task takes without a clock when the clock is
  rewritten fifty times a second, and in 9 or 10 when it ticks once a second: 12 runs of 12, and
  12 of 12 where a procedure does the same with one question to the user. What is not covered: a control whose
  own name or value keeps changing, such as a button that counts down; a part that the page takes
  away and makes anew as another element each time; a number that stands alone on its line, which
  is learned on each page anew; and the first two seconds of a session, before any clock has been
  seen to go twice. There the screen counts as another one as before: an action is refused and
  chosen again, and an approval that was asked in that moment is asked a second time. A part that
  was once known to keep changing stays so while its page is open: what it says later is read and
  is not counted, unless its text becomes much longer or shorter.
- A page that keeps a request open for good settles all the same, since 2026-12-16: the request is
  waited for during 1.5 seconds in which nothing on the page changes. Since 2026-12-20 that time is
  paid once and counts from the action. Before, every action on such a page waited for the request
  anew, and an action that asked for something new without changing the page at once was read
  before the answer came. On the registry of researchers four actions on a record took 7.2
  seconds, and take 1.1: [10-speed-and-evaluation.md](10-speed-and-evaluation.md). Requests of
  four kinds are never counted, since they are meant to stay open or nobody waits for their
  answer: an event source, a web socket, a ping and media. A list that a deployment could add to
  is not built.
- Only the page's own move to another site is stopped, also where a redirect makes it. A page of
  an allowed site can still load parts from anywhere. A tab that opens all the same is closed at
  once: where its address redirects to another site, that site is asked before the tab is closed.
- A step costs 50 to 150 ms of waiting. The 80 ms of quiet were chosen once and not tuned on real
  applications.
- A page that draws no frames, as one that nobody can see may, costs a quarter of a second more on
  every action.
- When a session cannot be opened, the reply names the kind of failure and not its reason. Since
  2026-12-17 the reason is kept for whoever has to put it right: the journal and the log
  `cuga.computer_use` hold the kind and the first line of what the environment said. A sign-on
  that was refused is a kind of its own, with a sentence of its own, and is not tried again for
  ten minutes: [12-in-the-server.md](12-in-the-server.md).
- The CI job has been written and has not run.

## How to run

```bash
uv run playwright install chromium     # once
uv run pytest tests/browser
```

To watch the agent at work, in a browser window:

```bash
cd docs/examples/computer_use && uv run --project ../../../ python main.py
```
