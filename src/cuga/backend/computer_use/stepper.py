"""Takes one action that somebody else chose.

The executor chooses its actions from a procedure. The stepper is handed an
action, in practice by a model, and does what has to happen around it: check
it against the screen the chooser was shown, classify it, ask the gate, write
the intent down, act, write the outcome down, and say in one line what
happened.

Two things keep a model honest here. It can only act on the screen it was
shown: an action is sent with the version of that screen, and a screen that
changed in the meantime refuses it. And it cannot approve anything: an action
the gate wants approved is kept aside under a request id, and only
``confirm``, which the model cannot make succeed by itself, takes it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass
from collections import Counter
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .environment import Environment, InvalidAction, Refused, SessionEnded, StaleObservation
from .executor import ApprovalRequest, NoRecorder, Recorder, check_first, conversation_id, describe_effects
from .gate import Decision, Gate, GateRequest, Grant
from .journal import (
    Journal,
    RunRecord,
    params_digest,
    told,
    unfinished_intent,
    unknown_change,
    unseen_change,
    where,
)
from .model import Action, ActionSpec, Effect, Element, Observation, Secret
from .picture import Picture
from .profile import Profile
from .render import what_the_screen_holds
from .sessions import CHOOSER, NotTriedAgain, SessionKey, SessionRegistry, as_opened

ACTED = "acted"
LOOKED = "looked"
APPROVAL_NEEDED = "approval_needed"
BLOCKED = "blocked"
REFUSED = "refused"
STALE = "stale"
SESSION_LOST = "session_lost"
CUT_SHORT = "cut_short"
OUTCOME_UNKNOWN = "outcome_unknown"
BUSY = "busy"

# The most that one reply repeats of the application's messages. The screen itself shows them whole.
_SAID = 300
# The most that one reply repeats of the first line of a screen's text.
_FIRST_LINE = 80
MOST_STEPS = 10  # of one plan: a plan is a few actions, not a procedure

# Where a reply asks the chooser to look. Whoever offers the actions to a chooser that has no way to look
# puts other words in their place: these are the ones to find.
LOOK_AGAIN = " Not settled yet: look again in a moment."
LOOK_FIRST = "Not done: look at the screen first."
ENDED = "Not done: the application has ended its session, so nothing was sent."
LOOK_TO_OPEN = " Look to open a new one."
LOOK_BEFORE_DECIDING = " Look at the screen before deciding."


@dataclass(frozen=True, slots=True)
class StepResult:
    """What happened, and the one or two lines the chooser is told about it."""

    outcome: str
    text: str
    observation: Optional[Observation] = None
    state: Optional[str] = None
    effect: Optional[Effect] = None
    request: Optional[ApprovalRequest] = None
    changed: bool = True  # for a look: False when the chooser has already been shown this very screen

    @property
    def acted(self) -> bool:
        return self.outcome == ACTED


def steps_id(key: SessionKey) -> str:
    """The journal's name for the actions a conversation takes one at a time."""
    return json.dumps([*key, "steps"], ensure_ascii=False)


def signature(action: Action) -> str:
    """Names one action with its arguments, so that an approval can be tied to exactly it."""
    encoded = json.dumps(action.masked(), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _shown_value(value: Any) -> str:
    return f"secret:{value.name}" if isinstance(value, Secret) else str(value)


def where_it_stands(observation: Observation, state: Optional[str]) -> str:
    """Where the application stands, in as few words as will do: this line stays in the conversation.

    Every message of the screen is named, also one that the line before named already. Leaving
    those out makes the line shorter, and it was tried: a real model then looked at the screen
    again far more often, and one such look costs more than the shorter lines of a whole task save.
    """
    text = f"State: {state}." if state else f'State: not recognised, at "{observation.title}".'
    said = " | ".join(observation.messages)
    if len(said) > _SAID:
        text += f" Messages: {said[: _SAID - 3].rstrip()}..."
    elif said:
        # A message that an environment words is a sentence, and one of a screen seldom ends with a full stop.
        text += f" Messages: {said}" + ("" if said.endswith((".", "?", "!")) else ".")
    if not observation.stable:
        text += LOOK_AGAIN
    return text


_where = where


def _besides(observation: Observation, target: Optional[Element]) -> Tuple[Any, ...]:
    """What a screen holds, without the value of the element an action was aimed at."""
    rest = tuple(
        (e.role, e.name, e.value, e.editable)
        for e in observation.elements
        if target is None or (e.role, e.name) != (target.role, target.name)
    )
    return observation.title, observation.address, observation.messages, observation.body, rest


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _named(element: Element) -> str:
    return f'{element.role} "{element.name}"'


def _differences(shown: Observation, after: Observation, most: int = 3) -> str:
    """The elements that differ between two readings of one state, a few of them, in words.

    Each one that is still there is told with the id it has now. Without the id, a real model that
    saw the button it had just clicked under another name took its screen for an old one, and
    looked at it again.
    """
    before, now = list(shown.elements), list(after.elements)
    told: List[str] = []
    if len(before) == len(now) and all(old.role == new.role for old, new in zip(before, now)):
        # The same things in the same places: one of them is called something else, or holds something else.
        for old, new in zip(before, now):
            if old.name != new.name:
                told.append(f'[{new.id}] {_named(old)} is now "{new.name}"')
            elif old.value != new.value:
                told.append(f'[{new.id}] {_named(new)} is now "{new.value}"')
    else:
        was = Counter((e.role, e.name) for e in before)
        there = Counter((e.role, e.name) for e in now)
        told += [f"new: [{e.id}] {_named(e)}" for e in now if (e.role, e.name) not in was]
        told += [f"gone: {_named(e)}" for e in before if (e.role, e.name) not in there]
    if not told:
        return ""
    more = len(told) - most
    return "; ".join(told[:most]) + (f", and {more} more" if more > 0 else "")


def _begins(observation: Observation) -> Optional[Tuple[int, int]]:
    """Where the part begins that a screen shows of a state shown in parts: None of a state shown whole.
    A part that begins where it began is the same part, also when it holds more or less than it did: a
    list that loaded more rows, of which a screen shows the first."""
    part = observation.part
    return None if part is None else (part.elements[0], part.lines[0])


def _left(observation: Observation) -> Tuple[int, int]:
    """How many elements and how many lines of the text stand after the part that a screen shows."""
    part = observation.part
    assert part is not None
    lines = len(observation.body.split("\n")) if observation.body else 0
    return len(observation.elements) - part.elements[1], lines - part.lines[1]


def _another_part(shown: Observation, after: Observation) -> str:
    """Says which part of a state that is shown in parts is shown now, against the one that was shown.

    A key that brings the next part leaves the state as it was, with all its elements and all its
    text. So nothing else in the line would say that the key did anything.
    """
    before, now = shown.part, after.part
    assert before is not None and now is not None
    began, begins = (before.elements[0], before.lines[0]), (now.elements[0], now.lines[0])
    ends = (now.elements[1], now.lines[1])
    held = (len(after.elements), len(after.body.split("\n")) if after.body else 0)
    if ends == held:
        which = f"The last part of the {now.what}"
    elif begins == (0, 0):
        which = f"The first part of the {now.what}"
    elif begins == (before.elements[1], before.lines[1]):
        which = f"The next part of the {now.what}"
    elif ends == began:
        which = "The part before"
    else:
        which = f"{'A later' if begins > began else 'An earlier'} part of the {now.what}"
    return f"{which} is shown now. "


def what_changed(shown: Observation, after: Observation, target: Optional[Element], same_state: bool) -> str:
    """Says what the name of the state does not say: whether an action left the screen as it was, or changed it.

    A key that turns a page leaves the state as it was and changes what the screen holds. With
    nothing said about that, a real model took the key to have done nothing and pressed it again
    and again. And when it was told no more than that the screen changed, it looked at the screen
    again after every action, at one model call each. So the line says what changed: the first
    line of the text, or else a few of the elements. Nothing is added where the rest of the line
    says it already: for a new state, for a new message, or when only the element the action was
    aimed at holds something else. Of a state that is shown in parts, the line says which part is
    shown now, where that is another one than before.
    """
    if after.digest == shown.digest:
        return "The screen did not change. "
    if not same_state or after.messages != shown.messages:
        return ""
    if _begins(shown) is not None and _begins(after) not in (None, _begins(shown)):
        return _another_part(shown, after)
    if _begins(shown) is not None and _begins(after) is not None:
        if after.shown_at_once() == shown.shown_at_once() and _left(after) > _left(shown):
            # The part is the one that was shown, and holds what it held: a list loaded more at its end.
            assert after.part is not None
            return f"More of the {after.part.what} stands after this part now. "
    if _besides(after, target) == _besides(shown, target):
        return ""
    if after.title != shown.title:
        # Another page of the same state. A profile may know a whole site as one state, and then the name
        # of the state does not say that this is another page.
        title = (
            after.title
            if len(after.title) <= _FIRST_LINE
            else after.title[: _FIRST_LINE - 3].rstrip() + "..."
        )
        return f'The screen is now "{title}". '
    first = _first_line(after.body)
    if first and first != _first_line(shown.body):
        cut = first if len(first) <= _FIRST_LINE else first[: _FIRST_LINE - 3].rstrip() + "..."
        return f'The screen now says: "{cut}". '
    differences = _differences(shown, after)
    if differences:
        cut = differences if len(differences) <= _SAID else differences[: _SAID - 3].rstrip() + "..."
        return f"Changed: {cut}. "
    return "The screen changed. "


def fits(expected: str, observation: Observation, state: Optional[str], states: Sequence[str] = ()) -> bool:
    """Whether a screen shows what a plan said to expect: the name of its state, or words that it holds.

    ``states`` are the names of the states that are known. One of those names is taken as the
    name of a state and as nothing else: "order" is not met by a screen that only has the word
    in its title.
    """
    wanted = " ".join(expected.lower().split())
    if not wanted or (state is not None and wanted == state.lower()):
        return True
    if wanted in (name.lower() for name in states):
        return False
    held = [observation.title, observation.address, *observation.messages, observation.body]
    held += [text for element in observation.elements for text in (element.name, element.value)]
    return any(wanted in " ".join(text.lower().split()) for text in held)


def outcome_unknown_text(first: str) -> str:
    """What a chooser is told when the outcome of an action that changes something is not known.

    A real model that looked at the application afterwards saw the old state, and told the user that the change
    had failed while the application was still making it.
    """
    return (
        f"{first} The application may still be doing it, so what it shows after this does not settle it. Tell "
        "the user that it is not known, and that they should check the application. Do not say that it failed "
        "or that it was done. Before the next action that changes something, the user is asked to check it."
    )


def run_not_known(procedure: str, params: Mapping[str, Any], step: Optional[str]) -> str:
    """What is not known when a step of a procedure that changes something was never seen to end. The run is
    named with the values it was started with: those say what the person has to look for."""
    given = ", ".join(f"{name}={value}" for name, value in params.items())
    named = f"{procedure} ({given})" if given else procedure
    return f"it is not known whether {named} took effect: the result of its step {step} was never seen"


class Stepper:
    def __init__(
        self,
        *,
        sessions: SessionRegistry,
        journal: Journal,
        gate: Gate,
        profile: Profile,
        environment: Callable[[], Environment],
        clock: Callable[[], float] = time.time,
        new_id: Optional[Callable[[], str]] = None,
        recorder: Optional[Recorder] = None,
        settle_timeout: float = 5.0,
    ) -> None:
        self._sessions = sessions
        self._journal = journal
        self._gate = gate
        self._profile = profile
        self._make = environment
        self._clock = clock
        self._new_id = new_id or (lambda: uuid.uuid4().hex)
        self._rec: Recorder = recorder or NoRecorder()
        self._settle = settle_timeout
        self._specs: Optional[Dict[str, ActionSpec]] = None
        self._shown: Dict[SessionKey, Observation] = {}
        self._kept_aside: Dict[str, Action] = {}
        self._looked_back: Set[SessionKey] = set()
        # A change whose screen had not settled when it was last seen: (step, the action in a person's words).
        self._unseen: Dict[SessionKey, Tuple[str, str]] = {}
        # The sessions that are being opened ahead of the first call that needs them.
        self._opening: Dict[SessionKey, "asyncio.Task[None]"] = {}

    @property
    def specs(self) -> Dict[str, ActionSpec]:
        """The environment's kinds of action. Read once, from an environment that is never opened."""
        if self._specs is None:
            self._specs = {spec.name: spec for spec in self._make().actions()}
        return self._specs

    def environment_like(self) -> Environment:
        """An environment as the sessions get them, which is never opened: to ask what it can do."""
        return self._make()

    # ── Seeing ───────────────────────────────────────────────────────────────

    async def look(self, key: SessionKey, *, wait: float = 0.0) -> StepResult:
        """Open the session if there is none, wait up to ``wait`` seconds for the screen to settle, and show it."""
        if not self._sessions.enter(key):
            return StepResult(BUSY, "Not done: another action of this conversation is still in progress.")
        try:
            session = self._sessions.get(key)
            # A session that ended by any other way than one seen here held a change that never settled.
            first = self._never_seen(key) if session is None else ""
            try:
                if session is None:
                    observation = await self._opened(key)
                elif wait > 0:
                    with self._rec.span("environment", what="wait"):
                        observation = await session.environment.wait(timeout=min(wait, self._settle))
                else:
                    with self._rec.span("environment", what="observe"):
                        observation = await session.environment.observe()
            except Exception as exc:  # noqa: BLE001 - whatever stops the screen from being read, there is no session
                self._sessions.forget(key)
                self._shown.pop(key, None)
                if not isinstance(exc, NotTriedAgain):  # nothing was tried, so nothing failed
                    said = told(key.environment, "the screen could not be read", exc)
                    known = self._known(key)
                    if known is not None:
                        self._log(known, "failed", what="look", said=said)
                text = f"There is no session with the application: {type(exc).__name__}."
                text += first or self._never_seen(key)
                not_yet = self._sessions.not_tried(key)
                if not_yet:
                    # Told nothing else, a real model looked again and again until its steps ran out.
                    text += f" {not_yet} Tell the user that the application cannot be used now."
                return StepResult(SESSION_LOST, text)
            self._sessions.touch(key, observation)
            self._seen(key, observation)
            before = self._shown.get(key)
            changed = (
                before is None or before.digest != observation.digest or before.stable != observation.stable
            )
            self._shown[key] = observation
            state = self._profile.recognise(observation).state
            # "Nothing has changed" was the wording once. After a key that turned a page, a real
            # model read it as "the key did nothing".
            said = "Shown. " if changed else "Already shown. "
            return StepResult(
                LOOKED,
                said + where_it_stands(observation, state) + first,
                observation,
                state,
                changed=changed,
            )
        finally:
            self._sessions.leave(key)

    async def open(self, key: SessionKey) -> None:
        """Open the session of ``key`` if there is none, before anybody has chosen anything.

        For a host that knows the task needs the application: the first screen is then there when
        the chooser is first asked, and its first choice can be an action. What stops the session
        from opening is raised as it is, so that the host can read why.
        """
        observation = await self._open(key)
        if observation is not None:
            self._shown[key] = observation

    async def _open(self, key: SessionKey) -> Optional[Observation]:
        """The first screen of the session of ``key``, opened here. None when a session is there already."""
        if not self._sessions.enter(key):
            return None  # an action of this conversation is at work: the session is there, or on its way
        try:
            if self._sessions.get(key) is not None:
                return None
            self._never_seen(key)
            return await self._opened(key)
        finally:
            self._sessions.leave(key)

    def open_ahead(self, key: SessionKey) -> bool:
        """Start to open the session of ``key`` and come back at once. True while it is being opened.

        For a host that expects a conversation to need the application: the chooser's first call and
        the opening then take place at the same time, and whatever is called first waits for the
        session. The chooser is shown nothing here. Nothing is started when a session is open, when
        something of the conversation is at work, when opening one failed a moment ago and is not
        tried again yet, or when this is not called from a running loop.
        """
        if key in self._opening:
            return True
        if self._sessions.get(key) is not None or self._sessions.in_use(key) or self._sessions.not_tried(key):
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        opening = loop.create_task(self._open_for_nobody(key))
        self._opening[key] = opening
        opening.add_done_callback(lambda done: self._opened_ahead(key, done))
        return True

    def _opened_ahead(self, key: SessionKey, done: "asyncio.Task[None]") -> None:
        if self._opening.get(key) is done:
            del self._opening[key]

    async def _open_for_nobody(self, key: SessionKey) -> None:
        try:
            await self._open(key)
        except Exception as exc:  # noqa: BLE001 - nobody waits for this opening: whoever asks next is told
            said = told(key.environment, "the session could not be opened ahead", exc)
            known = self._known(key)
            if known is not None:
                self._log(known, "failed", what="open", said=said)

    async def opened_ahead(self, key: SessionKey) -> None:
        """Wait for an opening of ``key`` that was started ahead, when one is under way. What stopped it
        is not raised here: whoever asks for the session next is told that opening one failed."""
        opening = self._opening.get(key)
        if opening is not None:
            await asyncio.wait({opening})

    def stop_opening(self) -> List["asyncio.Task[None]"]:
        """End every opening that was started ahead, and return them. Each still gives back what it held,
        which is a close of what was open by then: whoever closes the sessions waits for it with theirs."""
        openings = list(self._opening.values())
        self._opening.clear()
        for opening in openings:
            opening.cancel()
        return openings

    async def _opened(self, key: SessionKey) -> Observation:
        with self._rec.span("environment", what="open"):
            session = await self._sessions.open(key, self._make)
        observation = session.observation
        assert observation is not None
        self._log(
            self._record(key),
            "opened",
            version=observation.version,
            digest=observation.digest,
            **_where(observation, self._profile.recognise(observation).state),
            **as_opened(session),
        )
        return observation

    def view(self, key: SessionKey) -> Optional[Tuple[Observation, Optional[str]]]:
        """The newest known screen and its state, for showing to the chooser. Showing it makes it the screen
        the next action is checked against. None when no session is open."""
        session = self._sessions.get(key)
        if session is None or session.observation is None:
            return None
        self._shown[key] = session.observation
        return session.observation, self._profile.recognise(session.observation).state

    async def picture(self, key: SessionKey) -> Optional[Picture]:
        """The screen of ``key`` as it is now, with an image of it, for a chooser that reads pictures.

        The environment reads the screen anew for it. That screen becomes the one the chooser was
        shown: the next action is checked against it, as against a screen that was shown in words.
        None when no session is open, when something of the conversation is at work, when the
        environment gives no pictures, or when the screen could not be read: a look then says which.
        """
        if not self._sessions.enter(key):
            return None
        try:
            session = self._sessions.get(key)
            take = getattr(session.environment, "picture", None) if session is not None else None
            if not callable(take):
                return None
            try:
                with self._rec.span("environment", what="picture"):
                    taken = await take()
            except Exception:  # noqa: BLE001 - a look finds out what is wrong with the session, and says it
                return None
            if taken is None:
                return None
            self._sessions.touch(key, taken.observation)
            self._seen(key, taken.observation)
            self._shown[key] = taken.observation
            return taken
        finally:
            self._sessions.leave(key)

    async def at(self, key: SessionKey, x: float, y: float) -> Optional[Element]:
        """The element at a point of the screen that the chooser was shown, as the environment draws the
        screen now. None when nothing that can be acted on is there, and when the environment cannot
        say: no action is taken on a guess."""
        if not self._sessions.enter(key):
            return None
        try:
            session, shown = self._sessions.get(key), self._shown.get(key)
            find = getattr(session.environment, "at", None) if session is not None else None
            if shown is None or not callable(find):
                return None
            try:
                found = await find(x, y)
            except Exception:  # noqa: BLE001 - see above: nothing is taken for found
                return None
            return shown.element(found) if isinstance(found, str) else None
        finally:
            self._sessions.leave(key)

    # ── Acting ───────────────────────────────────────────────────────────────

    async def act(self, key: SessionKey, name: str, args: Mapping[str, Any]) -> StepResult:
        """Take one action on the screen the chooser was shown last."""
        if not self._sessions.enter(key):
            return StepResult(BUSY, "Not done: another action of this conversation is still in progress.")
        try:
            return await self._take(key, Action(name=name, args=dict(args)))
        finally:
            self._sessions.leave(key)

    async def plan(
        self,
        key: SessionKey,
        steps: Sequence[Mapping[str, Any]],
        *,
        seconds: Optional[float] = None,
        ahead: bool = True,
    ) -> StepResult:
        """Take a few actions that the chooser planned in one go, in order, and stop at the first surprise.

        The chooser has seen the first screen only. So every step is held against the screen as it
        is when its turn comes: its element has to be there, once, by its role and its name; what
        the step before said to expect has to show; and an action that changes something asks as
        it does on its own. Nothing is taken on trust because it was planned. ``seconds`` is how
        long the plan may run before it gives the rest back.

        With ``ahead`` a step may be for a screen that a step before it leads to: its element is then
        named by its role and its name. Without it every step is for the screen the chooser was shown,
        and names its element by its id: the steps after one that leads to another screen are not taken.
        """
        if not self._sessions.enter(key):
            return StepResult(BUSY, "Not done: another action of this conversation is still in progress.")
        try:
            return await self._take_all(key, list(steps), seconds, ahead)
        finally:
            self._sessions.leave(key)

    async def _take_all(
        self, key: SessionKey, steps: List[Mapping[str, Any]], seconds: Optional[float], ahead: bool = True
    ) -> StepResult:
        first = self._shown.get(key)
        if self._sessions.get(key) is None or first is None:
            return StepResult(REFUSED, LOOK_FIRST)
        if not steps:
            return StepResult(REFUSED, "Not done: the plan has no steps.")
        if len(steps) > MOST_STEPS:
            return StepResult(
                REFUSED, f"Not done: a plan has at most {MOST_STEPS} steps, and this one has {len(steps)}."
            )
        deadline = None if seconds is None else time.monotonic() + seconds
        current, state = first, self._profile.recognise(first).state
        told: List[str] = []

        def stopped(number: int, words: str, why: str, result: Optional[StepResult] = None) -> StepResult:
            taken = (
                "No step was taken."
                if not told
                else f"{'Step 1 was' if len(told) == 1 else f'Steps 1 to {len(told)} were'} taken: {' '.join(told)}"
            )
            at = f"Stopped at step {number} of {len(steps)}{f', {words}' if words else ''}: {why}"
            text = f"{at}{'' if at.endswith('.') else '.'} {taken} " + where_it_stands(current, state)
            outcome = result.outcome if result is not None else REFUSED
            effect, request = (result.effect, result.request) if result is not None else (None, None)
            return StepResult(outcome, text, current, state, effect, request)

        for number, step in enumerate(steps, start=1):
            if deadline is not None and told and time.monotonic() >= deadline:
                return stopped(number, "", "there was no time left for it in this call. Plan the rest again")
            if current.ended:
                # The step before ended the session, or the plan was made on a last screen: whatever this
                # step names, it is not looked for on a screen that has nothing to act on.
                over = self._gone(key, self._record(key), ended=True)
                return stopped(number, "", over.text[len("Not done: ") :], over)
            action, words, why = self._planned(step, current, first, ahead)
            if action is None:
                return stopped(number, words, why)
            # The step is checked against the screen as it is now, which the chooser has not seen.
            self._shown[key] = current
            before = state
            result = await self._take(key, action)
            if not result.acted or result.observation is None:
                current = result.observation or self._shown.get(key) or current
                state = self._profile.recognise(current).state
                why = (
                    result.text[len("Not done: ") :] if result.text.startswith("Not done: ") else result.text
                )
                return stopped(
                    number, words, "it needs the user's approval" if result.request else why, result
                )
            current, state = result.observation, result.state
            told.append(f"{number}: {words}{f' ({state})' if state != before and state else ''}.")
            if not current.stable:
                return stopped(number + 1, "", "the screen had not settled after the step before")
            expected = step.get("expect") if ahead else None
            if isinstance(expected, str) and not fits(expected, current, state, self._profile.states):
                return stopped(
                    number + 1,
                    "",
                    f'step {number} was to lead to "{expected}", and the screen does not show it',
                )
        many = "1 step" if len(steps) == 1 else f"{len(steps)} steps"
        return StepResult(
            ACTED, f"Done: {many}. {' '.join(told)} " + where_it_stands(current, state), current, state
        )

    def _planned(
        self, step: Mapping[str, Any], current: Observation, first: Observation, ahead: bool = True
    ) -> Tuple[Optional[Action], str, str]:
        """One step of a plan as an action on the screen as it is now: the action, the words for it, and,
        when there is no action, why not."""
        name = str(step.get("action") or "")
        spec = self.specs.get(name)
        if spec is None:
            return None, name, f"there is no action {name!r}"
        args = {
            p.name: step[p.name]
            for p in spec.params
            if p.name != spec.target and step.get(p.name) is not None
        }
        # A screen that the profile knows as another state is another screen, whatever it is called and
        # wherever it is.
        recognise = self._profile.recognise
        same_place = (current.title, current.address) == (first.title, first.address)
        same_place = same_place and recognise(current).state == recognise(first).state
        # Without ``ahead`` the chooser may only plan for the screen it was shown.
        elsewhere = "choose the steps from here on on the screen that is shown now"
        if spec.target is None:
            if not ahead and not same_place:
                return None, name, f"a step before it led to another screen: {elsewhere}"
            return Action(name=name, args=args), name, ""
        given, role, called = step.get(spec.target), step.get("role"), step.get("name")
        if given:
            # An id is the chooser's word for what it saw. It holds while that very element is still there.
            was, now = first.element(str(given)), current.element(str(given))
            if was is None:
                return None, name, f"the screen you were shown has no element {given!r}"
            # Ids are numbered down the screen. Where elements came or went since, an id may name another
            # element of the same kind and name: it holds then only where no other element has them.
            alike = sum((e.role, e.name) == (was.role, was.name) for e in current.elements)
            moved = len(current.elements) != len(first.elements) and alike > 1
            if now is None or not same_place or (now.role, now.name) != (was.role, was.name) or moved:
                return (
                    None,
                    name,
                    (
                        f'{was.role} "{was.name}" was {given} on the screen you were shown, and this is another '
                        "screen: " + ("name the element by its role and its name" if ahead else elsewhere)
                    ),
                )
            target = now
        elif ahead and role and called:
            found = [e for e in current.elements if e.role == role and e.name == called]
            if not found:
                found = [
                    e for e in current.elements if e.role == role and e.name.lower() == str(called).lower()
                ]
            if not found:
                return (
                    None,
                    f'{name} on {role} "{called}"',
                    f'there is no {role} "{called}" on "{current.title}"',
                )
            if len(found) > 1:
                return (
                    None,
                    f'{name} on {role} "{called}"',
                    (
                        f'{len(found)} elements are {role} "{called}": take that step by itself, with the id of the '
                        "one you mean"
                    ),
                )
            target = found[0]
        else:
            return (
                None,
                name,
                f"{name} needs an element: its id"
                + (", or its role and its name" if ahead else " on the screen that is shown now"),
            )
        args[spec.target] = target.id
        return Action(name=name, args=args), f'{name} on {target.role} "{target.name}"', ""

    async def confirm(self, key: SessionKey, request: str, *, by: str) -> StepResult:
        """Take the action that was kept aside under ``request``, now that a person approved it.

        Only code that has seen the person's approval may call this. The action
        is taken only if the screen still shows what the request was made for.
        """
        if not self._sessions.enter(key):
            return StepResult(BUSY, "Not done: another action of this conversation is still in progress.")
        try:
            record = self._record(key)
            pending = record.pending
            if pending is None or pending.get("id") != request:
                return StepResult(REFUSED, f"Not done: no request {request} is waiting for approval.")
            record.pending = None
            action = self._kept_aside.pop(request, None)
            if action is None:
                self._journal.save(record)
                return StepResult(
                    REFUSED, "Not done: the request is no longer valid. Decide again from the screen."
                )
            grant = Grant(
                id=self._new_id(),
                scope="action",
                procedure="",
                params_digest=record.params_digest,
                environment=record.environment,
                effects=frozenset(Effect(e) for e in pending["effects"]),
                granted_by=by,
                step=pending["step"],
                observation_digest=pending["observation_digest"],
            )
            record.add_grant(grant)
            self._log(record, "approved", step=pending["step"], request=request, by=by, grant=grant.id)
            if self._told(record, pending):
                self._settled(
                    record, by=by, note=f"approved request {request}, which said first what was not known"
                )
            self._journal.save(record)
            return await self._take(key, action)
        finally:
            self._sessions.leave(key)

    def deny(self, key: SessionKey, request: str, *, by: str) -> bool:
        """Drop the action kept aside under ``request``. Returns False when no such request is waiting."""
        record = self._known(key)
        if record is None or record.pending is None or record.pending.get("id") != request:
            return False
        self._log(record, "denied", step=record.pending.get("step"), request=request, by=by)
        record.pending = None
        self._kept_aside.pop(request, None)
        self._journal.save(record)
        return True

    def pending(self, key: SessionKey) -> Optional[ApprovalRequest]:
        record = self._journal.load(steps_id(key))
        if record is None or record.pending is None:
            return None
        return ApprovalRequest(**{**record.pending, "effects": tuple(record.pending["effects"])})

    # ── What holds for the whole conversation, whichever way a step was taken ──

    def unknown(self, key: SessionKey) -> bool:
        """True while it is not known whether an action that changes something took effect in this conversation."""
        record = self._known(key)
        return record is not None and record.status == OUTCOME_UNKNOWN

    def unsettled(self, key: SessionKey) -> str:
        """What is not known in this conversation, in the words a person is told. Empty while nothing is."""
        return self._unsettled(self._known(key))

    def mark_unknown(self, key: SessionKey, why: str) -> None:
        """An action that was not taken here, a step of a procedure, left its outcome unknown.

        From now on every action that changes something asks a person first, by either way, and the
        person is told ``why`` first. Their approval settles it.
        """
        record = self._record(key, holding=False)
        if record.status == OUTCOME_UNKNOWN:
            return
        record.status, record.reason = OUTCOME_UNKNOWN, why
        self._log(record, "marked_unknown", why=why)
        self._journal.save(record)

    def settle(self, key: SessionKey, *, by: str, note: str = "") -> bool:
        """A person has checked the application after an unknown outcome. Changing actions are possible again."""
        record = self._known(key)
        if record is None or record.status != OUTCOME_UNKNOWN:
            return False
        self._settled(record, by=by, note=note)
        self._journal.save(record)
        return True

    def settle_by_approval(self, key: SessionKey, request: Mapping[str, Any], *, by: str) -> bool:
        """A person agreed to ``request``, which told them first what is not known: they checked the
        application. A request that was made before, or that told of something else, settles nothing."""
        record = self._known(key)
        if record is None or not self._told(record, request):
            return False
        self._settled(
            record, by=by, note=f"approved request {request.get('id')}, which said first what was not known"
        )
        self._journal.save(record)
        return True

    def record(self, key: SessionKey) -> Optional[RunRecord]:
        return self._journal.load(steps_id(key))

    def forget(self, key: SessionKey) -> None:
        """Drop what is remembered about a conversation whose session was closed. A change whose screen
        never settled is not known from now on. A session that was being opened ahead is not wanted."""
        opening = self._opening.pop(key, None)
        if opening is not None:
            opening.cancel()
        self._shown.pop(key, None)
        self._never_seen(key)

    def _seen(self, key: SessionKey, observation: Observation) -> None:
        """A settled screen shows what the change before it did. The journal is told as well: the next
        process reads there what this one keeps in memory. After an action the entry of its outcome says it."""
        if not observation.stable:
            return
        unseen = self._unseen.pop(key, None)
        record = self._journal.load(steps_id(key)) if unseen is not None else None
        if record is not None:
            self._log(record, "seen", step=unseen[0])

    def _never_seen(self, key: SessionKey) -> str:
        """The session of ``key`` is gone. A change whose screen had not settled was never seen to take
        effect or not: from now on it is not known. Returns what the chooser is told, empty when nothing is."""
        unseen = self._unseen.pop(key, None)
        if unseen is None:
            return ""
        step, what = unseen
        why = "the session was lost before the screen settled after the action"
        self._unknown(key, self._record(key, holding=False), step, True, why, what)
        return " " + outcome_unknown_text(f"It is not known whether {what} took effect. It was not repeated.")

    def noted(self, key: SessionKey, kind: str, **data: Any) -> None:
        """Write down something that happened in the conversation and was not an action taken here: a
        procedure that was started, say. The conversation's own run is the one place where all of it is found."""
        self._log(self._record(key, holding=False), kind, **data)

    def closed(self, key: SessionKey, why: str) -> None:
        """Note that the session of a conversation was closed from outside, and why."""
        record = self._known(key)
        if record is not None:
            self._log(record, "closed", why=why)

    # ── One action, from the check to the outcome ────────────────────────────

    async def _take(self, key: SessionKey, action: Action) -> StepResult:
        record = self._record(key)
        spec = self.specs.get(action.name)
        if spec is None:
            return StepResult(REFUSED, f"Not done: there is no action {action.name!r}.")
        session = self._sessions.get(key)
        shown = self._shown.get(key)
        if session is None or shown is None:
            return StepResult(REFUSED, LOOK_FIRST)
        if shown.ended:
            # The last screen of a session that the application ended. Nothing is held against it first:
            # it has nothing to act on, and whatever was chosen, the answer is that a new session is to be had.
            return self._gone(key, record, ended=True)
        session.done = None  # until this action is taken, the screen is not the one after it
        missing = [p.name for p in spec.params if p.required and action.args.get(p.name) is None]
        if missing:
            return StepResult(REFUSED, f"Not done: {action.name} needs {', '.join(missing)}.")
        target = None
        if spec.target is not None:
            target = shown.element(str(action.args.get(spec.target)))
            if target is None:
                return StepResult(
                    REFUSED,
                    f"Not done: the screen you were shown has no element {action.args.get(spec.target)!r}.",
                )

        state = self._profile.recognise(shown).state
        effect = self._profile.classify(action, spec, shown, state)
        unsettled = self._unsettled(record)

        step = signature(action)
        with self._rec.span("gate"):
            verdict = self._gate.decide(
                GateRequest(
                    action=action,
                    effect=effect,
                    state=state,
                    observation_digest=shown.digest,
                    procedure="",
                    params_digest=record.params_digest,
                    environment=record.environment,
                    step=step,
                    grants=tuple(record.grant_objects()),
                    now=self._clock(),
                    screen=shown,
                    unsettled=unsettled,
                    may_be=self._profile.may_be(action, spec, shown, state),
                )
            )
        if verdict.decision is Decision.BLOCK:
            self._log(record, "blocked", step=step, rule=verdict.rule, action=action.masked())
            return StepResult(
                BLOCKED,
                f"Not done and not allowed: {verdict.reason}. Do not try it again.",
                shown,
                state,
                effect,
            )
        if verdict.decision is Decision.ASK:
            first = unsettled if effect.changes_something else ""
            return self._ask(
                record, action, step, effect, shown, state, target.name if target else None, first
            )
        if verdict.rule == "action_grant":
            # An approval of one action is used up by the attempt, whether or not the action gets through.
            record.grants = [g for g in record.grants if not (g["scope"] == "action" and g["step"] == step)]
            self._journal.save(record)

        changes = effect.changes_something
        self._log(
            record,
            "intent",
            step=step,
            durable=changes,
            action=action.masked(),
            effect=effect.value,
            changes=changes,
            rule=verdict.rule,
            version=shown.version,
            digest=shown.digest,
            # Where the action was taken and what it was aimed at, in words that hold beyond this
            # version of the screen: a procedure can be drafted from them afterwards.
            target={"arg": spec.target, "role": target.role, "name": target.name} if target else None,
            **_where(shown, state),
        )
        # A procedure that waits in this conversation has to learn that it was not alone.
        self._sessions.acted(key, CHOOSER)
        try:
            with self._rec.span("environment", what=action.name):
                after = await session.environment.act(action, expected_version=shown.version)
        except StaleObservation:
            self._log(record, "refused", step=step, why="stale")
            await self._refresh(key)
            return StepResult(
                STALE,
                "Not done: the screen changed before the action could be taken. Nothing was sent. "
                "The screen as it is now is shown.",
                effect=effect,
            )
        except InvalidAction as exc:
            self._log(record, "refused", step=step, why="invalid", detail=str(exc))
            return StepResult(REFUSED, f"Not done: {exc}.", shown, state, effect)
        except Refused as gone:
            return self._gone(key, record, ended=isinstance(gone, SessionEnded), step=step, effect=effect)
        except asyncio.CancelledError:
            what = f'{self._words(action, target.name if target else None)} on "{shown.title}"'
            self._unknown(key, record, step, changes, "the call was cancelled during the action", what)
            raise
        except Exception as exc:  # noqa: BLE001 - any other failure leaves the outcome of the action unknown
            said = told(key.environment, "the action failed", exc)
            what = f'{self._words(action, target.name if target else None)} on "{shown.title}"'
            self._unknown(
                key, record, step, changes, f"the action failed with {type(exc).__name__}", what, said=said
            )
            await self._refresh(key)
            if changes:
                taken = "It is not known whether the action took effect. It was not repeated."
                return StepResult(OUTCOME_UNKNOWN, outcome_unknown_text(taken), effect=effect)
            return StepResult(
                CUT_SHORT,
                "The action was cut short and may not have been taken." + LOOK_BEFORE_DECIDING,
                effect=effect,
            )

        now = self._profile.recognise(after).state
        self._log(
            record,
            "observed",
            step=step,
            durable=changes,
            version=after.version,
            digest=after.digest,
            stable=after.stable,
            messages=[message[:_SAID] for message in after.messages],
            **_where(after, now),
        )
        self._sessions.touch(key, after)
        if changes and not after.stable:
            self._unseen[key] = (
                step,
                f'{self._words(action, target.name if target else None)} on "{shown.title}"',
            )
        elif after.stable:
            self._unseen.pop(key, None)
        record.actions += 1
        self._journal.save(record)
        aimed = f' on {target.role} "{target.name}"' if target is not None else ""
        session.done = f"{action.name}{aimed}"
        change = what_changed(shown, after, target, same_state=now == state)
        return StepResult(
            ACTED,
            f"Done: {action.name}{aimed}. {change}" + where_it_stands(after, now),
            after,
            now,
            effect,
        )

    def _gone(
        self,
        key: SessionKey,
        record: RunRecord,
        *,
        ended: bool,
        step: Optional[str] = None,
        effect: Optional[Effect] = None,
    ) -> StepResult:
        """There is no session to send an action to. With ``ended`` the application ended it by itself, as
        a program does that was left: nothing was lost, and the chooser may have asked for just that.
        Either way nothing was sent, the session is forgotten, and a new one is to be had."""
        self._log(record, "refused", step=step, why="ended" if ended else "closed")
        self._sessions.forget(key)
        self._shown.pop(key, None)
        first = ENDED if ended else "Not done: the session with the application was lost. Nothing was sent."
        return StepResult(SESSION_LOST, first + LOOK_TO_OPEN + self._never_seen(key), effect=effect)

    def _ask(
        self,
        record: RunRecord,
        action: Action,
        step: str,
        effect: Effect,
        shown: Observation,
        state: Optional[str],
        target: Optional[str],
        unsettled: str = "",
    ) -> StepResult:
        """Keep the action aside and say what a person has to agree to: first what is not known, if
        something is."""
        where = state or "a state that is not recognised"
        holds = what_the_screen_holds(shown)
        summary = (
            f'{check_first(unsettled) if unsettled else ""}On "{shown.title}" ({where}): '
            f"{self._words(action, target)}. {holds + ' ' if holds else ''}"
            f"It may {describe_effects((effect.value,))}."
        )
        if record.pending is not None:
            self._kept_aside.pop(record.pending.get("id", ""), None)
        # An approval that was given for this action on another screen is of no use any more.
        record.grants = [g for g in record.grants if not (g["scope"] == "action" and g["step"] == step)]
        request = ApprovalRequest(
            id=self._new_id(),
            run=record.run,
            scope="action",
            procedure="",
            params={},
            environment=record.environment,
            effects=(effect.value,),
            summary=summary,
            step=step,
            action=action.masked(),
            target=target,
            state=state,
            observation_digest=shown.digest,
            settles=unsettled,
        )
        record.pending = asdict(request)
        self._kept_aside[request.id] = action
        self._log(
            record,
            "approval_requested",
            step=step,
            request=request.id,
            scope="action",
            summary=summary,
            effects=[effect.value],
        )
        self._journal.save(record)
        return StepResult(
            APPROVAL_NEEDED,
            f"Not done: this needs the user's approval. Request {request.id}: {summary}",
            shown,
            state,
            effect,
            request,
        )

    # ── Bookkeeping ──────────────────────────────────────────────────────────

    def _record(self, key: SessionKey, *, holding: bool = True) -> RunRecord:
        """The conversation's record, made when there is none. ``holding`` is False for a caller that
        has not marked the conversation as in use."""
        self._look_back_once(key, holding=holding)
        record = self._journal.load(steps_id(key))
        if record is None:
            record = RunRecord(
                run=self._new_id(),
                conversation=steps_id(key),
                environment=key.environment,
                procedure="",
                procedure_digest="",
                params={},
                params_digest=params_digest({}),
                started_at=self._clock(),
            )
            self._journal.save(record)
        return record

    def _known(self, key: SessionKey) -> Optional[RunRecord]:
        """The conversation's record if it has one. Nothing is made for a conversation nobody has used."""
        self._look_back_once(key, holding=False)
        return self._journal.load(steps_id(key))

    def _look_back_once(self, key: SessionKey, *, holding: bool) -> None:
        """Once per conversation in a process: find an action that an earlier process never closed.

        A process that stops between the intent and the outcome of an action leaves nobody to say
        so. The journal still shows it. When that action changes something, the conversation is
        left with its outcome unknown, whichever way the action was taken: by a model, here, or by
        a step of a procedure. So is a conversation whose last change here had a screen that had
        not settled, and that no settled screen was seen after: its session ended with the process.
        """
        if key in self._looked_back or (not holding and self._sessions.in_use(key)):
            return
        # Noted before anything is read: making the record below comes back here.
        self._looked_back.add(key)
        try:
            self._look_back(key, holding=holding)
        except BaseException:
            # What was found is not saved, and every later call reads the record: the next one looks again.
            self._looked_back.discard(key)
            raise

    def _look_back(self, key: SessionKey, *, holding: bool) -> None:
        record = self._journal.load(steps_id(key))
        why = ""
        if record is not None:
            entries = self._journal.entries(record.run)
            left = unfinished_intent(entries)
            if left is not None:
                changes = bool(left.data.get("changes"))
                cause = "the process stopped during the action"
                self._log(record, "unknown", step=left.step, why=cause, changes=changes)
                if changes:
                    why = "it is not known whether an action that changes data took effect"
            if not why and record.status != OUTCOME_UNKNOWN:
                # Also where the action that was cut short changes nothing: a change before it may wait.
                # The entry of an unknown outcome closes its intent, and the record is saved after it.
                # Where that save was lost, the entry is there, no person has settled it since, and
                # the record does not say so.
                settled = max((at for at, entry in enumerate(entries) if entry.kind == "settled"), default=-1)
                since = entries[settled + 1 :]
                # A change whose screen had not settled is in memory while its session lives. With no
                # note of it here, the process that took it is gone, and its session with it.
                unseen = None if key in self._unseen else unseen_change(since)
                if unseen is not None:
                    cause = "the process stopped before the screen settled after the action"
                    self._log(record, "unknown", step=unseen.step, why=cause, changes=True)
                if unseen is not None or unknown_change(since) is not None:
                    why = "it is not known whether an action that changes data took effect"
        run = self._journal.load(conversation_id(key))
        if run is not None and run.status == "running":
            entries = self._journal.entries(run.run)
            # No run goes on after the entry of a change's unknown outcome: one that is still under
            # way with such an entry missed the save that ends it.
            left = unfinished_intent(entries) or unknown_change(entries)
            if left is not None and left.data.get("changes"):
                why = run_not_known(run.procedure, run.params, left.step)
        if not why:
            return
        if record is None:
            record = self._record(key, holding=holding)
        record.status, record.reason = OUTCOME_UNKNOWN, why
        self._journal.save(record)

    def _log(
        self, record: RunRecord, kind: str, *, step: Optional[str] = None, durable: bool = False, **data: Any
    ) -> None:
        self._journal.append(record.run, kind, at=self._clock(), step=step, durable=durable, **data)

    def _unknown(
        self,
        key: SessionKey,
        record: RunRecord,
        step: str,
        changes: bool,
        why: str,
        what: str,
        said: str = "",
    ) -> None:
        """``what`` is the action in the words a person is told. ``said`` is what the environment raised:
        kept for whoever looks into it, told to nobody else."""
        more = {"said": said} if said else {}
        try:
            self._log(record, "unknown", step=step, durable=changes, why=why, changes=changes, **more)
            if changes:
                record.status = OUTCOME_UNKNOWN
                record.reason = f"it is not known whether {what} took effect"
                self._journal.save(record)
        except Exception:
            # Every later call reads the record, and it does not say so now. The next call of the
            # conversation looks back once more: it finds the entry, or the intent that the entry
            # would have closed, or the change whose screen was never seen settled.
            self._looked_back.discard(key)
            raise

    def _words(self, action: Action, target: Optional[str]) -> str:
        """An action in a few words, as a person is shown it: its name, what it is aimed at, and its values."""
        spec = self.specs[action.name]
        values = ", ".join(f"{k}={_shown_value(v)}" for k, v in action.args.items() if k != spec.target)
        aimed = f' on "{target}"' if target else ""
        return f"{action.name}{aimed}{f' with {values}' if values else ''}"

    @staticmethod
    def _unsettled(record: Optional[RunRecord]) -> str:
        if record is None or record.status != OUTCOME_UNKNOWN:
            return ""
        return record.reason or "it is not known whether an earlier action that changes data took effect"

    def _told(self, record: RunRecord, request: Mapping[str, Any]) -> bool:
        """True when ``request`` told its person what is not known in the conversation now."""
        unsettled = self._unsettled(record)
        return bool(unsettled) and request.get("settles") == unsettled

    def _settled(self, record: RunRecord, *, by: str, note: str) -> None:
        record.status, record.reason = "running", ""
        self._log(record, "settled", by=by, note=note)

    async def _refresh(self, key: SessionKey) -> None:
        """Read the screen again after something went wrong. A session that cannot be read is dropped."""
        session = self._sessions.get(key)
        if session is None:
            return
        try:
            self._sessions.touch(key, await session.environment.observe())
        except Exception:  # noqa: BLE001 - see look()
            self._sessions.forget(key)
            self._shown.pop(key, None)
            self._never_seen(key)
