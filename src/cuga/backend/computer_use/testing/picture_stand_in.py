"""A stand-in for a model that reads pictures.

It follows a script and answers in the words of Fara, as a model of that family does: a thought, and
one action between ``<tool_call>`` tags, with every position in the measure of 1000 by 1000. It
calls no model and reads no picture. Where a real model finds an element by looking, the stand-in is
told where the element is: ``Seen`` stands around the environment and keeps the picture that the
environment gave last, with the place of every element in it.

So everything below the model runs as it does with a real one: the translator, the picture, the
element at a position, the tools, the gate, the approval and the record. What it cannot tell is what
a real model would have chosen from the same picture.

A script is one entry for each time the model is asked::

    ("click", "link", "Find an order")     a click at the middle of that element's place
    ("click_at", 640, 212)                 a click at a point of the picture, in its pixels
    ("click_in_measure", 500, 295)         a click at a point in the model's own measure, 1000 by 1000
    ("click_option", "Size", "large")      a click on a row of the open list of that choice
    ("double_click", "field", "Reason")    the same, twice
    ("type", "1182")                       on the keyboard, into whatever holds the cursor
    ("key", "Enter")                       one key, or several: ("key", "Control", "a")
    ("scroll", -300)                       the wheel: below zero is down, as the model counts
    ("back",)                              the page before
    ("wait", 2)                            seconds
    ("keep", "the total is 129.00")        a fact, noted for itself
    ("read", "What is the total?")         the page as text, to answer a question of its own
    ("visit", "https://elsewhere.example") an address of its own choosing
    ("ask", "Which order do you mean?")    the user
    ("say", "Order 1182 is cancelled.")    the answer, which ends the task
    ("raw", "I am not sure what to do.")   an answer as it stands, for one that cannot be read

An entry may also be a function of the newest picture that gives one of these: for an answer that
says what the screen showed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from ..dialect import PAGE_QUESTION
from ..dialect_fara import MEASURE
from ..picture import Picture, rows_of_a_list

Entry = Union[Tuple[Any, ...], Callable[[Optional[Picture]], Tuple[Any, ...]]]
# What a tool says of an action that was chosen on a screen that changed before it could be taken. A
# model reads that and chooses again on the screen as it is. The stand-in takes its last entry again.
CHANGED_UNDER_IT = "the screen changed before the action could be taken"


class Seen:
    """Keeps the picture that an environment gave last. Give ``wrap`` to the adapter: ``ComputerUse(wrap=...)``."""

    def __init__(self) -> None:
        self.newest: Optional[Picture] = None
        self.pictures: List[Picture] = []

    def wrap(self, environment: Any) -> Any:
        return _Watched(environment, self)


class _Watched:
    """An environment as it is, with its pictures noted on their way out."""

    def __init__(self, inner: Any, seen: Seen) -> None:
        self._inner, self._seen = inner, seen

    @property
    def picture(self) -> Any:
        return self._picture if callable(getattr(self._inner, "picture", None)) else None

    async def _picture(self) -> Optional[Picture]:
        taken = await self._inner.picture()
        if taken is not None:
            self._seen.newest = taken
            self._seen.pictures.append(taken)
        return taken

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@dataclass(frozen=True, slots=True)
class Answer:
    """What a model answers, as far as anybody reads it here: its words."""

    content: str


class OffScript(AssertionError):
    """The stand-in was asked for something that its script does not hold."""


def said(thought: str, **arguments: Any) -> str:
    """An answer in Fara's words: a thought, and one action."""
    call = json.dumps({"name": "computer_use", "arguments": arguments}, ensure_ascii=False)
    return f"{thought}\n<tool_call>\n{call}\n</tool_call>"


class PictureStandIn:
    """``script`` is what the stand-in does, one entry each time it is asked. ``seen`` is where it finds
    the picture that it was sent. ``answers`` answers a question about the text of a page, which the
    translator puts to the model in a call of its own.

    ``requests`` keeps what it was sent each time, for a test of what a model is sent.
    """

    def __init__(
        self,
        script: Sequence[Entry],
        seen: Seen,
        *,
        answers: Optional[Callable[[str], str]] = None,
    ) -> None:
        self._script = list(script)
        self._seen = seen
        self._answers = answers or (lambda asked: "(the stand-in has no answer)")
        self.requests: List[List[Dict[str, Any]]] = []
        self.pages: List[str] = []
        self.at = 0

    async def ainvoke(self, messages: Sequence[Dict[str, Any]], config: Optional[dict] = None) -> Answer:
        if messages and messages[0]["content"] == PAGE_QUESTION:
            self.pages.append(str(messages[-1]["content"]))
            return Answer(self._answers(str(messages[-1]["content"])))
        self.requests.append(list(messages))
        told = messages[-1]["content"] if messages else ""
        told = told if isinstance(told, str) else "".join(str(part.get("text", "")) for part in told)
        if self.at and CHANGED_UNDER_IT in told:
            self.at -= 1  # nothing was sent, and the screen is shown as it is now: it does the same again
        if self.at >= len(self._script):
            raise OffScript(f"the script has {len(self._script)} entries, and this is request {self.at + 1}")
        entry = self._script[self.at]
        self.at += 1
        if callable(entry):
            entry = entry(self._seen.newest)
        return Answer(self._worded(tuple(entry)))

    def _point(self, x: float, y: float) -> List[int]:
        picture = self._seen.newest
        if picture is None or not picture.width:
            raise OffScript("the stand-in was sent no picture to click in")
        return [round(x * MEASURE / picture.width), round(y * MEASURE / picture.height)]

    def _middle_of(self, role: str, name: str) -> List[int]:
        picture = self._seen.newest
        if picture is None:
            raise OffScript("the stand-in was sent no picture")
        found = [e for e in picture.observation.elements if (e.role, e.name) == (role, name)]
        if len(found) != 1:
            raise OffScript(f'the screen shows {len(found)} of {role} "{name}"')
        place = picture.places.get(found[0].id)
        if place is None:
            raise OffScript(f'{role} "{name}" has no place in the picture')
        return self._point(*place.middle)

    def _row_of(self, name: str, option: str) -> List[int]:
        """The middle of an option's row in the open list of a choice, where the translator draws it: the
        list is in the picture that the model was sent, and not in the one that the environment gave."""
        picture = self._seen.newest
        if picture is None:
            raise OffScript("the stand-in was sent no picture")
        (choice,) = [e for e in picture.observation.elements if (e.role, e.name) == ("choice", name)]
        rows, _ = rows_of_a_list(picture.places[choice.id], choice.options, (picture.width, picture.height))
        found = [row for said_by_it, row in rows if said_by_it == option]
        if not found:
            raise OffScript(f'the list of "{name}" shows no row for {option!r}')
        return self._point(*found[0].middle)

    def _worded(self, entry: Tuple[Any, ...]) -> str:
        kind, rest = entry[0], entry[1:]
        if kind == "raw":
            return str(rest[0])
        if kind in ("click", "double_click", "triple_click"):
            role, name = rest
            action = "left_click" if kind == "click" else kind
            return said(
                f'I click the {role} "{name}".', action=action, coordinate=self._middle_of(role, name)
            )
        if kind == "click_at":
            return said("I click there.", action="left_click", coordinate=self._point(*rest))
        if kind == "click_in_measure":
            return said("I click there.", action="left_click", coordinate=list(rest))
        if kind == "click_option":
            return said("I click that option.", action="left_click", coordinate=self._row_of(*rest))
        if kind == "type":
            return said("I type it.", action="type", text=rest[0])
        if kind == "key":
            return said("I press it.", action="key", keys=list(rest))
        if kind == "scroll":
            return said("I scroll.", action="scroll", pixels=rest[0])
        if kind == "back":
            return said("I go back.", action="history_back")
        if kind == "wait":
            return said("I wait.", action="wait", time=rest[0])
        if kind == "keep":
            return said("I note this.", action="pause_and_memorize_fact", fact=rest[0])
        if kind == "read":
            return said("I read the page.", action="read_page_answer_question", question=rest[0])
        if kind == "visit":
            return said("I go there.", action="visit_url", url=rest[0])
        if kind == "ask":
            return said("I have to ask.", action="ask_user_question", question=rest[0])
        if kind == "say":
            return said("The task is done.", action="terminate", answer=rest[0])
        raise OffScript(f"not an entry of a script: {entry!r}")
