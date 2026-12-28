"""A state that holds more than a screen shows, shown part by part.

A screen has a limit. Of a page with five hundred links a model was shown the first hundred and thirty,
whatever it did, and of a list of three hundred orders the first twenty-one: the rest was counted, and no
action brought it. Now an observation may name the part of its state that a screen shows, the screen shows
that part and says what stands around it, and an environment measures its parts so that one begins exactly
where the one before it ended. Nothing here needs a browser, a model or CUGA's server.
"""

from __future__ import annotations

import random
import re

import pytest

from cuga.backend.computer_use import Element, make_observation, render
from cuga.backend.computer_use.model import Part, content_digest
from cuga.backend.computer_use.parts import (
    BELOW,
    ELEMENT,
    IN_VIEW,
    LINE,
    PAST,
    PINNED,
    Beginning,
    beginning_of,
    fill,
    fill_back,
    found_again,
    in_order,
    still_shown,
    where_it_stands,
)
from cuga.backend.computer_use.render import fits, room_in_parts, takes, what_it_held
from cuga.backend.computer_use.stepper import what_changed

pytestmark = pytest.mark.unit

MOVES = "The keys page_down and page_up show the next part and the one before."


def links(count: int):
    return [Element(f"e{n}", "link", f"Item number {n}") for n in range(1, count + 1)]


def said(count: int) -> str:
    return "\n".join(f"Line {n} of what the page says." for n in range(1, count + 1))


def state(elements: int = 300, lines: int = 200, part: Part | None = None, **more):
    values = {"version": 4, "stable": True, "title": "A long page", "address": "https://desk.example/long"}
    return make_observation(**{**values, **more}, elements=links(elements), body=said(lines), part=part)


# ── What an observation holds ────────────────────────────────────────────────


def test_another_part_of_the_same_state_is_another_screen():
    one = state(part=Part((0, 100), (0, 50)))
    same = state(part=Part((0, 100), (0, 50), what="page", moves=MOVES))
    next_one = state(part=Part((100, 200), (50, 90)))
    more_text = state(part=Part((0, 100), (0, 51)))

    assert one.digest == same.digest, "what a part is called is no content"
    assert len({one.digest, next_one.digest, more_text.digest, state().digest}) == 4


def test_a_state_that_is_shown_whole_has_the_digest_it_always_had():
    """The digest of a screen is kept in records, and an approval names it: a state with no part must not
    get another one."""
    elements = [
        Element("e1", "field", "Order", "1182"),
        Element("e2", "choice", "Sort", "", True, ("a", "b")),
    ]

    whole = make_observation(
        version=1,
        stable=True,
        title="Orders",
        address="ORDERS",
        elements=elements,
        messages=["One message"],
        body="Two\nlines",
    )

    of_the_content = "ab7606d20dbc140b3984ccd56570cb22"  # pragma: allowlist secret
    of_the_screen = "a6d14377586c8f3b7fcdc6025bd7ecc9"  # pragma: allowlist secret
    assert content_digest("t", "a", elements, ("m",), "body") == of_the_content
    assert content_digest("t", "a", elements, ("m",), "body", None) == of_the_content
    assert whole.digest == of_the_screen and whole.part is None


@pytest.mark.parametrize(
    "part", [Part((0, 301), (0, 10)), Part((5, 4), (0, 10)), Part((0, 10), (0, 201)), Part((-1, 10), (0, 10))]
)
def test_a_part_names_only_what_the_state_holds(part):
    with pytest.raises(ValueError, match="a part names elements and lines that the state holds"):
        state(part=part)


def test_what_is_shown_at_once_is_the_part_or_everything():
    whole, part = state(elements=5, lines=4), state(elements=5, lines=4, part=Part((1, 3), (2, 4)))
    no_text = make_observation(version=1, stable=True, title="t", address="a", elements=links(2))

    assert whole.shown_at_once() == (whole.elements, tuple(said(4).split("\n")))
    assert [e.id for e in part.shown_at_once()[0]] == ["e2", "e3"]
    assert part.shown_at_once()[1] == ("Line 3 of what the page says.", "Line 4 of what the page says.")
    assert len(part.elements) == 5 and part.body == said(4), "the observation still holds all of it"
    assert no_text.shown_at_once() == (no_text.elements, ())


# ── The screen ───────────────────────────────────────────────────────────────


def test_a_screen_shows_the_part_and_says_how_much_stands_around_it():
    observation = state(part=Part((100, 160), (40, 70), what="page", moves=MOVES))

    rendering = render(observation, state="list")
    lines = rendering.text.split("\n")

    assert lines[:3] == [
        "Screen: A long page",
        "At: https://desk.example/long | state: list | version 4",
        # Lines 1 to 40 of the text stand before it, and lines 71 to 200 after it.
        "Only a part of this page is shown: it holds more than a screen shows. Before this part: 100 elements "
        "and 1,191 characters of text. After it: 140 elements and 4,001 characters of text. " + MOVES,
    ]
    shown = [line for line in lines if line.startswith("[e")]
    assert shown[0] == '[e101] link "Item number 101"' and shown[-1] == '[e160] link "Item number 160"'
    assert len(shown) == 60 and (rendering.elements_shown, rendering.elements_left_out) == (60, 0)
    text = rendering.text.split("\nText:\n", 1)[1].split("\n")
    assert text[0] == "Line 41 of what the page says." and text[-1] == "Line 70 of what the page says."
    assert len(text) == 30 and rendering.whole and "not shown" not in rendering.text


def test_the_first_part_and_the_last_say_that_nothing_stands_before_or_after():
    first = render(state(part=Part((0, 50), (0, 20)))).text.split("\n")[2]
    last = render(state(part=Part((250, 300), (180, 200)))).text.split("\n")[2]
    one = render(state(elements=3, lines=0, part=Part((1, 2), (0, 0)))).text.split("\n")[2]

    assert first.startswith("Only a part of this screen is shown: it holds more than a screen shows. ")
    assert "Before this part: nothing. After it: 250 elements and " in first and first.endswith("text.")
    assert "Before this part: 250 elements and " in last and last.endswith("After it: nothing.")
    assert one.endswith("Before this part: 1 element. After it: 1 element.")


@pytest.mark.parametrize("limit", [1500, 3000, 6000, 9000])
def test_a_part_that_is_measured_for_the_screen_is_shown_whole(limit):
    """An environment measures a part with ``room_in_parts`` and ``takes``. What it measured so is what
    the screen shows: were one element cut off at the end, the next part would begin after it, and
    nobody would ever be shown it."""
    random.seed(limit)
    for _ in range(40):
        elements = [
            Element(f"e{n}", "row", "x" * random.randint(1, 60), "y" * random.randint(0, 420), n % 5 == 0)
            for n in range(random.randint(0, 120))
        ]
        body = "\n".join("z" * random.randint(1, 400) for _ in range(random.randint(0, 60)))
        lines = body.split("\n") if body else []
        whole = make_observation(
            version=random.choice([3, 12345]),
            stable=random.random() < 0.5,
            title="T" * random.randint(1, 80),
            address="https://desk.example/" + "a" * random.randint(0, 120),
            elements=elements,
            messages=["m" * random.randint(1, 200) for _ in range(random.randint(0, 3))],
            body=body,
            changing=lines[:2] if random.random() < 0.3 else (),
        )
        room = room_in_parts(whole, limit, what="page", moves=MOVES)
        first, begins = random.randint(0, len(elements)), random.randint(0, len(lines))
        last, ends, left = first, begins, room
        while True:  # elements and lines in turn, for as long as there is room
            took = False
            if last < len(elements) and takes(elements[last]) <= left:
                left -= takes(elements[last])
                last, took = last + 1, True
            if ends < len(lines) and takes(lines[ends]) <= left:
                left -= takes(lines[ends])
                ends, took = ends + 1, True
            if not took:
                break
        part = Part((first, last), (begins, ends), what="page", moves=MOVES)
        observation = make_observation(
            version=whole.version,
            stable=whole.stable,
            title=whole.title,
            address=whole.address,
            elements=elements,
            messages=whole.messages,
            body=body,
            changing=whole.changing,
            part=part,
        )

        rendering = render(observation, state="s" * random.randint(0, 40) or None, limit=limit)

        assert rendering.whole and rendering.elements_shown == last - first
        assert len(rendering.text) <= limit
        if ends > begins:
            assert rendering.text.endswith("Text:\n" + "\n".join(lines[begins:ends]))


def test_a_part_is_as_large_whatever_the_version_of_the_screen_and_whether_it_has_settled():
    """The version of a screen is written above its elements. When it went from nine to ten the line was a
    character longer, a part held one row less, and the screen that had just been shown was another one
    by the next reading: the action that was chosen on it was refused."""
    rooms = {
        room_in_parts(state(version=version, stable=stable), 6000, what="page", moves=MOVES)
        for version in (1, 9, 10, 99, 100, 123456)
        for stable in (True, False)
    }
    wholes = {
        fits(state(elements=120, lines=80, version=version, stable=stable), 6000)
        for version in (9, 10, 99999)
        for stable in (True, False)
    }

    assert len(rooms) == 1 and len(wholes) == 1
    named = state(part=Part((10, 20), (5, 9), what="page", moves=MOVES))
    assert room_in_parts(named, 6000, what="page", moves=MOVES) == next(iter(rooms)), (
        "a state that names a part already has the same room for one: its line is counted once"
    )
    assert 5200 < rooms.pop() < 5700, "most of a screen of 6,000 characters is the part's"
    assert room_in_parts(state(messages=["A message of the page."]), 6000, what="page", moves=MOVES) < (
        room_in_parts(state(), 6000, what="page", moves=MOVES)
    ), "what the page says above its elements takes its room"


def test_a_part_takes_all_the_room_that_a_screen_has_for_it_and_no_more():
    """Lines of one character fill a part to the last place. With what stands above the elements at its
    longest, a state of a long name, a version of many digits, a screen that has not settled and
    thousands of characters before the part and after it, the screen is as long as it may be: all but
    what is kept for the line that counts what was left out, and the fiftieth that is spare."""
    body = "\n".join("z" for _ in range(9999))
    for limit in (2000, 6000):
        whole = make_observation(
            version=99999999, stable=False, title="A page", address="PAGE", elements=[], body=body
        )
        room = room_in_parts(whole, limit, what="page", moves=MOVES)
        ends = 2000 + fill([2] * 9999, room, 0)
        observation = make_observation(
            version=99999999,
            stable=False,
            title="A page",
            address="PAGE",
            elements=[],
            body=body,
            part=Part((0, 0), (2000, ends), what="page", moves=MOVES),
        )

        text = render(observation, state="s" * 40, limit=limit).text

        # A part with no elements has no heading for them: ten characters that it does not use.
        most = limit - 60 - limit // 50 - len("Elements:\n")
        # Within a line of it: a line takes two characters, and the last one ends with no line end.
        assert most - 3 < len(text) <= most, f"a screen of {limit} characters"


def test_a_screen_is_whole_only_when_nothing_of_it_was_left_out():
    only_elements = render(state(elements=300, lines=0, part=Part((0, 300), (0, 0))), limit=2000)
    only_text = render(state(elements=0, lines=200), limit=2000)

    assert only_elements.elements_left_out > 0 and not only_elements.text_cut and not only_elements.whole
    assert only_text.text_cut and not only_text.elements_left_out and not only_text.whole
    assert render(state(elements=3, lines=2)).whole


def test_a_part_that_a_screen_cannot_hold_is_cut_and_counted():
    """A part that was measured for a larger screen than it is shown on: nothing is dropped without a word."""
    observation = state(part=Part((0, 300), (0, 200)))

    rendering = render(observation, limit=2000)

    assert len(rendering.text) <= 2000 and not rendering.whole
    assert rendering.elements_shown + rendering.elements_left_out == 300 and rendering.text_cut
    assert f"({rendering.elements_left_out} more elements are not shown)" in rendering.text
    assert rendering.text.endswith("(text cut off)")


def test_a_screen_with_no_part_says_nothing_of_parts():
    rendering = render(state(elements=3, lines=2))

    assert rendering.whole and "part" not in rendering.text
    assert rendering.text.split("\n")[2] == "Elements:"


def test_what_an_earlier_screen_held_is_the_part_that_it_showed():
    rows = [Element(f"e{n}", "row", str(1000 + n), f"customer {n}, open") for n in range(1, 41)]
    observation = make_observation(
        version=2,
        stable=True,
        title="Orders",
        address="ORDERS",
        elements=rows,
        body=said(30),
        part=Part((20, 22), (10, 11)),
    )

    held = what_it_held(observation, state="orders")

    assert held == (
        '"Orders" (orders): row "1021" = "customer 21, open" | row "1022" = "customer 22, open" | '
        "Line 11 of what the page says."
    )


# ── Parts that follow each other ─────────────────────────────────────────────


def test_the_lines_and_the_elements_stand_in_one_order():
    """Three lines before the first element, one between the second and the third, two at the end."""
    order = in_order([0, 0, 0, 2, 3, 3], 3)

    assert order == [
        (LINE, 0),
        (LINE, 1),
        (LINE, 2),
        (ELEMENT, 0),
        (ELEMENT, 1),
        (LINE, 3),
        (ELEMENT, 2),
        (LINE, 4),
        (LINE, 5),
    ]
    assert in_order([], 2) == [(ELEMENT, 0), (ELEMENT, 1)] and in_order([0, 0], 0) == [(LINE, 0), (LINE, 1)]
    # A line that says more elements stand before it than there are stands after the last of them: no
    # line is left out of the order, or every line after it would be taken for the one before.
    assert in_order([1, 5, 9], 2) == [(ELEMENT, 0), (LINE, 0), (ELEMENT, 1), (LINE, 1), (LINE, 2)]
    assert in_order([], 0) == []


def test_a_part_holds_as_much_as_there_is_room_for_and_one_thing_at_the_least():
    takes_each = [30, 30, 30, 500, 30, 30]

    assert fill(takes_each, 100, 0) == 3 and fill(takes_each, 90, 0) == 3 and fill(takes_each, 89, 0) == 2
    assert fill(takes_each, 100, 3) == 4, (
        "what is larger than a part is a part by itself: the next begins after it"
    )
    assert fill(takes_each, 100, 4) == 6 and fill(takes_each, 100, 6) == 6
    assert fill_back(takes_each, 100, 6) == 4 and fill_back(takes_each, 100, 4) == 3
    assert fill_back(takes_each, 100, 3) == 0 and fill_back(takes_each, 100, 0) == 0
    assert fill([], 100, 0) == 0


@pytest.mark.parametrize("seed", range(8))
def test_parts_follow_each_other_with_nothing_between_them_and_nothing_twice(seed):
    random.seed(seed)
    each = [random.randint(5, 400) for _ in range(random.randint(1, 300))]
    room = random.randint(400, 3000)

    forward, at = [], 0
    while at < len(each):
        end = fill(each, room, at)
        forward.append((at, end))
        at = end
    back, at = [], len(each)
    while at > 0:
        start = fill_back(each, room, at)
        back.append((start, at))
        at = start

    for walk in (forward, back[::-1]):
        assert walk[0][0] == 0 and walk[-1][1] == len(each)
        assert all(one[1] == next_one[0] for one, next_one in zip(walk, walk[1:]))
        assert all(end > start and sum(each[start:end]) <= max(room, each[start]) for start, end in walk)
    assert all(fill(each, room, start) > start for start in range(len(each)))


def test_where_the_application_stands_is_the_first_place_after_what_was_scrolled_past():
    assert where_it_stands([IN_VIEW, IN_VIEW, BELOW]) == 0, "nothing was scrolled past: the beginning"
    assert where_it_stands([PAST, PAST, IN_VIEW, BELOW]) == 2
    assert where_it_stands([PAST, PAST, PAST]) == 3, "all of it was: the end"
    assert where_it_stands([]) == 0
    # A bar that stays at the top however far the page is scrolled says nothing about where the page stands.
    assert where_it_stands([PINNED, PINNED, PAST, PAST, IN_VIEW, BELOW]) == 4
    assert where_it_stands([PAST, PINNED, PINNED, IN_VIEW]) == 3
    assert where_it_stands([PINNED, IN_VIEW, BELOW]) == 0 and where_it_stands([PINNED, PINNED]) == 0
    # The first such place, and not the last: something that stands above the page among what is shown.
    assert where_it_stands([PAST, IN_VIEW, PAST, IN_VIEW, BELOW]) == 1
    # What stands first and was not scrolled is no such place: the page begins with what does not scroll.
    assert where_it_stands([IN_VIEW, IN_VIEW, PAST, PAST, BELOW, BELOW]) == 4


def test_a_part_stays_for_as_long_as_the_application_shows_some_of_it():
    stands = [PAST] * 10 + [IN_VIEW] * 5 + [BELOW] * 15  # the application stands at 10

    assert still_shown(10, 20, stands) == 10
    assert still_shown(4, 14, stands) == 4, "it stands in the part: a click scrolled the page a little"
    assert still_shown(12, 22, stands) == 12, "it stands before the part and shows some of it"
    assert still_shown(0, 10, stands) == 10, "it stands at the end of the part: it shows what comes after"
    assert still_shown(0, 6, stands) == 10, "it stands beyond the part"
    assert still_shown(20, 30, stands) == 10, "it stands before the part and shows none of it"
    assert still_shown(15, 30, stands) == 10
    at_the_top = [IN_VIEW] * 5 + [BELOW] * 25
    assert still_shown(20, 30, at_the_top) == 0 and still_shown(3, 12, at_the_top) == 3
    # What is pinned is in view wherever the page stands: it does not keep a part that the page left.
    pinned = [PINNED] * 3 + [IN_VIEW] * 5 + [BELOW] * 22
    assert still_shown(20, 30, pinned) == 0


def test_the_beginning_of_a_part_is_found_again_in_a_later_reading():
    order = in_order([0, 0, 2, 2, 2, 4, 4], 4)  # L L E0 E1 L L L E2 E3 L L
    ids = ["e7", "e8", "e9", "e10"]

    at_an_element = beginning_of(order, ids, 3)
    before_an_element = beginning_of(order, ids, 5)
    in_the_last_lines = beginning_of(order, ids, 10)

    assert at_an_element == Beginning("e8", 0) and before_an_element == Beginning("e9", 2)
    assert in_the_last_lines == Beginning("e10", 1, after=True), (
        "no element follows: counted from the one before"
    )
    assert beginning_of(order, ids, 11) == Beginning("e10", 2, after=True)
    for start in range(len(order) + 1):
        assert found_again(order, ids, beginning_of(order, ids, start)) == start

    # The same state with ten more rows before it, and three more lines at its very beginning.
    later_ids = [f"n{n}" for n in range(10)] + ids
    later = in_order([0] * 3 + [at + 10 for at in [0, 0, 2, 2, 2, 4, 4]], 14)
    assert later[found_again(later, later_ids, at_an_element)] == (ELEMENT, 11)
    assert found_again(later, later_ids, before_an_element) == later.index((ELEMENT, 12)) - 2
    assert found_again(later, later_ids, in_the_last_lines) == len(later) - 1

    # Fewer lines before the element than the part began before it: no further back than those lines.
    fewer = in_order([0, 0, 2, 4, 4], 4)
    assert fewer[found_again(fewer, ids, before_an_element)] == (LINE, 2)
    assert found_again(order, ["e7", "e8", "x", "e10"], before_an_element) is None, "the element is gone"
    assert found_again(order, ["e7", "e8", "e9", "x"], in_the_last_lines) is None


def test_a_part_of_a_list_that_grows_at_its_end_stays_where_it_was():
    """A list that loads more as it is scrolled writes its new rows at its end. A part that was counted
    back from the end of everything began twenty rows later when twenty rows had come."""
    only_lines = in_order([0] * 40, 0)
    after_a_button = in_order([0] * 3 + [1] * 40, 1)

    in_the_text = beginning_of(only_lines, [], 38)
    in_the_rows = beginning_of(after_a_button, ["e1"], 30)

    assert in_the_text == Beginning(None, 38, after=True), "with no element at all: from the very beginning"
    assert found_again(in_order([0] * 60, 0), [], in_the_text) == 38
    assert in_the_rows == Beginning("e1", 26, after=True)
    assert found_again(in_order([0] * 3 + [1] * 60, 1), ["e1"], in_the_rows) == 30
    assert found_again(in_order([0] * 10, 0), [], in_the_text) == 10, "no further than there are lines"
    # An element that came after the lines the part was counted over: the part begins before it at the latest.
    with_a_button = in_order([0] * 20, 1)
    assert found_again(with_a_button, ["e9"], in_the_text) == 20 and with_a_button[20] == (ELEMENT, 0)
    assert found_again([], [], Beginning(None, 3, after=True)) == 0


def test_the_words_of_a_screen_about_its_parts_can_be_told_from_what_an_application_says():
    """The line stands above the messages, and is none of them: it is the screen's own."""
    observation = state(part=Part((0, 10), (0, 5)), messages=["Saved."])

    lines = render(observation).text.split("\n")

    assert lines[2].startswith("Only a part of this screen is shown") and lines[3:5] == [
        "Messages:",
        "- Saved.",
    ]
    assert re.fullmatch(r"\[e\d+\] link \"Item number \d+\"", lines[6])


# ── What is said after an action ─────────────────────────────────────────────


def test_a_key_that_brings_another_part_is_told_as_that():
    """A key that turns a page leaves the state as it was. With nothing said about it, a real model took
    such a key to have done nothing, and pressed it again and again."""

    def of(first: int, last: int, begins: int, ends: int, **more):
        return state(part=Part((first, last), (begins, ends), what="page"), **more)

    one, two, three = of(0, 100, 0, 50), of(100, 200, 50, 90), of(200, 300, 90, 200)

    assert what_changed(one, two, None, same_state=True) == "The next part of the page is shown now. "
    assert what_changed(two, three, None, same_state=True) == "The last part of the page is shown now. "
    assert what_changed(three, two, None, same_state=True) == "The part before is shown now. "
    assert what_changed(two, one, None, same_state=True) == "The first part of the page is shown now. "
    # A link that leads to a place on the same page, and what stands there is neither the next part nor the
    # one before.
    assert what_changed(one, of(150, 250, 60, 120), None, same_state=True) == (
        "A later part of the page is shown now. "
    )
    assert what_changed(three, of(120, 180, 60, 80), None, same_state=True) == (
        "An earlier part of the page is shown now. "
    )
    assert what_changed(one, of(0, 100, 0, 50), None, same_state=True) == "The screen did not change. "
    assert what_changed(one, two, None, same_state=False) == "", "the name of the new state says it"
    assert what_changed(one, of(100, 200, 50, 90, messages=["Saved."]), None, same_state=True) == "", (
        "a new message is told by the rest of the line"
    )
    # The page of an environment that calls it something else, and one that grew while the key was pressed.
    assert what_changed(
        state(part=Part((0, 100), (0, 50))), state(part=Part((100, 200), (50, 90))), None, same_state=True
    ) == ("The next part of the screen is shown now. ")
    assert what_changed(
        two, state(elements=330, part=Part((200, 330), (90, 200), what="page")), None, same_state=True
    ) == ("The last part of the page is shown now. ")


def test_a_part_that_begins_where_it_began_is_the_same_part_whatever_it_holds_now():
    """A list loaded more rows while a key was pressed, and the part that is shown holds the first of
    them. That is told as what it is, a change of what the page holds, and not as another part: the
    screen did not move."""
    before = state(elements=300, part=Part((200, 300), (90, 200), what="page"))
    grown = state(elements=330, part=Part((200, 320), (90, 200), what="page"))

    assert what_changed(before, grown, None, same_state=True).startswith(
        'Changed: new: [e301] link "Item number 301"; new: [e302] link "Item number 302"; '
    )
    shorter = state(elements=300, part=Part((200, 290), (90, 180), what="page"))
    assert what_changed(before, shorter, None, same_state=True) == "", (
        "the page holds what it held: the rest of the line says the rest"
    )
    # The part holds what it held, and more stands after it than did: only that is said.
    full = state(elements=300, lines=200, part=Part((100, 200), (50, 90), what="page"))
    loaded = state(elements=320, lines=230, part=Part((100, 200), (50, 90), what="page"))
    assert (
        what_changed(full, loaded, None, same_state=True) == "More of the page stands after this part now. "
    )
    assert what_changed(loaded, full, None, same_state=True).startswith("Changed: gone: link"), (
        "less, not more"
    )


def test_a_state_that_begins_or_ceases_to_be_shown_in_parts_is_told_by_what_changed_in_it():
    whole = state(elements=3, lines=2)
    grown = state(elements=300, lines=2, part=Part((0, 100), (0, 2)))

    assert what_changed(whole, grown, None, same_state=True).startswith("Changed: new: [e4] link")
    assert what_changed(grown, whole, None, same_state=True).startswith("Changed: gone: link")
