"""The ids of a web session's elements, without a browser: which id each element of a reading gets.

The page says what it shows and, for each node, the id that the node was given before. These tests
hand the environment such readings, also ones that a real page gives only seldom.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Tuple

import pytest

from cuga.backend.computer_use.parts import BELOW, IN_VIEW, PAST
from cuga.backend.computer_use.parts import Beginning, in_order
from cuga.backend.computer_use.web import (
    WebEnvironment,
    from_there,
    one_document,
    put_in,
    what_is_not_read,
    where_it_wrote,
)

pytestmark = pytest.mark.unit

PAGE = "the page's own document"  # stands for the frame that holds it: nothing is asked of it here


def written(
    *elements: Tuple[int, str, str], lines: Tuple[str, ...] = (), frames: Tuple[Any, ...] = (), **more: Any
) -> Dict[str, Any]:
    """What the page script gives of one document. Each element is the id its node has, or 0, then its role
    and name. Each frame is the element and the line that it stands before, and where it stands against
    what the page shows: in view, when nothing else is said. The lines stand after the elements, and
    everything is in view."""
    return {
        "title": "Desk",
        "address": "http://desk.example/",
        "elements": [[role, name, "", False, []] for _, role, name in elements],
        "ids": [known for known, _, _ in elements],
        "messages": [],
        "lines": list(lines),
        "still": list(lines),
        "ticking": [],
        "at": [len(elements)] * len(lines),
        "stands": [IN_VIEW] * len(elements),
        "stood": [IN_VIEW] * len(lines),
        "came": [1] * len(lines),
        "more": False,
        "frames": [[*one, IN_VIEW][:3] for one in frames],
        "complete": True,
        "arrived": True,
        "open": [],
        "quiet": 1000.0,
        "born": 1.0,
        "moving": 0,
        "leaving": None,
        **more,
    }


def reading(number: int, *elements: Tuple[int, str, str]) -> Dict[str, Any]:
    """Reading ``number`` of a page that holds no frame, as the environment has it once it is read."""
    return {**one_document(PAGE, written(*elements), number), "reading": number}


def environment() -> Any:
    return WebEnvironment(None, "http://desk.example/")  # no browser is asked for anything here


def read(desk: Any, *given: Any) -> Any:
    return desk._observation(reading(*given), stable=True)  # noqa: SLF001 - what every reading goes through


def shown(observation: Any) -> list:
    return [(e.id, e.name) for e in observation.elements]


def test_new_nodes_get_the_next_ids_and_the_page_is_told_which():
    desk = environment()

    first = read(desk, 1, (0, "button", "Save"), (0, "link", "Menu"))

    assert shown(first) == [("e1", "Save"), ("e2", "Menu")]
    assert desk._untold == {PAGE: {"reading": 1, "ids": [[0, 1], [1, 2]]}}  # noqa: SLF001
    assert desk._places == {"e1": (PAGE, 0, 1), "e2": (PAGE, 1, 1)}  # noqa: SLF001


def test_a_reading_that_gives_nothing_new_leaves_nothing_to_tell():
    desk = environment()
    read(desk, 1, (0, "button", "Save"))

    again = read(desk, 2, (1, "button", "Save"))

    assert shown(again) == [("e1", "Save")] and desk._untold is None  # noqa: SLF001


def test_a_new_node_takes_the_id_of_what_is_gone_only_under_the_same_role_and_name():
    desk = environment()
    read(desk, 1, (0, "button", "Save"), (0, "link", "Menu"), (0, "link", "Help"))

    after = read(desk, 2, (0, "link", "Save"), (0, "link", "Menu"), (3, "link", "Help"), (0, "link", "Help"))

    assert shown(after) == [("e4", "Save"), ("e2", "Menu"), ("e3", "Help"), ("e5", "Help")], (
        "a link is not the button of the same name, and an id that is still on the page is not taken over"
    )
    assert desk._untold == {PAGE: {"reading": 2, "ids": [[0, 4], [1, 2], [3, 5]]}}  # noqa: SLF001


def test_a_node_that_came_back_beside_the_one_that_stood_for_it_gets_an_id_of_its_own():
    """The page made a button anew, and that one took over the id. Then the first one is on the page
    again, with the id noted on it: two nodes with one id. One of them keeps it."""
    desk = environment()
    read(desk, 1, (0, "button", "Save"))
    read(desk, 2, (0, "button", "Save"))

    both = read(desk, 3, (1, "button", "Save"), (1, "button", "Save"))

    assert shown(both) == [("e1", "Save"), ("e2", "Save")]
    assert desk._untold == {PAGE: {"reading": 3, "ids": [[1, 2]]}}  # noqa: SLF001


def test_the_version_follows_the_ids_as_well_as_the_content():
    desk = environment()
    first = read(desk, 1, (0, "button", "Twin"), (0, "button", "Twin"))

    same = read(desk, 2, (1, "button", "Twin"), (2, "button", "Twin"))
    turned = read(desk, 3, (2, "button", "Twin"), (1, "button", "Twin"))

    assert same.version == first.version
    assert turned.digest == first.digest and turned.version == first.version + 1
    assert shown(turned) == [("e2", "Twin"), ("e1", "Twin")]


def test_a_page_outside_the_allowed_sites_has_no_elements_and_uses_no_id():
    desk = environment()
    read(desk, 1, (0, "button", "Save"))
    elsewhere = {**reading(2, (0, "button", "Take over")), "address": "http://other.example/"}

    outside = desk._observation(elsewhere, stable=True)  # noqa: SLF001
    back = read(desk, 3, (0, "button", "Save"), (0, "button", "New"))

    assert outside.elements == ()
    assert shown(back) == [("e2", "Save"), ("e3", "New")], "the screen between showed no element to stand for"


class _Page:
    """Stands for the page: answers every reading the same, and keeps what each reading was asked."""

    def __init__(self, answer: Dict[str, Any]) -> None:
        self._answer = answer
        self.asked: list = []
        self.main_frame = self  # the page's own document is asked through the frame that holds it

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, script: str, asked: Dict[str, Any]) -> Dict[str, Any]:
        self.asked.append(asked)
        return dict(self._answer)


async def test_the_page_is_told_with_the_next_reading_what_its_nodes_were_given_and_only_once():
    desk = environment()
    page = desk._page = _Page(written((0, "button", "Save")))  # noqa: SLF001

    desk._observation(await desk._read(), stable=True)  # noqa: SLF001
    await desk._read()  # noqa: SLF001 - a reading that nobody makes a screen of tells the page as well
    await desk._read()  # noqa: SLF001

    assert page.asked == [
        {"reading": 1, "given": None},
        {"reading": 2, "given": {"reading": 1, "ids": [[0, 1]]}},
        {"reading": 3, "given": None},
    ]


class _SlowPage(_Page):
    """A page that takes its time over every reading, as one of very many elements does."""

    def __init__(self, answer: Dict[str, Any], seconds: float) -> None:
        super().__init__(answer)
        self.seconds = seconds

    async def evaluate(self, script: str, asked: Dict[str, Any]) -> Dict[str, Any]:
        await asyncio.sleep(self.seconds)
        return await super().evaluate(script, asked)


async def test_a_page_that_takes_long_to_read_is_given_the_time_that_it_takes():
    """A reading has a limit, since a page that is on its way to another one answers nothing until that
    one is there. A page of very many elements answers, and takes longer over it than the limit was: it
    was told as on its way to another one, at every action, on a machine that is slow."""
    desk = environment()
    desk._page = _SlowPage(written((0, "button", "Save")), 0.4)  # noqa: SLF001

    first = await desk._read()  # noqa: SLF001 - nobody knows yet how long this page takes
    again = await desk._read()  # noqa: SLF001 - the same reading, waited for once more
    began = time.monotonic()
    known = [await desk._read() for _ in range(3)]  # noqa: SLF001
    took = time.monotonic() - began

    assert first is None and again is not None
    assert all(read is not None for read in known), "each was a reading of its own, and each answered"
    assert 1.1 < took < 1.6 and len(desk._page.asked) == 4  # noqa: SLF001


async def test_a_page_that_does_not_answer_is_still_given_up_on(monkeypatch):
    """What a page takes to read is no licence to wait for it without end: three times what the last
    reading took, and no longer than an action is given."""
    desk = environment()
    page = desk._page = _SlowPage(written((0, "button", "Save")), 0.3)  # noqa: SLF001
    await desk._read()  # noqa: SLF001
    assert await desk._read() is not None  # noqa: SLF001
    page.seconds = 30.0

    began = time.monotonic()
    silent = await desk._read()  # noqa: SLF001
    took = time.monotonic() - began
    desk._reading.cancel()  # noqa: SLF001 - nobody waits for it any more

    assert silent is None and 0.8 < took < 1.3, "three times the 0.3 seconds that the page took before"

    hasty = WebEnvironment(None, "http://desk.example/", action_timeout=0.5)
    page = hasty._page = _SlowPage(written((0, "button", "Save")), 0.3)  # noqa: SLF001
    await hasty._read()  # noqa: SLF001
    assert await hasty._read() is not None  # noqa: SLF001
    page.seconds = 30.0
    began = time.monotonic()
    silent = await hasty._read()  # noqa: SLF001
    took = time.monotonic() - began
    hasty._reading.cancel()  # noqa: SLF001

    assert silent is None and 0.45 < took < 0.75, "and no longer than an action is given"


async def test_the_reading_that_an_action_is_held_against_waits_for_a_page_that_is_slow_to_answer():
    """An action is held against the page as it is read then. One such reading that took longer than a
    quarter of a second refused the action, "the page is on its way to another one", and code that runs a
    procedure stopped there: once in thirty runs of a procedure through the chat page."""
    desk = environment()
    page = desk._page = _SlowPage(written((0, "button", "Save")), 0.5)  # noqa: SLF001

    began = time.monotonic()
    read = await desk._read_with_its_frames()  # noqa: SLF001 - what an action is held against
    took = time.monotonic() - began

    assert read is not None and 0.45 < took < 0.9, "the page answered, later than a reading is given"
    assert len(page.asked) == 1, "and it was asked once: the same reading was waited for"


async def test_a_page_that_does_not_answer_holds_an_action_for_as_long_as_an_action_is_given_and_no_longer():
    desk = WebEnvironment(None, "http://desk.example/", action_timeout=0.6)
    desk._page = _SlowPage(written((0, "button", "Save")), 30.0)  # noqa: SLF001

    began = time.monotonic()
    read = await desk._read_with_its_frames()  # noqa: SLF001
    took = time.monotonic() - began
    desk._reading.cancel()  # noqa: SLF001 - nobody waits for it any more

    assert read is None and 0.55 < took < 1.2, "the time of an action, and one reading more at the most"


class _LeavingPage(_Page):
    """A page whose document goes away while it is read for the first time: the next one answers."""

    async def evaluate(self, script: str, asked: Dict[str, Any]) -> Dict[str, Any]:
        if not self.asked:
            self.asked.append(asked)
            raise RuntimeError("the document went away while it was read")
        return await super().evaluate(script, asked)


async def test_a_reading_that_the_next_document_cut_short_is_asked_of_that_document():
    desk = environment()
    page = desk._page = _LeavingPage(written((0, "button", "Save")))  # noqa: SLF001

    read = await desk._read_with_its_frames()  # noqa: SLF001

    assert read is not None
    assert [one.name for one in desk._observation(read, stable=True).elements] == ["Save"]  # noqa: SLF001
    assert len(page.asked) == 2, "the page was read again, once"


# ── A page that holds frames ─────────────────────────────────────────────────


def test_what_a_frame_holds_is_put_where_the_frame_stands_among_the_elements_and_among_the_lines():
    """A frame holds a document of its own. The page is read as a person sees it: one page."""
    page = one_document(
        PAGE,
        written(
            (0, "link", "Home"),
            (0, "button", "Outside"),
            lines=("Above.", "Below.", "The time is 10:00"),
            frames=((1, 1), (1, 1), (2, 3)),
            ticking=[2],
            messages=["Welcome"],
            leaving=90.0,
        ),
        7,
    )
    form = one_document("form", written((0, "field", "Customer"), lines=("In the form.",), quiet=20.0), 7)
    note = one_document("note", written(lines=("A note.", "Count 3"), ticking=[1], leaving=40.0), 7)
    last = one_document("last", written((0, "button", "Last"), messages=["Kept"], moving=300), 7)
    form["messages"], note["messages"] = ["Sent"], ["Noted"]

    put_in(page, page["frames"], [form, note, last])

    assert [name for _, name, *_ in page["elements"]] == ["Home", "Customer", "Outside", "Last"]
    assert page["where"] == [(PAGE, 0, 7), ("form", 0, 7), (PAGE, 1, 7), ("last", 0, 7)]
    assert page["lines"] == ["Above.", "In the form.", "A note.", "Count 3", "Below.", "The time is 10:00"]
    assert sorted(page["ticking"]) == [3, 5], "the lines that change by themselves, where they stand now"
    assert page["still"] == page["lines"], "and so do the lines that two readings are compared by"
    assert page["messages"] == ["Welcome", "Sent", "Noted", "Kept"], (
        "the page first, then its frames in order"
    )
    assert (page["quiet"], page["moving"], page["leaving"]) == (20.0, 300, 40.0), (
        "the page has changed when any of its documents has, and is on its way while any of them is"
    )
    assert len(page["documents"]) == 4 and sorted(page["read_from"]) == sorted([PAGE, "form", "note", "last"])


def test_a_page_is_leaving_since_the_first_of_its_documents_began_to():
    page = one_document(PAGE, written(frames=((0, 0), (0, 0)), leaving=30.0), 2)
    slower = one_document("slower", written(leaving=70.0), 2)
    still_there = one_document("still there", written(), 2)

    put_in(page, page["frames"], [slower, still_there])

    assert page["leaving"] == 30.0


def test_what_is_not_read_of_a_frame_in_a_frame_is_told_by_the_page():
    """A frame that holds frames of its own: one of another site, one that was given up on, one that does
    not answer, and more than are read."""
    page = one_document(PAGE, written(lines=("The page.",), frames=((0, 1),)), 5)
    outer = one_document("outer", written(lines=("The outer frame.",), frames=((0, 1),) * 3), 5)
    outer["unread"] = 2
    put_in(outer, outer["frames"], [{"site": "http://pay.example"}, {"silent": "one"}, {"missing": "other"}])

    put_in(page, page["frames"], [outer])

    assert page["lines"] == ["The page.", "The outer frame."]
    assert (page["elsewhere"], page["silent"], page["missing"], page["unread"]) == (
        ["http://pay.example"],
        1,
        ["other"],
        2,
    )


def test_a_frame_that_is_gone_of_another_site_given_up_on_or_not_answering_adds_nothing_to_the_page():
    page = one_document(PAGE, written((0, "button", "Save"), lines=("Text.",), frames=((0, 0),) * 4), 3)

    put_in(
        page, page["frames"], [None, {"site": "http://pay.example"}, {"silent": "a frame"}, {"missing": "it"}]
    )

    assert [name for _, name, *_ in page["elements"]] == ["Save"] and page["lines"] == ["Text."]
    assert (page["elsewhere"], page["silent"], page["missing"]) == (["http://pay.example"], 1, ["it"])


def test_a_page_says_more_than_was_read_when_one_of_its_documents_does():
    """Each document is read as far as a reading holds: so is one in a frame."""
    page = one_document(PAGE, written(lines=("The page.",), frames=((0, 1), (0, 1))), 5)
    cut = one_document("a long document", written(lines=("Its beginning.",), more=True), 5)
    whole = one_document("a short one", written(lines=("All of it.",)), 5)

    put_in(page, page["frames"], [cut, whole])

    assert page["more"] is True


def test_a_line_knows_how_many_elements_stand_before_it_also_with_what_a_frame_holds_put_in():
    """A part of a page is the lines and the elements of one stretch of it, in the order in which they
    stand. A frame's own stand where the frame does: before the page's lines that come after the frame."""
    page = one_document(
        PAGE,
        written(
            (0, "link", "Home"),
            (0, "button", "Outside"),
            lines=("Above.", "Beside the frame.", "Below."),
            frames=((1, 2),),
            at=[0, 1, 2],
        ),
        3,
    )
    form = one_document(
        "form",
        written(
            (0, "field", "Customer"), (0, "button", "Send"), lines=("In the form.", "Under it."), at=[0, 2]
        ),
        3,
    )

    put_in(page, page["frames"], [form])

    assert [name for _, name, *_ in page["elements"]] == ["Home", "Customer", "Send", "Outside"]
    assert page["lines"] == ["Above.", "Beside the frame.", "In the form.", "Under it.", "Below."]
    assert page["at"] == [0, 1, 1, 3, 4], "the frame's lines count the page's elements before the frame"
    assert page["said"] == [(PAGE, 0, 3), (PAGE, 1, 3), ("form", 0, 3), ("form", 1, 3), (PAGE, 2, 3)]


def test_what_a_frame_holds_stands_where_the_frame_stands():
    """A frame's document knows where its own elements stand in the frame. A frame that the page has
    scrolled past shows nothing of them: they were scrolled past, whatever the frame says of them."""
    page = one_document(
        PAGE,
        written((0, "link", "Home"), lines=("Text.",), frames=((0, 0, PAST), (1, 1), (1, 1, BELOW))),
        3,
    )
    gone = one_document("gone", written((0, "button", "One"), lines=("Up there.",)), 3)
    seen = one_document("seen", written((0, "button", "Two"), lines=("Here.",), stands=[BELOW]), 3)
    later = one_document("later", written((0, "button", "Three"), lines=("Down there.",)), 3)

    put_in(page, page["frames"], [gone, seen, later])

    assert [name for _, name, *_ in page["elements"]] == ["One", "Home", "Two", "Three"]
    assert page["stands"] == [PAST, IN_VIEW, BELOW, BELOW], (
        "in a frame that is in view, the frame's own word holds"
    )
    assert page["lines"] == ["Up there.", "Text.", "Here.", "Down there."]
    assert page["stood"] == [PAST, IN_VIEW, IN_VIEW, BELOW]


def test_each_document_is_told_the_ids_of_its_own_nodes():
    desk = environment()
    page = one_document(PAGE, written((0, "link", "Home"), (0, "button", "Outside"), frames=((1, 0),)), 4)
    form = one_document("form", written((0, "field", "Customer"), (0, "button", "Send")), 2)
    put_in(page, page["frames"], [form])

    seen = desk._observation({**page, "reading": 4}, stable=True)  # noqa: SLF001

    assert shown(seen) == [("e1", "Home"), ("e2", "Customer"), ("e3", "Send"), ("e4", "Outside")]
    assert desk._untold == {  # noqa: SLF001
        PAGE: {"reading": 4, "ids": [[0, 1], [1, 4]]},
        # The frame did not answer the reading before this one in time: its nodes are kept under the
        # number that it was asked with.
        "form": {"reading": 2, "ids": [[0, 2], [1, 3]]},
    }
    assert desk._places["e3"] == ("form", 1, 2) and desk._places["e4"] == (PAGE, 1, 4)  # noqa: SLF001


def test_what_a_reading_says_of_the_parts_of_a_page_that_it_does_not_hold():
    one, two = "http://pay.example", "http://help.example"

    assert what_is_not_read([], 0, 0) == []
    assert what_is_not_read([one, one], 0, 0) == [
        "A part of this page comes from http://pay.example and is not read: that site is outside the sites "
        "this session may use."
    ]
    assert what_is_not_read([one, two], 0, 0) == [
        "Parts of this page come from http://help.example and http://pay.example and are not read: those "
        "sites are outside the sites this session may use."
    ]
    assert what_is_not_read([one, two, "http://ads.example"], 1, 1) == [
        "Parts of this page come from other sites and are not read: those sites are outside the sites this "
        "session may use.",
        "A part of this page does not answer and is not read.",
        "1 more frame of this page is not read.",
    ], "a page that shows parts of many sites shows others a moment later: they are not named"
    assert what_is_not_read([], 0, 3) == ["3 more frames of this page are not read."]


# ── A page that is shown in parts ────────────────────────────────────────────


def long_page(number: int, clock: str, known: bool, padding: int = 0) -> Dict[str, Any]:
    """Reading ``number`` of a page of three hundred links under a line that a clock is written in. With
    ``known`` the page says that the clock's line changes by itself."""
    links = [(n if number > 1 else 0, "link", f"Item number {n}") for n in range(1, 301)]
    lines = ("x" * padding or "A list.", f"Time on the server: {clock}")
    read = written(*links, lines=lines, at=[0, 0])
    if known:
        read["still"], read["ticking"] = [lines[0], "Time on the server: …"], [1]
    return {**one_document(PAGE, read, number), "reading": number}


def test_a_part_stays_as_it_is_when_the_page_comes_to_be_known_as_one_with_a_clock():
    """A screen says which of its lines change by themselves, above its elements. On the first reading on
    which a clock is known as one, that is a line or two more than a moment before: a part that was
    measured anew held one link less, and the screen that had just been shown was another one. An
    action that was chosen on it was refused, on every page with a clock."""
    for padding in range(1, 60):
        desk = environment()
        first = desk._observation(long_page(1, "3", known=False, padding=padding), stable=True)  # noqa: SLF001
        ticked = desk._observation(long_page(2, "4", known=True, padding=padding), stable=True)  # noqa: SLF001

        assert (
            first.part is not None and first.changing == () and ticked.changing == ("Time on the server: 4",)
        )
        assert (ticked.part, ticked.version) == (first.part, first.version), (
            f"with a first line of {padding} characters"
        )


def test_a_screen_shows_all_that_it_is_to_show_whatever_the_size_of_the_page():
    """A page of every size around what a screen holds: shown whole, or in parts. Never as a whole page
    whose end a screen then cuts off, with nothing to bring it."""
    from cuga.backend.computer_use import render

    wholes = set()
    for count in range(150, 215):
        desk = environment()
        links = [(0, "link", f"Item number {n}") for n in range(1, count + 1)]
        page = desk._observation(  # noqa: SLF001
            {**one_document(PAGE, written(*links, lines=("A list.",), at=[0]), 1), "reading": 1}, stable=True
        )

        written_out = render(page, state="a state", limit=6000)

        assert written_out.whole and len(written_out.text) <= 6000, f"a page of {count} links"
        wholes.add(page.part is None)
    assert wholes == {True, False}, "some of these pages are shown whole and some in parts"


def test_a_part_keeps_its_end_only_while_a_screen_shows_all_of_it():
    """The same page but for its clock, which says a great deal more now: the part that was shown no
    longer fits a screen with it, and is measured anew."""
    desk = environment()
    first = desk._observation(long_page(1, "3", known=True), stable=True)  # noqa: SLF001
    much = desk._observation(long_page(2, "3" * 300, known=True), stable=True)  # noqa: SLF001

    assert much.part.elements[1] < first.part.elements[1] and much.version == first.version + 1
    assert first.changing == ("Time on the server: 3",)


def test_a_part_is_measured_anew_when_what_the_page_holds_is_something_else():
    desk = environment()
    first = desk._observation(long_page(1, "3", known=False), stable=True)  # noqa: SLF001
    other = long_page(2, "4", known=True)
    other["elements"][0][1] = "Another first item, with a name that is a good deal longer than the others are"

    changed = desk._observation(other, stable=True)  # noqa: SLF001

    assert changed.version == first.version + 1 and changed.part.elements[1] < first.part.elements[1]


def test_where_a_page_wrote_something_is_told_by_what_is_new_on_it():
    """Before a part is left, the rest of it is brought through the window. Where the page wrote something
    on the way, the screen goes on with that. Something that only says other words than it did was not
    written: a line that counts the rows of a list, a bar that says how far the page is scrolled."""
    links = [(n, "link", f"Item {n}") for n in range(1, 41)]

    def page(*elements, lines=("One.", "Two.", "Three."), at=(0, 20, 40), came=(1, 1, 1)):
        return one_document(PAGE, written(*elements, lines=lines, at=list(at), came=list(came)), 9)

    # One. | Item 1..20 | Two. | Item 21..40 | Three.
    order = in_order([0, 20, 40], 40)
    loaded_after = page(*links, *[(0, "link", f"Item {n}") for n in range(41, 61)])
    a_link_in_it = page(*links[:10], (0, "link", "Written late"), *links[10:], at=(0, 21, 41))
    a_line_in_it = page(
        *links, lines=("One.", "And a half.", "Two.", "Three."), at=(0, 5, 20, 40), came=(1, 7, 1, 1)
    )
    other_words = page(*links, lines=("One.", "Two, as it says now.", "Three."))
    rows_before_the_count = page(
        *links,
        lines=("One.", "Two.", "A row.", "Another.", "Three rows."),
        at=(0, 20, 40, 40, 40),
        came=(1, 1, 8, 8, 1),
    )

    assert where_it_wrote(page(*links), since=6) is None, "the page holds what it held"
    assert where_it_wrote(loaded_after, since=6) == len(order), "after everything that the page held"
    assert where_it_wrote(a_link_in_it, since=6) == order.index((1, 10)) == 11
    assert where_it_wrote(a_line_in_it, since=6) == 6 and where_it_wrote(a_line_in_it, since=7) is None
    assert where_it_wrote(other_words, since=6) is None, "other words, in an element that was read before"
    assert where_it_wrote(rows_before_the_count, since=6) == len(order) - 1

    # Where the screen goes on is said by what was read before that place: the last element, and lines.
    assert from_there(a_link_in_it, 11) == Beginning("e10", 0, after=True)
    assert from_there(a_line_in_it, 6) == Beginning("e5", 0, after=True)
    assert from_there(rows_before_the_count, len(order) - 1) == Beginning("e40", 0, after=True)
    assert from_there(loaded_after, 22) == Beginning("e20", 1, after=True), "the line after the element, too"
    only_lines = page(lines=("One.", "Two.", "New."), at=(0, 0, 0), came=(1, 1, 9))
    assert where_it_wrote(only_lines, since=6) == 2 and from_there(only_lines, 2) == Beginning(
        None, 2, after=True
    )
