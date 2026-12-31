"""What an environment shows and what can be done to it.

These are the values that pass between an environment and the runtime on every
step, so they are plain frozen dataclasses with no validation of their own. The
environment that builds them is responsible for what they hold.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple


class Effect(str, Enum):
    """What an action does to the application. Every action has exactly one class."""

    READ = "read"  # changes nothing in the application
    NAVIGATE = "navigate"  # moves to another place and changes no data
    WRITE = "write"  # changes data
    DESTRUCTIVE = "destructive"  # changes data in a way that is hard to undo
    LEAVE = "leave"  # acts outside the targets the environment is allowed to use

    @property
    def changes_something(self) -> bool:
        return self in (Effect.WRITE, Effect.DESTRUCTIVE, Effect.LEAVE)

    def at_least_write(self) -> "Effect":
        """The class to assume in a state nobody recognised: a read stays a read, the rest count as a write."""
        if self is Effect.READ or self.changes_something:
            return self
        return Effect.WRITE


@dataclass(frozen=True, slots=True)
class Secret:
    """A value the environment fills in by its name. The value never reaches a model, the journal or a trace."""

    name: str


@dataclass(frozen=True, slots=True)
class Element:
    """One thing on the screen that can be read or acted on. ``id`` is valid for one observation version only:
    an action names the version it was chosen on. An environment may keep the id of an element from one
    version to the next, as the web does.

    ``options`` is what a choice offers, by the text each option shows.
    """

    id: str
    role: str
    name: str
    value: str = ""
    editable: bool = False
    options: Tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Part:
    """The part of a screen that is shown at once, where the screen holds more than can be shown.

    A screen has a limit, and an application may hold more than that: a page with five hundred
    links, a list of three hundred rows. An environment that shows such a state part by part names
    the part here. The observation still holds all of it, so that code finds every element and
    every line wherever the part stands.

    ``elements`` and ``lines`` bound the part: each is the start and the end of a slice, of the
    elements and of the lines of the text. ``what`` is what the environment calls such a state,
    and ``moves`` says, in its own words, what brings the other parts.
    """

    elements: Tuple[int, int]
    lines: Tuple[int, int]
    what: str = "screen"
    moves: str = ""


@dataclass(frozen=True, slots=True)
class Observation:
    """The state of the application at one moment.

    ``version`` rises by one whenever the content changes, whoever caused the
    change. ``digest`` identifies the content: two observations with the same
    digest show the same thing. ``stable`` is False when the environment stopped
    waiting before the application had settled.

    ``changing`` holds the lines of the text in which the application writes
    something anew again and again by itself, as a clock does. They are read as
    they were at this moment. A reading that differs from the one before only
    in such lines is the same screen, with the same version and digest.

    ``ended`` says that the application ended the session by itself, as a
    program on a terminal does when it is left, and that this is the last it
    showed. Such a screen is settled, and nothing on it can be typed into:
    nothing can be sent to it any more. It is read as every other screen is,
    and a message of it says that the session ended, in the words of its kind.

    ``part`` is set where the state holds more than a screen shows and the
    environment shows it part by part. Another part of the same state is
    another screen, with another version and digest.
    """

    version: int
    digest: str
    stable: bool
    title: str
    address: str
    elements: Tuple[Element, ...]
    messages: Tuple[str, ...]
    body: str = ""
    changing: Tuple[str, ...] = ()
    ended: bool = False
    part: Optional[Part] = None

    def shown_at_once(self) -> Tuple[Tuple[Element, ...], Tuple[str, ...]]:
        """The elements and the lines of the text that a screen shows at once: those of the part, where
        the state is shown in parts, and else all of them."""
        lines = tuple(self.body.split("\n")) if self.body else ()
        if self.part is None:
            return self.elements, lines
        (first, last), (begins, ends) = self.part.elements, self.part.lines
        return self.elements[first:last], lines[begins:ends]

    def element(self, element_id: str) -> Optional[Element]:
        # A screen shows an id between square brackets, and a model gives it back that way now and then.
        wanted = element_id.strip().removeprefix("[").removesuffix("]").strip()
        for element in self.elements:
            if element.id == wanted:
                return element
        return None


def content_digest(
    title: str,
    address: str,
    elements: Sequence[Element],
    messages: Sequence[str],
    body: str = "",
    part: Optional[Part] = None,
) -> str:
    """A digest of what is shown. Element ids are left out: they name the elements, and are not content.
    Which part of a state is shown is content: another part is another screen."""
    content = {
        "title": title,
        "address": address,
        # What a choice offers is part of what is shown. Elements without options count as before.
        "elements": [
            [e.role, e.name, e.value, e.editable, *([list(e.options)] if e.options else [])] for e in elements
        ],
        "messages": list(messages),
        "body": body,
    }
    if part is not None:
        # A state that is shown whole counts as before.
        content["part"] = [list(part.elements), list(part.lines)]
    encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def make_observation(
    *,
    version: int,
    stable: bool,
    title: str,
    address: str,
    elements: Sequence[Element],
    messages: Sequence[str] = (),
    body: str = "",
    changing: Sequence[str] = (),
    digest: Optional[str] = None,
    ended: bool = False,
    part: Optional[Part] = None,
) -> Observation:
    """Build an observation and compute its digest. Element ids must be unique.

    ``changing`` are the lines of ``body`` that hold something the application writes anew by itself.
    ``digest`` is given by an environment for a reading that is still the screen of an earlier one, whose
    digest it keeps: one that differs from it only in such lines. ``ended`` marks the last screen of a
    session that the application ended by itself: it has to be settled, with nothing on it to type into.
    ``part`` names the part that is shown at once, of a state that is shown in parts: it has to lie
    within what the state holds."""
    ids = [e.id for e in elements]
    if len(set(ids)) != len(ids):
        raise ValueError("element ids must be unique within one observation")
    if ended and not (stable and not any(e.editable for e in elements)):
        raise ValueError("the last screen of a session that ended is settled, with nothing to type into")
    if part is not None:
        held = (len(elements), len(body.split("\n")) if body else 0)
        for (first, last), most in zip((part.elements, part.lines), held):
            if not 0 <= first <= last <= most:
                raise ValueError("a part names elements and lines that the state holds")
    return Observation(
        version=version,
        digest=digest
        if digest is not None
        else content_digest(title, address, elements, messages, body, part),
        stable=stable,
        title=title,
        address=address,
        elements=tuple(elements),
        messages=tuple(messages),
        body=body,
        changing=tuple(changing),
        ended=ended,
        part=part,
    )


@dataclass(frozen=True, slots=True)
class ParamSpec:
    name: str
    description: str
    type: str = "string"
    required: bool = True


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """One kind of action an environment offers.

    ``effect`` is the class to assume when no profile rule says otherwise.
    ``target`` names the parameter that holds an element id, if the action is
    aimed at an element.

    ``by_value`` gives the class for one value of one argument, as
    ``(argument, value, class)``, where the value says more than the action's
    name does: the key that turns a page changes nothing, and the key that
    sends a form does.

    ``by_target`` gives the class for one kind of target, as ``(role, name,
    class)``, where what the action is aimed at says more than its name does:
    a click on the answer that declines a question changes nothing. An empty
    name stands for every element of the role.
    """

    name: str
    description: str
    params: Tuple[ParamSpec, ...]
    effect: Effect
    target: Optional[str] = None
    by_value: Tuple[Tuple[str, str, Effect], ...] = ()
    by_target: Tuple[Tuple[str, str, Effect], ...] = ()

    def effect_of(self, action: "Action", target: Optional[Element] = None) -> Effect:
        """The class to assume for ``action`` when no profile rule says otherwise. ``target`` is the
        element it is aimed at, when it is aimed at one."""
        for argument, value, effect in self.by_value:
            if action.args.get(argument) == value:
                return effect
        if target is not None:
            for role, name, effect in self.by_target:
                if target.role == role and name in ("", target.name):
                    return effect
        return self.effect


@dataclass(frozen=True, slots=True)
class Action:
    """One action to take: the name of an ``ActionSpec`` and its arguments."""

    name: str
    args: Mapping[str, Any] = field(default_factory=dict)

    def masked(self) -> Dict[str, Any]:
        """The action as it may be written down: a secret appears by its name, never by its value."""
        shown = {k: {"secret": v.name} if isinstance(v, Secret) else v for k, v in self.args.items()}
        return {"name": self.name, "args": shown}
