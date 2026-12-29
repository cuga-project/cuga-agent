"""A profile: what is known about one application.

A profile is data. It names the states of the application that code may rely
on, each by a signature, and it says what an action does in a given state.
Code takes a step only in a state that exactly one signature recognises.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Annotated, Any, FrozenSet, List, Mapping, Optional, Tuple

from pydantic import BaseModel, BeforeValidator, ConfigDict, model_serializer, model_validator

from .environment import HIDDEN
from .model import Action, ActionSpec, Effect, Element, Observation


class TextMatch(BaseModel):
    """A condition on a piece of text. Exactly one of the three is set.

    ``pattern`` is a regular expression that has to match the whole text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    equals: Optional[str] = None
    contains: Optional[str] = None
    pattern: Optional[str] = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "TextMatch":
        given = [v for v in (self.equals, self.contains, self.pattern) if v is not None]
        if len(given) != 1:
            raise ValueError("give exactly one of: equals, contains, pattern")
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regular expression: {exc}") from exc
        return self

    def matches(self, text: str) -> bool:
        if self.equals is not None:
            return text == self.equals
        if self.contains is not None:
            return self.contains in text
        return re.fullmatch(self.pattern or "", text) is not None


def _text(value: Any) -> Any:
    """In data, a plain string means "equals this string"."""
    return {"equals": value} if isinstance(value, str) else value


Text = Annotated[TextMatch, BeforeValidator(_text)]


class LocatorError(Exception):
    """A locator did not pick exactly one element."""

    def __init__(self, locator: "Locator", found: int) -> None:
        what = "no element" if found == 0 else f"{found} elements"
        super().__init__(f"{locator.describe()} matches {what}")
        self.locator = locator
        self.found = found


class Locator(BaseModel):
    """Picks an element by what it is, not by its id: ids change with every version.

    By its role, by its name, and by what it holds (``value``): two rows of a list are told apart by
    what stands in them, and so are two prompts of a program on a terminal, where the place of the
    cursor is called the same at every prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Optional[str] = None
    name: Optional[Text] = None
    value: Optional[Text] = None

    @model_validator(mode="after")
    def _something(self) -> "Locator":
        if self.role is None and self.name is None and self.value is None:
            raise ValueError("a locator needs a role, a name, or what the element holds")
        return self

    @model_serializer(mode="wrap")
    def _written_as_before(self, write: Any) -> Any:
        """A locator that says nothing of what its element holds is written as it was before a locator could.

        The digest of a procedure is taken of what its definition is written as, and a run that paused
        goes on only while that digest is the one it paused with. A part that a newer version adds, and
        that a definition does not use, must not turn every paused run into one whose procedure changed.
        """
        written = write(self)
        if self.value is None:
            written.pop("value", None)
        return written

    def picks(self, element: Element) -> bool:
        return (
            (self.role is None or element.role == self.role)
            and (self.name is None or self.name.matches(element.name))
            and (self.value is None or self.value.matches(element.value))
        )

    def find(self, observation: Observation) -> List[Element]:
        return [e for e in observation.elements if self.picks(e)]

    def resolve(self, observation: Observation) -> Element:
        found = self.find(observation)
        if len(found) != 1:
            raise LocatorError(self, len(found))
        return found[0]

    def describe(self) -> str:
        def said(text: Optional[TextMatch]) -> Optional[str]:
            return text.equals or text.contains or text.pattern if text else None

        name, held = said(self.name), said(self.value)
        parts = [p for p in (self.role, f'"{name}"' if name is not None else None) if p]
        if held is not None:
            parts.append(f'that holds "{held}"')
        return " ".join(parts)


class Signature(BaseModel):
    """The conditions that make an observation "this state". All of them have to hold."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    title: Optional[Text] = None
    address: Optional[Text] = None
    has: Tuple[Locator, ...] = ()
    lacks: Tuple[Locator, ...] = ()
    message: Optional[Text] = None

    @model_validator(mode="after")
    def _some_condition(self) -> "Signature":
        if not (self.title or self.address or self.has or self.lacks or self.message):
            raise ValueError(f"signature of state {self.state!r} has no condition")
        return self

    def matches(self, observation: Observation) -> bool:
        if self.title is not None and not self.title.matches(observation.title):
            return False
        if self.address is not None and not self.address.matches(observation.address):
            return False
        if any(not locator.find(observation) for locator in self.has):
            return False
        if any(locator.find(observation) for locator in self.lacks):
            return False
        if self.message is not None and not any(self.message.matches(m) for m in observation.messages):
            return False
        return True


# How hard an effect is to undo, for when one of several has to be chosen.
_SEVERITY = {Effect.READ: 0, Effect.NAVIGATE: 1, Effect.WRITE: 2, Effect.LEAVE: 3, Effect.DESTRUCTIVE: 4}


class EffectRule(BaseModel):
    """What one action does in one state. ``where`` puts conditions on the action's arguments."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    action: str
    where: Mapping[str, Text] = {}
    target: Optional[Locator] = None
    effect: Effect

    def applies(self, action: Action, target: Optional[Element], state: str) -> bool:
        if state != self.state or action.name != self.action:
            return False
        for argument, condition in self.where.items():
            value = action.args.get(argument)
            if not isinstance(value, str) or not condition.matches(value):
                return False
        if self.target is not None and (target is None or not self.target.picks(target)):
            return False
        return True


class Mask(BaseModel):
    """What of a screen nobody but the application is shown. Exactly one of the two is set.

    ``element`` picks elements, and their values are hidden. ``text`` is a regular expression, and
    whatever it matches is hidden wherever it stands: in a name, a value, an option, a message or
    the text of the screen. With ``state`` the mask holds in that state, and on a screen that is
    not recognised: nobody knows what such a screen shows.

    The title and the address are never changed: the states are recognised by them. A signature or
    a locator must not rest on something that a mask hides.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: Optional[str] = None
    element: Optional[Locator] = None
    text: Optional[str] = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "Mask":
        if (self.element is None) == (self.text is None):
            raise ValueError("give exactly one of: element, text")
        if self.text is not None:
            try:
                everything = re.compile(self.text).fullmatch("") is not None
            except re.error as exc:
                raise ValueError(f"text is not a valid regular expression: {exc}") from exc
            if everything:
                raise ValueError("text matches the empty text, and so every place on a screen")
        return self

    def holds(self, state: Optional[str]) -> bool:
        return self.state is None or state is None or self.state == state


@dataclass(frozen=True, slots=True)
class Recognition:
    """The result of matching an observation against a profile.

    ``state`` is set only when exactly one signature matched. ``candidates``
    lists every signature that matched, so "none" and "several" can be told
    apart when a step is handed back.
    """

    state: Optional[str]
    candidates: Tuple[str, ...]


class Profile(BaseModel):
    """What is known about one application: its states and what actions do in them."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: str
    signatures: Tuple[Signature, ...]
    effects: Tuple[EffectRule, ...] = ()
    masks: Tuple[Mask, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> "Profile":
        names = [s.state for s in self.signatures]
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:
            raise ValueError(f"states with more than one signature: {', '.join(repeated)}")
        unknown = sorted({r.state for r in self.effects} - set(names))
        if unknown:
            raise ValueError(f"effect rules name states that have no signature: {', '.join(unknown)}")
        unknown = sorted({m.state for m in self.masks if m.state is not None} - set(names))
        if unknown:
            raise ValueError(f"masks name states that have no signature: {', '.join(unknown)}")
        return self

    @property
    def states(self) -> Tuple[str, ...]:
        return tuple(s.state for s in self.signatures)

    def masked(self, observation: Observation) -> Observation:
        """``observation`` with what the masks name taken out of it. Its version and its digest stay: an
        action still names the screen it was decided on, and two screens that differ are still two."""
        if not self.masks:
            return observation
        state = self.recognise(observation).state
        held = [mask for mask in self.masks if mask.holds(state)]
        patterns = [re.compile(mask.text) for mask in held if mask.text is not None]
        picked = {e.id for mask in held if mask.element is not None for e in mask.element.find(observation)}

        def hidden(text: str) -> str:
            for pattern in patterns:
                text = pattern.sub(HIDDEN, text)
            return text

        elements = tuple(
            replace(
                element,
                name=hidden(element.name),
                value=HIDDEN if element.id in picked and element.value else hidden(element.value),
                options=tuple(hidden(option) for option in element.options),
            )
            for element in observation.elements
        )
        return replace(
            observation,
            elements=elements,
            messages=tuple(hidden(message) for message in observation.messages),
            body=hidden(observation.body),
            # A line that changes by itself is a line of the text, told a second time: masked as the text is.
            changing=tuple(hidden(line) for line in observation.changing),
        )

    def hidden_in(self, text: str) -> str:
        """``text`` with what any mask's pattern matches taken out, whatever the state. For words that come
        from a screen without being one, such as why an environment refused an action."""
        for mask in self.masks:
            if mask.text is not None:
                text = re.sub(mask.text, HIDDEN, text)
        return text

    def recognise(self, observation: Observation) -> Recognition:
        matched = tuple(s.state for s in self.signatures if s.matches(observation))
        return Recognition(state=matched[0] if len(matched) == 1 else None, candidates=matched)

    def classify(
        self, action: Action, spec: ActionSpec, observation: Observation, state: Optional[str]
    ) -> Effect:
        """The effect class of ``action`` on ``observation``.

        In a known state the first rule that applies decides, and without one
        the action's own default does. In an unknown state no rule is known to
        apply, so every rule that could is counted: those of the states the
        screen might be in, or of every state when it matched none. The most
        severe of them decides, and the action's own default counts as a write
        at least: what destroys on a screen that is recognised destroys on one
        that is not.
        """
        return max(self.may_be(action, spec, observation, state), key=_SEVERITY.__getitem__)

    def may_be(
        self, action: Action, spec: ActionSpec, observation: Observation, state: Optional[str]
    ) -> FrozenSet[Effect]:
        """Every class that ``action`` may have on ``observation``: one in a known state, and in an
        unknown one the class of every rule that could apply, with the action's own default.

        ``classify`` gives the most severe of them. A hard rule of a deployment is held against each:
        the most severe may be allowed where another one is forbidden.
        """
        target_id = action.args.get(spec.target) if spec.target else None
        target = observation.element(target_id) if isinstance(target_id, str) else None
        if state is None:
            candidates = set(self.recognise(observation).candidates)
            found = {spec.effect_of(action, target).at_least_write()}
            for rule in self.effects:
                if (not candidates or rule.state in candidates) and rule.applies(action, target, rule.state):
                    found.add(rule.effect)
            return frozenset(found)
        for rule in self.effects:
            if rule.applies(action, target, state):
                return frozenset({rule.effect})
        return frozenset({spec.effect_of(action, target)})
