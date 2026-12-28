"""A state that holds more than a screen shows, shown part by part.

A screen has a limit, and an application may hold more than that: a page with
five hundred links, a list of three hundred rows, a record of four hundred
lines. An environment that shows such a state shows one part of it at a time,
and its own actions bring the other parts. This module is what such an
environment needs, and nothing here knows of a kind of environment:

- the order in which the lines of the text and the elements stand, as one
  sequence;
- how much of that sequence one part holds, going on from a place or ending
  at one, so that a part begins exactly where the one before it ended;
- where the application itself stands, when it was scrolled by something
  other than the environment, and whether the part that is shown is still
  what the application shows;
- how the beginning of a part is found again in a later reading of the state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

LINE, ELEMENT = 0, 1

# Where one line or one element stands, against what the application shows of itself at this moment.
PAST, IN_VIEW, BELOW, PINNED = 0, 1, 2, 3


def in_order(at: Sequence[int], elements: int) -> List[Tuple[int, int]]:
    """The lines of the text and the elements of a state, in the order in which they stand.

    ``at`` says of every line how many elements stand before it, and ``elements`` how many elements
    there are. Each entry is ``(LINE, index)`` or ``(ELEMENT, index)``. A line that stands where an
    element does comes before it: the words that head a list stand before its first row.
    """
    order: List[Tuple[int, int]] = []
    line = 0
    for element in range(elements + 1):
        # After the last element stand all the lines that are left, whatever they say of themselves.
        while line < len(at) and (at[line] <= element or element == elements):
            order.append((LINE, line))
            line += 1
        if element < elements:
            order.append((ELEMENT, element))
    return order


def fill(takes: Sequence[int], room: int, start: int) -> int:
    """Where a part that begins at ``start`` ends: it holds what follows for as long as ``room`` holds
    it, and one line or element at the least, so that a part is never empty and the next one begins
    further on."""
    end, left = start, room
    while end < len(takes) and (takes[end] <= left or end == start):
        left -= takes[end]
        end += 1
    return end


def fill_back(takes: Sequence[int], room: int, end: int) -> int:
    """Where a part that ends at ``end`` begins: the same, counted back from its end."""
    start, left = end, room
    while start > 0 and (takes[start - 1] <= left or start == end):
        left -= takes[start - 1]
        start -= 1
    return start


def where_it_stands(stands: Sequence[int]) -> int:
    """Where the application stands in what it holds: the first place that was not scrolled past and
    that comes after one that was. The beginning, where nothing was scrolled past, and the end, where
    everything was.

    What is pinned to its place, as a bar that stays at the top of a page however far the page is
    scrolled, says nothing about where the page stands: it is passed over. The first such place is
    taken and not the last: a place that is too early shows a little that was scrolled past, and
    one that is too late hides what the application shows.
    """
    passed = False
    for place, how in enumerate(stands):
        if how == PINNED:
            continue
        if how == PAST:
            passed = True
        elif passed:
            return place
    return len(stands) if passed else 0


def still_shown(start: int, end: int, stands: Sequence[int]) -> int:
    """Where a part begins that was shown from ``start`` to ``end``, now that the application may have
    been scrolled by something else: a link that leads to a place on the same page, a script.

    The part stays for as long as the application stands somewhere in it, or shows some of it: a
    click that brought its target into view scrolled the page a little, and the screen is still the
    one that was read. Where the application stands beyond the part, or before it with none of the
    part in view, it shows something else: the part begins where the application stands.
    """
    stood = where_it_stands(stands)
    if stood >= end:
        return stood
    if stood < start and IN_VIEW not in stands[start:end]:
        return stood
    return start


@dataclass(frozen=True, slots=True)
class Beginning:
    """Where a part begins, in words that hold in a later reading: so many lines before the element of
    this id. Where no element follows, so many lines after the element of this id, and where there is
    no element at all, so many lines after the beginning of everything.

    Never so many lines before the end of everything: a list that loads more as it is scrolled writes
    its new rows at its end.
    """

    anchor: Optional[str]
    lines: int
    after: bool = False


def beginning_of(order: Sequence[Tuple[int, int]], ids: Sequence[str], start: int) -> Beginning:
    """The beginning of a part that begins at ``start``. ``ids`` are the ids of the elements."""
    for place in range(start, len(order)):
        kind, index = order[place]
        if kind == ELEMENT:
            return Beginning(ids[index], place - start)
    for place in range(min(start, len(order)) - 1, -1, -1):
        kind, index = order[place]
        if kind == ELEMENT:
            return Beginning(ids[index], start - place - 1, after=True)
    return Beginning(None, start, after=True)


def found_again(order: Sequence[Tuple[int, int]], ids: Sequence[str], beginning: Beginning) -> Optional[int]:
    """Where a part begins in this reading, when it began at ``beginning`` in an earlier one. None when
    the element it was counted from is gone: then nothing says where the part was.

    The lines are counted from the element, and no further than lines stand there: back to the element
    before, on to the element after. Text that came or went elsewhere does not move the part.
    """
    at = -1
    if beginning.anchor is not None:
        found = [
            place
            for place, (kind, index) in enumerate(order)
            if kind == ELEMENT and ids[index] == beginning.anchor
        ]
        if not found:
            return None
        at = found[0]
    if beginning.after:
        start = at + 1
        while start < len(order) and start - at - 1 < beginning.lines and order[start][0] == LINE:
            start += 1
        return start
    start = max(at, 0)
    while start > 0 and at - start < beginning.lines and order[start - 1][0] == LINE:
        start -= 1
    return start
