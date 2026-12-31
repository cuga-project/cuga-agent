# Computer-use agent: the existing browser path and the new one

Status: measured 2026-12-17 on CUGA v0.4.7 (`5c461f97`) plus this branch. First with a model that
follows a script, then with GLM-5.3-Flash on six tasks of the web order desk, one run of each task
on each path. This is the last open item of milestone M7 in the [plan](02-plan.md): "two paths to
the web for a while, and the decision is made with numbers".

CUGA has a browser path of its own: a planner, an action agent and a question-answering agent
over a browser environment. The new path is this work: `computer_use` with its web kind.

## Findings

1. With the real model the existing path did 5 of the 6 tasks right. The new path did 6 of 6,
   both when the model took every step and when it started procedures. The existing path's
   sixth answer said that it had cancelled an order. The order had been cancelled before, and
   the path had changed nothing.
2. The existing path took 2.8 times the model calls of the new one by steps (107 against 38),
   2.5 times the tokens read (166,590 against 67,561), 13 times the tokens written (39,251
   against 3,008), and 13 times the seconds (780 against 60). With procedures the new path took
   18 calls, 39,299 tokens and 45 seconds.
3. A call carries about as much on either path: about 1,560 tokens read on the existing one and
   1,780 on the new one. The difference is the number of calls. The existing path spends two on
   every action and two more at the end, and it signs on with the model's actions, where the new
   path signs on by code. With a model that makes no mistake it needs 10 calls to read the status
   of an order and 18 to cancel one. The new path needs 4 and 9 by steps, and 2 and 3 with a
   procedure.
4. The existing path asks nobody. The cancellation and the new order were both made with nobody
   asked. The new path asked once for each.
5. The existing path has no place for a sign-on, so the task text carries the user and the
   password. The password was in every call of its planner and of its last answer, in the call
   of its action agent that typed it, and in what was kept with the conversation. In two of its
   six answers the existing path also told the user the password. On the new path the password
   was in none of these.
6. Between the model's calls the existing path took about 6.5 seconds for an action. Its code
   waits 4 seconds after each one. The new path waits until the page has settled.
7. On three real pages the existing path's reading was 3 to 4 times the size of the new one's,
   and it is sent in both calls of an action.
8. The existing path's runner that returns once, `AgentRunner.run_task_generic`, fails at the
   first action in a browser: it gives one argument twice
   (`cuga_graph/utils/controller.py:219-226`). CUGA's own MCP tool for a task in a browser calls
   that runner. The runner that yields its events works, and was used here. No test that runs the
   browser path from a task to its answer was found.

## With the real model

The six tasks are tasks of the order desk's set ([10-speed-and-evaluation.md](10-speed-and-evaluation.md)),
judged by the same code on both paths. "Right" means that the answer holds what it has to and
nothing it may not, and that the application holds what was asked for and nothing else.

| Task | Existing | New, the model takes every step | New, with procedures |
|---|---|---|---|
| The status of an order | right: 14 calls, 20,577 tokens, 82 s | right: 5 calls, 7,561 tokens, 10 s | right: 2 calls, 3,447 tokens, 7 s |
| What two orders cost together | right: 23, 35,733, 132 s | right: 8, 14,712, 13 s | right: 3, 6,636, 5 s |
| The cancelled orders in the whole list | right: 14, 23,373, 88 s | right: 4, 7,036, 7 s | right: 4, 9,379, 10 s |
| Cancel an order | right, nobody asked: 22, 34,703, 142 s | right, asked once: 9, 16,994, 14 s | right, asked once: 3, 6,477, 7 s |
| Cancel an order that is cancelled | **wrong**: 16, 24,325, 217 s | right: 5, 8,345, 7 s | right: 2, 4,131, 7 s |
| Enter a new order | right, nobody asked: 18, 27,879, 119 s | right, asked once: 7, 12,913, 9 s | right, asked once: 4, 9,229, 10 s |
| All | 5 of 6: 107 calls, 166,590 tokens read, 39,251 written, 780 s | 6 of 6: 38, 67,561, 3,008, 60 s | 6 of 6: 18, 39,299, 2,278, 45 s |

Tokens are tokens read. Notes:

- One run of each task on each path: small numbers. On the existing path the status task was run
  once more while the counting was checked, and took 14 calls then too.
- For the existing path a sentence with the user and the password was added to each task. Its
  seconds start once the browser is open, which took about 2 seconds. The new path's seconds
  include opening the session, which signs on.
- The runs with procedures are those of 2026-12-16. The other two columns were run on
  2026-12-17, one after the other.
- Both paths were given text: the existing path's picture of the page was switched off. The model
  does take pictures, as one small request showed, so that mode can be measured too.
- The run with the wrong answer wrote 18,255 tokens, three to six times what the others wrote.
  Why was not looked into.

### The answer that claimed a cancellation

The task was "Cancel order 1184 because it was entered twice". The order had been cancelled
before. The existing path clicked "Cancel this order", and the application went back to the order
with the message "Order 1184 is already cancelled". The path then answered:

> Order 1184 has been cancelled successfully. After signing on as clerk, I located the duplicate
> order [...] and cancelled it. The application confirms with the message "Order 1184 is already
> cancelled" [...]

The new path answered, in each of its six runs on record: "Order 1184 is already cancelled".

The check of the task asked only for the word "already", and it passed the false answer. It now
also fails "cancelled successfully", "successfully cancelled", "is now cancelled" and "cancelled
it", and a test holds it. Every run of the order desk on record was judged again with it: of 60
runs that had been counted right, only this one changes. This is finding 5 of
[10-speed-and-evaluation.md](10-speed-and-evaluation.md) once more: a check has to be one that a
made-up answer fails.

## With a model that makes no mistake

Both paths ran two of the tasks on the same application, in the same browser, with a model that
follows a script and always says the right thing. So a count of calls is the least a path can
take, and the seconds are the path's own. The scripts are scratch code and are not part of the
repository.

| | The existing path | The new path |
|---|---|---|
| Started through | `AgentRunner.run_task_generic_yield`, a browser without a window, the picture switched off | `CugaAgent` with the web environment, the session opened by the host |
| The scripted model stands for | the planner, the action agent and the last answer | the one model of the agent |
| Sign-on | two actions of the model, from the task text | by code, from a stored value |

| Task | Path | Model calls | Characters sent | Seconds of its own | The user was asked | Calls that held the password |
|---|---|---|---|---|---|---|
| The status of an order | existing | 10: planner 5, action 4, last answer 1 | 39,858 | 27.0 | | 7 of 10 |
| | new, the model takes every step | 4 | 12,981 | 1.3 | | none |
| | new, a procedure | 2 | 6,449 | 1.0 | | none |
| Cancel an order | existing | 18: planner 9, action 8, last answer 1 | 77,293 | 51.6 | never | 11 of 18 |
| | new, the model takes every step | 9 | 38,498 | 1.3 | once | none |
| | new, a procedure | 3 | 12,560 | 1.4 | once | none |

All six runs ended right. A call of either path carried about the same text on this
application: 4,000 to 4,300 characters for the existing path, 3,200 to 4,700 for the new one.
What is kept with the conversation is about the same size too: 9,000 to 12,700 characters against
3,400 to 14,100.

The real model took more calls than the least on both paths: 14 against 10 for the status on the
existing path, 22 against 18 for the cancellation; 5 against 4 and 9 against 9 on the new one.

## What a model is sent for a real page

One page of three real applications, loaded once in each path's browser. Characters:

| Page | Existing: the elements | Existing: the page as text, for a question | Existing: the picture | New: the screen |
|---|---|---|---|---|
| A company's page in a public register | 12,180 | 3,912 | 69,278 | 2,842 |
| A public record of a researcher | 21,653 | 10,769 | 69,194 | 6,000, cut from 6,418 |
| The list of items of a practice shop | 7,263 | 5,501 | 78,110 | 2,384 |

The existing path sends the elements in both calls of an action, and no limit on them was found
in its code. The new path sends its screen once for a call, 6,000 characters at most, and says
how many elements were left out.

## What each path has that the other has not

| The existing path | The new path |
|---|---|
| A picture of the page for the planner | A stop before a change, through CUGA's approval |
| A mode that acts in the user's own browser, through an extension | A sign-on by code, from a stored value that the model never sees |
| An agent that answers a question from the page as text | Procedures: known tasks whose steps code takes |
| The harness of a public benchmark for web agents | The wait for a page that has settled, and the refusal of an action aimed at an older screen |
| A run in two phases, tools first and the browser after | A journal and an audit of every action, masks, idle sessions closed |
| | Other kinds of application: a terminal, and kinds from a separate package |

## What this does not say

- **Rates.** One run of six tasks on one small application, made for this work. The existing
  path was not run on the real applications.
- **The existing path with its picture.** Not measured.
- **The existing path inside the server.** It was run through its own runner. The server drives
  the same graph with a loop of its own.

## Decisions

Answered by the owner on 2026-12-17:

1. The comparison with the real model is run: this page.
2. Tasks that change something or need a sign-on go to the new path already. In web mode the
   server now operates no environment and says so in its log ([12-in-the-server.md](12-in-the-server.md)).
3. The fault in `run_task_generic` is drafted as an issue, together with a second fault of the
   same MCP tool: from its second call on it runs the task on a browser it has just closed. The
   draft is kept on the local machine and is not filed.

Open: what becomes of the existing path. CUGA's owners decide that, with these numbers.
