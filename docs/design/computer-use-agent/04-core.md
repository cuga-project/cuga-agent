# Computer-use agent: the core (milestone M1)

Status: built 2026-12-15 on CUGA v0.4.7 (`5c461f97`). M1's exit condition is met: a ten-step
procedure runs on the test application by code alone, and every failure named in
[02-plan.md](02-plan.md) has a test. Nothing here uses a model or CUGA's graph.

## What exists

| Where | What |
| --- | --- |
| `src/cuga/backend/computer_use/model.py`, `environment.py` | What an environment shows and what can be done to it; the contract every environment implements |
| `profile.py` | The known states of one application as signatures; what an action does in a state |
| `procedure.py` | A repeatable task as data: parameters, steps, checks, values to keep |
| `gate.py` | Allow, ask or block, decided by code from rules and grants |
| `journal.py`, `sessions.py` | What a run did, written down as it happens; the live sessions, outside any saved state |
| `executor.py` | Runs a procedure step by step |
| `render.py` | The one text form of an observation, with a size limit. Since 2026-12-23 a third of it is the text's where a screen has that much to say, however many elements there are, and a field that holds a long text is shown by its beginning and its end. Since 2026-12-24 it shows the part that an observation names and says what stands around it, and it measures such parts for an environment: `room_in_parts`, `takes` and `fits` |
| `parts.py` | Since 2026-12-24: what an environment needs that shows a state part by part. The lines and the elements as one sequence, how much of it one part holds, where the application stands when something else scrolled it, and how the beginning of a part is found again in a later reading. Nothing in it knows of a kind of environment |
| `testing/` | The contract checks, the order desk application, its in-memory environment, its profile and procedures |
| `tests/unit/computer_use/` | 153 tests, about 2 seconds, no network |

The package is not imported by `import cuga`. What `import cuga.backend.computer_use` loads needs
pydantic and nothing else from CUGA. Of the modules that were added later, three import CUGA
(`adapter.py`, `hosting.py`, `evaluation.py`), two read YAML (`files.py`, `evaluation.py`), and
`web.py` loads Playwright when a browser is started. Each is imported on its own.

## The contract, as built

```python
class Environment(Protocol):
    kind: str
    def actions(self) -> Sequence[ActionSpec]: ...                  # known before anything is opened
    async def open(self) -> Observation: ...                        # sign in, reach the start state
    async def observe(self) -> Observation: ...                     # changes nothing
    async def act(self, action: Action, *, expected_version: int) -> Observation: ...
    async def wait(self, *, timeout: float) -> Observation: ...
    async def close(self) -> None: ...                              # safe to call twice

@dataclass(frozen=True)
class Observation:
    version: int            # rises whenever the content changes, whoever caused it
    digest: str             # names the content; element ids are left out of it
    stable: bool            # False when the environment stopped waiting before the application settled
    title: str
    address: str
    elements: tuple[Element, ...]   # id, role, name, value, editable, options; an id names one element
    messages: tuple[str, ...]
    body: str
    changing: tuple[str, ...]       # the lines of body that the application writes anew by itself
    ended: bool             # the application ended the session by itself: this is the last it showed
    part: Part | None       # the part that a screen shows, of a state that holds more than a screen does
```

Four fields came later. `options` of an element is what a choice offers. `changing` is there since
2026-12-22: a reading that differs from the one before only in such lines is the same screen, with
the same version and digest. `ended` is there since 2026-12-23: a program on a terminal ends when it
is left, and that is no failure. Such a screen is settled and nothing on it can be typed into, which
is checked when the observation is made, and a message of it says that the session ended. An id is
valid for the version it was read on, and an environment may keep it from one version to the next,
as the web does since 2026-12-21. `part` is there since 2026-12-24: a state may hold more than a
screen shows, and an environment that shows it part by part names the part: which of the elements,
which lines of the text, and what brings the other parts. The observation still holds all of the
state, so that code finds every element wherever the part stands, and another part of the same
state is another screen, with another version. The web does so:
[17-long-pages.md](17-long-pages.md).

An environment makes three promises, and `testing/contract.py` checks them on any implementation:

- `act` and `wait` return within a bounded time. An application that has not settled gives
  `stable=False`.
- An action for a version other than the current one is refused, and a refused action sent
  nothing. The refusals are `StaleObservation`, `InvalidAction` and `SessionClosed`.
- Any other failure leaves it unknown whether the action reached the application.

An application may end its session by itself. The `act` or `wait` during which it ended returns
the last screen with `ended` set, and every call after it raises `SessionEnded`, which is a
`SessionClosed`: nothing was sent, and nothing was lost. One that ended while nobody was calling
is found so by the next call, and its last screen is not shown. An action that is chosen on a
last screen sends nothing: the model is told that the application has ended its session, and a
new one is opened for it. The terminal kind does this ([08-terminal-and-files.md](08-terminal-and-files.md)).

## What the executor does at every step

1. Make sure the application has settled.
2. Recognise the state. Go on only if it is the state the step expects.
3. Build the action for the screen as it is now. Its target is found by its role, its name and,
   since 2026-12-23, by what it holds.
4. Classify the action: read, navigate, write, destructive or leave.
5. Ask the gate.
6. Write the intent down. For an action that changes data it is forced to disk first.
7. Act.
8. Write the outcome down.
9. Check the state, the checks and the values the step asks for.

## The rules it keeps

Each rule has at least one test that fails when the rule is broken on purpose.

| Rule | How |
| --- | --- |
| Nothing is opened or sent before the needed grant exists | A procedure that may change data asks for a grant first. The session opens after the approval. Since M3 this is one of four settings (`at_start`); the default asks at the first step that changes something |
| Code acts only where it is sure | A state counts as known when exactly one signature matches. No match and several matches both stop the step |
| An action fits the screen it is sent to | The action names the version it was decided on. A screen that changed is read again, at most twice |
| A procedure does only what it declares | A step whose effect class the procedure does not list is blocked, not offered for approval |
| A block cannot be approved away | Read-only runs and forbidden classes are checked before grants. On a screen that is not recognised an action may have more than one class, and a block holds for each of them. A further check can only make a verdict stricter |
| An approval covers what was shown | A grant names the procedure, its parameters, the environment, the effect classes and an expiry. An approval of one action also names the step and the screen, and is used up by that action |
| An approval answers one request | An approval for another request, or when nothing is waiting, is refused and changes nothing |
| An action that changes data is never sent twice | The intent is on disk before the action and the outcome after it. A failure in between ends the run as "outcome unknown". Resuming sends nothing |
| An unknown outcome is said first | After a restart an intent without an outcome is reported before any other problem with the run |
| The journal is what happened | A record that missed its last save is brought in line with the journal before the run goes on |
| A step that changes no data and was cut short is settled by the screen | The same content as before means it did not happen. The state it leads to means it did. Otherwise the step is handed back |
| A new session is not the old one | After a loss the run goes on only from a step marked safe to take up again, in its expected state. A loss before anything was done is no loss |
| One thing at a time | A second call on a conversation that is acting is refused, not queued |
| A secret is named, never written | An action carries the name. The environment fills in the value. The journal holds the name |
| A parameter cannot change a pattern | A value that lands in a regular expression is escaped |
| A procedure that changed while a run waited is refused | The run keeps a digest of the definition it started with |

## How a run ends

| Status | Meaning | Goes on with `resume` |
| --- | --- | --- |
| `done` | Every step is done | no |
| `approval_needed` | A person has to agree to a procedure or to one action | yes, with the approval |
| `unexpected_state` | The application is not where the step expects it, a target is missing, or a check failed | yes, after it is put right |
| `not_stable` | The application has not settled | yes |
| `stale` | The screen kept changing before the step could act | yes |
| `interrupted` | A step that changes no data was cut short | yes |
| `session_lost` | The session is gone | yes, from a safe step |
| `blocked` | A rule forbids it | no |
| `denied` | The person said no | no |
| `outcome_unknown` | It is not known whether an action that changes data took effect | no |
| `time_up`, added in M3 | The time given for one call was used up, between two steps | yes |
| `invalid` | The parameters, the procedure or an action do not fit | no |
| `abandoned` | The caller ended it | no |

Every result says the step the run stands at, the reason in one sentence, the state the application
is in, and the values kept so far.

## The order desk

The test application for legacy systems, written from scratch: a sign-on, a menu, a list with pages,
a form that checks what was typed, a screen that asks for confirmation, a line for messages, and
moments when it is busy. It is a plain state machine. Its environment reads it in memory and can
fail on purpose: before an action is sent, after it, or by dropping the session.

Its profile and procedures are plain data in `testing/order_desk_profile.py`: seven signatures, nine
effect rules and three procedures. The ten steps of `cancel-order`:

| Step | Expects | Action | Then |
| --- | --- | --- | --- |
| choose-find | menu | type "2" into Option | |
| open-find | menu | press enter | find |
| type-number | find | type the order number | |
| open-order | find | press enter | order, with the right number and status "open" |
| type-command | order | type "C" into Command | |
| ask-to-cancel | order | press enter | confirm |
| type-reason | confirm | type the reason | |
| type-yes | confirm | type "YES" into Confirm | |
| confirm | confirm | press enter, the one destructive action | order, with the message of the cancellation; the refund is kept |
| back-to-menu | order | press escape | menu |

## Numbers

- A step taken by code costs about 1.2 ms of our own time with the journal on disk, and 0.1 ms with
  the journal in memory (median over 200 runs). The target in the plan is 5 ms. A step taken by the
  model cost 1,757 ms in [03-baseline.md](03-baseline.md).
- 153 tests run in about 2 seconds.
- 31 safety rules were broken on purpose, one at a time. The tests catch every one. The first
  round missed one, and it was a real fault: after a restart, another problem with the run could
  hide an unknown outcome. It is fixed and has its test.

## Decisions taken while building

The plan had left these open.

- **Typing has no effect on the application.** On a text screen nothing is sent until a key is
  pressed. So `type` counts as a read, and the key carries the effect: the same enter is a
  navigation on the menu, a write on the order form and destructive on the confirmation screen.
- **A key with no rule in a known state counts as a write.** A profile lowers it where it knows
  better. An action can also say so itself, for one value of an argument: on the web the keys that
  only move change nothing, since 2026-12-21.
- **`safe_to_resume` is a property of a step.** It says: when the application shows the state this
  step expects, nothing from the earlier steps is needed to go on.
- **The executor does not close sessions.** A session belongs to the conversation, so that a model
  can go on in it after a procedure. The registry closes it.
- **Refusals are a type.** An environment raises `Refused` only when it sent nothing. The executor
  treats every other failure as an action whose outcome is unknown.
- **Data is validated once, values are not.** Profiles and procedures are pydantic models, checked
  when they are read. Observations and actions are plain frozen dataclasses, built on every step.

## Not in M1

- Steps taken by a model, and the adapter into `CugaAgent`. Built since, in M2:
  [05-model-steps.md](05-model-steps.md).
- A procedure started by a model, and the model putting right what stopped it. Built since, in M3:
  [06-procedures.md](06-procedures.md).
- Procedures and profiles read from files, and the checker for those files. Built since, in M5:
  [08-terminal-and-files.md](08-terminal-and-files.md).
- The web environment and the order desk behind a real terminal. Built since, in M4 and M5:
  [07-web.md](07-web.md), [08-terminal-and-files.md](08-terminal-and-files.md).
- A person settling an unknown outcome. M2 has it for steps taken by a model. Since M3 it is one
  rule for the conversation: after a person settled it, a model and a procedure can change things
  again. The run that ended unknown stays ended, and a new one starts.
- The timer that closes idle sessions. Built since, in M7: once an adapter is attached to its agent
  it closes a session that nobody used for `idle_seconds`, 900 unless it is set otherwise
  ([12-in-the-server.md](12-in-the-server.md)).

## How to run

```bash
uv run pytest tests/unit/computer_use
```
