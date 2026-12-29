"""What differs from one model made for computer use to the next.

Such a model is sent pictures of a screen and answers with one action of its own at a position in the
picture. The models of this kind agree in that shape and differ in the words: what they are told at
the start, how a picture and what came of the last action are put to them, and how their answer is
written. A *dialect* holds what differs, for one family of models. Everything else is shared, and
stands in ``translator``: the picture, the element at a position, the tool call, the approval.

A dialect turns two ways:

- ``request`` makes what the model is sent out of what it was shown and what it said so far;
- ``read`` makes one ``Chosen`` out of what the model answered: an action in no model's own words.

What a model is sent is plain data: chat messages as every model service takes them, each with a
``role`` and its ``content``, and a picture as a part of the content. So a dialect needs no model
library, and none is loaded here.

A dialect is named in a site's file, ``picture_model: fara``, or given in code as an object. A
separate package adds one by naming it among its entry points, in the group
``cuga.computer_use.picture_models``. None is loaded until it is asked for.
"""

from __future__ import annotations

import importlib
import importlib.metadata
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

GROUP = "cuga.computer_use.picture_models"

# The kinds of action that a model of this kind chooses.
CLICK = "click"  # at a position of the picture
TYPE = "type"  # a text, into whatever holds the cursor
KEYS = "keys"  # keys of the keyboard, by the names the environments use: enter, escape, page_down
SCROLL = "scroll"  # the page: ``amount`` above zero is down, below zero is up
BACK = "back"  # to the page before
WAIT = "wait"  # ``amount`` seconds
DONE = "done"  # the task is at its end: ``text`` is the answer for the user
ASK = "ask"  # the user: ``text`` is the question
KEPT = "kept"  # the model noted something for itself: nothing is to be done
READ = "read"  # the page as text, to answer ``text``, a question of the model's own
OTHER = "other"  # an action that no environment here has: ``text`` says what to do in its place


@dataclass(frozen=True, slots=True)
class Chosen:
    """One action as a model chose it, in no model's own words.

    ``x`` and ``y`` are a position in the picture that the model was sent last, in the pixels of that
    picture. ``name`` is what the model itself calls the action, for telling it that there is none
    such. ``selects`` marks a click that was meant to mark what stands there, as a double click is.
    ``said`` is what the model said beside the action, in plain words: its thought, without what it
    reasoned to itself before.
    """

    kind: str
    x: Optional[float] = None
    y: Optional[float] = None
    text: str = ""
    keys: Tuple[str, ...] = ()
    amount: float = 0.0
    name: str = ""
    selects: bool = False
    said: str = ""


@dataclass(frozen=True, slots=True)
class Shown:
    """What the model was sent at one moment: the screen, and the words that go with it.

    ``said`` is what a person said: the task at the start, and later what the user answered or asked
    next. ``note`` is what came of the model's last action when that is more than the next picture
    shows: why it was not taken, or what the page says in words. ``image`` is the picture of the
    screen at that moment, as a PNG: None where none could be given, and for the older moments of a
    long conversation, whose pictures are not kept. ``address`` is where the screen was.
    """

    said: str = ""
    note: str = ""
    image: Optional[bytes] = None
    address: str = ""


@dataclass(frozen=True, slots=True)
class Said:
    """What the model answered, as it wrote it."""

    text: str


Moment = Union[Shown, Said]

# What a model is told when it asks a question of its own about the text of a page.
PAGE_QUESTION = (
    "You are given the content of a page of an application. Answer the question from this content only. "
    "Be short, and give only what the question asks for."
)


class Unreadable(ValueError):
    """What the model answered is not one action of its dialect. The text says what is wrong, in words
    for the model."""


class Dialect:
    """The words of one family of models. A dialect is one of these, with ``request`` and ``read``."""

    name = ""
    # How many of the newest pictures the model is sent. The ones before are left out, with their words kept.
    images = 3

    def request(self, moments: Sequence[Moment]) -> List[Dict[str, Any]]:
        """What the model is sent, as chat messages: what it was shown and what it said, oldest first.
        The newest moment is the one it is asked about."""
        raise NotImplementedError

    def read(self, said: str, size: Tuple[int, int]) -> Chosen:
        """The one action in what the model answered. ``size`` is the width and the height of the picture
        it was sent last, so that a position comes out in the pixels of that picture: zero by zero
        where it was sent none. Raises ``Unreadable``."""
        raise NotImplementedError

    def page_question(self, page: str, question: str) -> List[Dict[str, Any]]:
        """What the model is sent to answer a question of its own from the text of the page."""
        return [
            {"role": "system", "content": PAGE_QUESTION},
            {"role": "user", "content": f"Page content:\n{page}\n\nQuestion: {question}"},
        ]

    def page_answer(self, question: str, answer: str) -> str:
        """What the model is told of the answer, with its next picture."""
        return f"The page was read to answer: {question}\nAnswer: {answer}"


def cut(text: str, most: int) -> str:
    """``text`` in ``most`` characters at most: its beginning and its end, and how much stood between.
    Its beginning alone where ``most`` has no room to say how much was left out."""
    if most <= 0 or len(text) <= most:
        return text
    # The line between the two counts as well: it is measured with the longest number that it can hold.
    between = "\n... [{} characters left out] ...\n"
    half = (most - len(between.format(len(text)))) // 2
    if half < 1:
        return text[:most]
    return f"{text[:half]}{between.format(len(text) - 2 * half)}{text[-half:]}"


class UnknownDialect(LookupError):
    def __init__(self, name: str) -> None:
        super().__init__(
            f"there is no picture model named {name!r}. Known: {', '.join(known())}. A model of another "
            "family needs a dialect of its own: a package names one, or code gives one as an object"
        )
        self.name = name


# The dialects that come with this package, by where each is found.
_OWN = {"fara": "cuga.backend.computer_use.dialect_fara:Fara"}
_registered: Dict[str, Callable[[], Dialect]] = {}


def register(name: str, make: Callable[[], Dialect]) -> None:
    """Add a dialect from code. A package adds its dialect through an entry point instead."""
    _registered[name] = make


def _from_packages() -> Dict[str, Any]:
    return {point.name: point for point in importlib.metadata.entry_points(group=GROUP)}


def known() -> List[str]:
    return sorted({*_OWN, *_registered, *_from_packages()})


def named(name: str) -> Dialect:
    """The dialect of this name. What was registered in code comes first, then this package's own, then
    other packages'."""
    if name in _registered:
        return _registered[name]()
    if name in _OWN:
        module, _, attribute = _OWN[name].partition(":")
        return getattr(importlib.import_module(module), attribute)()
    point = _from_packages().get(name)
    if point is None:
        raise UnknownDialect(name)
    return point.load()()


def of(given: Any) -> Optional[Dialect]:
    """The dialect that a setting names: none for no setting, the one of a name, or the object itself."""
    if given is None or given is False:
        return None
    if isinstance(given, str):
        return named(given)
    if callable(getattr(given, "request", None)) and callable(getattr(given, "read", None)):
        return given
    raise ValueError(
        f"picture_model is the name of a dialect, such as fara, or a dialect itself, and not {given!r}"
    )
