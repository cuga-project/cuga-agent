"""The one text form of an observation.

Every environment's observations are written the same way, so that a model
reads a web page and a text screen in one format. The text never exceeds the
limit: the heading and the messages always fit first, then as many elements as
there is room for, the ones that can be typed into before the others, then the
free text. What was left out is counted, never dropped silently. Where the
heading and the messages alone are longer than the limit, the screen ends at
it, and its last line says so.

A state that holds more than a screen shows may be shown part by part: its
observation names the part, and the screen shows that part and says how much
stands before it and after it. An environment that does so measures its parts
with ``room_in_parts`` and ``takes``, so that a part is what a screen holds.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import List, Optional, Sequence, Union

from .model import Element, Observation


@dataclass(frozen=True, slots=True)
class Rendering:
    """``elements_left_out`` counts the elements that were to be shown and were not: of the part, where
    the observation names one. ``text_cut`` says that the text was cut off."""

    text: str
    elements_shown: int
    elements_left_out: int
    text_cut: bool = False

    @property
    def whole(self) -> bool:
        """Whether everything that was to be shown is shown."""
        return not self.elements_left_out and not self.text_cut


_MOST_OF_A_VALUE = 400  # characters of what an element holds that a screen shows whole


def _held(value: str) -> str:
    """What an element holds, as a screen shows it: whole, or its beginning and its end where it is a long
    text, as an editor's is. One line that held all of it took the room of the whole screen, and neither
    that element nor the ones after it were shown."""
    if len(value) <= _MOST_OF_A_VALUE:
        return value
    return f"{value[:260].rstrip()} [... {len(value) - 380} more characters ...] {value[-120:].lstrip()}"


def _element_line(element: Element, *, options: int = 12) -> str:
    line = f'[{element.id}] {element.role} "{element.name}"'
    if element.value:
        line += f' = "{_held(element.value)}"'
    if element.editable:
        line += " (editable)"
    if element.options:
        offered = ", ".join(f'"{option}"' for option in element.options[:options])
        more = len(element.options) - options
        line += f" (options: {offered}{f', and {more} more' if more > 0 else ''})"
    return line


_ELEMENTS, _TEXT = "Elements:", "Text:"
_CUT = "\n(cut off: the screen holds more than is shown)"  # the end of a screen that its limit cut
_NOTE = 60  # room kept for the line that counts what was left out
_STATE = 40  # the characters that the name of a state may take, where a part is measured before it is known
_VERSION = 99_999_999  # a version of as many digits as one may have: a part is not measured by its version


def _amount(elements: int, characters: int) -> str:
    said = []
    if elements:
        said.append(f"{elements} element{'' if elements == 1 else 's'}")
    if characters:
        said.append(f"{characters:,} character{'' if characters == 1 else 's'} of text")
    return " and ".join(said) or "nothing"


def _around(what: str, moves: str, before: str, after: str) -> str:
    return (
        f"Only a part of this {what} is shown: it holds more than a screen shows. "
        f"Before this part: {before}. After it: {after}." + (f" {moves}" if moves else "")
    )


def _only_a_part(observation: Observation) -> str:
    """The line that says of a state shown in parts that this is a part, how much stands before it and
    after it, and what brings the rest. Without it a model took the part for the whole."""
    part = observation.part
    assert part is not None
    lines = observation.body.split("\n") if observation.body else []
    (first, last), (begins, ends) = part.elements, part.lines
    before = _amount(first, sum(len(line) for line in lines[:begins]))
    after = _amount(len(observation.elements) - last, sum(len(line) for line in lines[ends:]))
    return _around(part.what, part.moves, before, after)


def _head(observation: Observation, state: Optional[str]) -> List[str]:
    settled = ", ended" if observation.ended else "" if observation.stable else ", still changing"
    known = state or "not recognised"
    head = [
        f"Screen: {observation.title}",
        f"At: {observation.address} | state: {known} | version {observation.version}{settled}",
    ]
    if observation.part is not None:
        head.append(_only_a_part(observation))
    if observation.messages:
        head.append("Messages:")
        head.extend(f"- {message}" for message in observation.messages)
    if observation.changing:
        # Told so that nobody waits for it to stop, and so that what it says is read as of this moment.
        head.append("Changes by itself, and is not waited for:")
        head.extend(
            f"- {line if len(line) <= 120 else line[:117].rstrip() + '...'}"
            for line in observation.changing[:3]
        )
    return head


def takes(what: Union[Element, str]) -> int:
    """How many characters of a screen one element takes, or one line of the text."""
    return len(_element_line(what) if isinstance(what, Element) else what) + 1


def fits(observation: Observation, limit: int) -> bool:
    """Whether a screen of ``limit`` characters shows all that it is to show of the state: all of it, or
    the part that the observation names. Whatever the state is called, whatever the version of the
    screen, and whether or not it has settled. A state that does not fit whole is one to show in parts.
    """
    return render(_at_its_longest(observation), state="x" * _STATE, limit=limit).whole


def _at_its_longest(observation: Observation) -> Observation:
    """The state as it is measured: with what stands above its elements at its longest, whatever the
    version of the screen and whether or not it has settled. A part that was measured with the
    version of the moment held one row less when the version got a digit more, and the screen that
    had just been shown was another one by the next reading.
    """
    return replace(observation, version=_VERSION, stable=False, ended=False)


def room_in_parts(observation: Observation, limit: int, *, what: str = "screen", moves: str = "") -> int:
    """How many characters the elements and the text of one part may take together, as ``takes`` counts
    them, so that a screen of ``limit`` characters shows the part whole.

    ``observation`` is the state, with or without a part named, and ``what`` and ``moves`` are those
    of its parts. What stands above the elements is measured at its longest: with a state of a long
    name, not settled, and with every element and all the text standing both before the part and
    after it. A fiftieth of the screen is kept spare: a mask of the profile may make a line a little
    longer than it was when the part was measured.
    """
    most = _amount(len(observation.elements), len(observation.body.replace("\n", "")))
    whole = replace(_at_its_longest(observation), part=None)
    head = [*_head(whole, "x" * _STATE), _around(what, moves, most, most)]
    above = sum(len(line) + 1 for line in head)
    return limit - above - len(_ELEMENTS) - 1 - len(_TEXT) - 1 - _NOTE - limit // 50


def render(observation: Observation, *, state: Optional[str] = None, limit: int = 6000) -> Rendering:
    """Write ``observation`` as text of at most ``limit`` characters: the part that it names, where it
    names one, and else all of it, as far as that fits."""
    lines: List[str] = _head(observation, state)
    used = sum(len(line) + 1 for line in lines)
    elements, said = observation.shown_at_once()
    text = "\n".join(said)

    # The text has a share of the screen, where it has that much to say: a third. A page with very many
    # links left it none, and a model was shown the links of an article and nothing of what it says.
    share = min(len(text) + len(_TEXT) + 1, limit // 3) if text else 0

    shown = 0
    if elements:
        room = limit - used - len(_ELEMENTS) - 1 - _NOTE - share
        # When not everything fits, what can be typed into is kept first: a screen whose input
        # fields are cut off cannot be acted on. Within each group the order of the screen holds.
        editable = [e for e in elements if e.editable]
        others = [e for e in elements if not e.editable]
        kept = set()
        for group in (editable, others):
            for element in group:
                cost = takes(element)
                if cost > room:
                    break
                kept.add(element.id)
                room -= cost
        if kept:
            lines.append(_ELEMENTS)
            used += len(_ELEMENTS) + 1
            for element in elements:
                if element.id in kept:
                    line = _element_line(element)
                    lines.append(line)
                    used += len(line) + 1
            shown = len(kept)
    left_out = len(elements) - shown
    if left_out:
        note = f"({left_out} more elements are not shown)"
        lines.append(note)
        used += len(note) + 1

    cut_off = False
    if text:
        room = limit - used - len(_TEXT) - 1
        if room > 20:
            if len(text) > room:
                cut = "\n(text cut off)"
                text = text[: room - len(cut)].rstrip() + cut
                cut_off = True
            lines.append(_TEXT)
            lines.append(text)
        else:
            cut_off = True

    written = "\n".join(lines)
    if len(written) > limit:
        # What stands above the elements is longer than the screen: a message as long as a page. The
        # screen ends where its limit is, and its last line says so. What is counted stays the
        # elements and the text: by them a state is shown in parts, and no part makes what stands
        # above them shorter.
        written = written[: max(limit - len(_CUT), 0)].rstrip() + _CUT
    return Rendering(text=written[:limit], elements_shown=shown, elements_left_out=left_out, text_cut=cut_off)


def what_it_held(observation: Observation, *, state: Optional[str] = None, lasting: bool = False) -> str:
    """One line that says what a screen held, for a later prompt in which the screen itself is gone.

    It holds what a task may have to report: the messages, the rows, the fields that only show
    something, what was found with a line about each, and the text. What can only be acted on is
    left out, since its ids are gone with the screen: buttons, options, links that say nothing
    more than their name, and the fields that can be typed into.

    The line is as long as what the screen said. How much of it a prompt shows is decided where the
    lines of several screens are put together, by the room they have between them: ``shared_out``.

    With ``lasting`` the lines that the application writes anew by itself are left out. Two readings
    of one screen then give the same line, whatever its clock said: that is how a screen is known
    again.
    """
    rewritten = {line.strip() for line in observation.changing} if lasting else set()
    parts: List[str] = list(observation.messages)
    # Of a state that is shown in parts, what the screen held is the part that it showed.
    elements, lines = observation.shown_at_once()
    for element in elements:
        if element.value and not element.editable and element.role in ("row", "field", "link"):
            parts.append(f'{element.role} "{element.name}" = "{element.value}"')
    parts += [line.strip() for line in lines if line.strip() and line.strip() not in rewritten]
    return f'"{observation.title}" ({state or observation.address}): {" | ".join(parts)}'


def shortened(text: str, room: int) -> str:
    """``text`` in at most ``room`` characters: whole, or its beginning and its end with a count of
    what stood between them.

    A screen says at its end what it comes to: a total, a count, the page it is. A cut that kept the
    beginning alone lost that, and a model that was asked for a total went back to read it again.
    """
    if len(text) <= room:
        return text
    between = f" [... {len(text)} more characters ...] "  # the count is never longer than this one
    left = room - len(between)
    if left < 2 * len(between):
        return text[: max(room, 0)]  # no room to say what is gone and to show something beside it
    end = left // 3
    start = left - end
    # A blank at the cut is not shown either: the count is of all that stands between the two parts.
    beginning, its_end = text[:start].rstrip(), text[-end:].lstrip()
    return f"{beginning} [... {len(text) - len(beginning) - len(its_end)} more characters ...] {its_end}"


def shared_out(held: Sequence[str], room: int, *, least: int = 500) -> List[str]:
    """The lines of ``held``, oldest first, that ``room`` characters have a place for, each one as long
    as the room it is given.

    Every line that is shown has ``least`` characters when it needs them, and the oldest lines go until
    that holds. What the short lines leave over is given to the longer ones, the newest first: the
    screen that was left last is the one a model could not know it would be asked about. A line that
    is still longer than what it is given keeps its beginning and its end.
    """

    def taken(lines: Sequence[str]) -> int:
        return sum(min(len(line), least) + 3 for line in lines)  # 3: the mark before a line and its end

    shown = list(held)
    while shown and taken(shown) > room:
        shown.pop(0)
    over = room - taken(shown)
    given = [min(len(line), least) for line in shown]
    for at in reversed(range(len(shown))):
        more = min(len(shown[at]) - given[at], over)
        given[at] += more
        over -= more
    return [shortened(line, size) for line, size in zip(shown, given)]


# Characters of the line before a terminal's cursor that a reading tells: a line is as long as a program
# makes it. A request shows as many, so that what a terminal tells of a long line is not cut a second time.
AT_THE_CURSOR = 200


def what_the_screen_holds(
    observation: Observation, *, says: int = 100, entered: int = 160, at_cursor: int = AT_THE_CURSOR
) -> str:
    """One or two sentences for a person who is asked to approve an action on this screen.

    They say what the screen's own text begins with and what is filled in to its
    fields: that is what an action that submits the screen sends. On a terminal
    a key sends the line that the cursor stands in, so what stands before the
    cursor is told as well, between quotes: a full stop after a command reads as
    a part of it. A field whose value the environment hides contributes nothing.
    Empty when the screen has none of these. A line that changes by itself is not
    quoted: by the time the person has read it, it says something else.

    What is sent and does not fit is told by how it begins and how it ends, with the
    number of characters between them: a person who agrees knows how much of it they
    were not shown.
    """
    parts: List[str] = []
    rewritten = {line.strip() for line in observation.changing}
    first = next(
        (
            line.strip()
            for line in observation.body.splitlines()
            if line.strip() and line.strip() not in rewritten
        ),
        "",
    )
    if first:
        cut = first if len(first) <= says else first[: says - 3].rstrip() + "..."
        end = "" if cut[-1] in ".?!" else "."  # what follows is a new sentence
        parts.append(f"The screen says: {cut}{end}")
    typed_into = [e for e in observation.elements if e.editable and e.value]
    filled = ", ".join(f"{e.name}={e.value}" for e in typed_into if e.role != "cursor")
    if filled:
        parts.append(f"Filled in: {shortened(filled, entered)}.")
    before = next((e.value for e in typed_into if e.role == "cursor"), "")
    if before and before not in rewritten:
        parts.append(f'Before the cursor: "{shortened(before, at_cursor)}".')
    return " ".join(parts)
