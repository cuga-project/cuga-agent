"""A page that holds more than a screen shows, and the keys that move through it.

A screen has a limit. Of a page with five hundred links a model was shown the first hundred and thirty,
whatever it did: the rest was counted, and no key brought it. Of a list of three hundred orders it was shown
the first twenty-one. Text that a screen had no room for was cut off, and a block that said more than a line
was read as its first four hundred characters. Now such a page is shown part by part: a part is the
elements and the text of one stretch of the page, as much as a screen holds, and the keys that turn the
page show the next part and the one before, each beginning exactly where the other ends. The pages are the
test desk's, on a local port: nothing here needs a model or CUGA's server.
"""

from __future__ import annotations

import re
from typing import Any, List

import pytest

from cuga.backend.computer_use import Action, render
from cuga.backend.computer_use.parts import BELOW, IN_VIEW, PAST
from cuga.backend.computer_use.web import _DOWN, _REACHED

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

KEYS = "The keys page_down and page_up show the next part and the one before, and end shows the last."


def press(key: str) -> Action:
    return Action("press", {"key": key})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


def many(web: Web, what: str = "links", more: str = "", **options):
    app = web.app()
    return app, web.environment(app, path=f"/many?what={what}{more}", sign_in=None, **options)


def names(observation) -> List[str]:
    """What the elements of the part that is shown are called."""
    return [one.name for one in observation.shown_at_once()[0]]


def said(observation) -> List[str]:
    """The lines of the text of the part that is shown."""
    return list(observation.shown_at_once()[1])


async def through(environment, page, key: str = "page_down", most: int = 80) -> List[Any]:
    """Every screen from ``page`` on, pressing ``key`` until it changes nothing."""
    screens = [page]
    for _ in range(most):
        after = await do(environment, screens[-1], press(key))
        if after.version == screens[-1].version:
            return screens
        screens.append(after)
    raise AssertionError(f"{key} still changed the screen after {most} times")


def around(observation) -> str:
    """What the screen says of the part that it shows: the third line of its text."""
    return render(observation).text.split("\n")[2]


async def at_the_top(environment, selector: str = "html") -> int:
    return await environment._page.evaluate(  # noqa: SLF001 - the page itself, as a person sees it
        "(selector) => Math.round(document.querySelector(selector).scrollTop)", selector
    )


# ── Every element and every line is shown, once ──────────────────────────────


async def test_a_page_with_more_elements_than_a_screen_shows_is_shown_part_by_part(web: Web):
    _, environment = many(web)

    first = await environment.open()
    screens = await through(environment, first)

    assert len(first.elements) == 501, "the observation holds all of the page, for code that looks for one"
    assert first.part is not None and first.part.elements[0] == 0 and first.part.what == "page"
    assert first.messages == (), "that a part is shown is the screen's own word, and no message of the page"
    assert around(first) == (
        "Only a part of this page is shown: it holds more than a screen shows. Before this part: nothing. "
        f"After it: {501 - len(names(first))} elements. " + KEYS
    )
    shown = [name for screen in screens for name in names(screen)]
    assert shown == [f"Item number {n}" for n in range(1, 501)] + ["Contact us"], (
        "every element is shown, each on one screen, in the order of the page"
    )
    assert 3 <= len(screens) <= 5 and [screen.version for screen in screens] == list(
        range(first.version, first.version + len(screens))
    )
    for screen in screens:
        written = render(screen)
        assert written.whole and len(written.text) <= 6000, "a part is what a screen holds"
    assert around(screens[-1]).endswith(f"After it: nothing. {KEYS}")
    assert said(first) == ["The list holds 500 items."] and said(screens[-1]) == []


async def test_page_up_shows_the_part_before_and_ends_where_this_one_begins(web: Web):
    _, environment = many(web)
    first = await environment.open()
    second = await do(environment, first, press("page_down"))
    third = await do(environment, second, press("page_down"))

    back = await do(environment, third, press("page_up"))
    top = await do(environment, back, press("page_up"))
    same = await do(environment, top, press("page_up"))

    assert back.part.elements[1] == third.part.elements[0], "nothing between the two, and nothing twice"
    assert back.part.elements[1] - back.part.elements[0] >= len(names(second)) - 1
    assert top.part == first.part and top.digest == first.digest and top.version > back.version
    assert same.version == top.version, "at its beginning, the key changes nothing"


async def test_the_end_key_shows_the_last_part_and_as_much_of_it_as_a_screen_holds(web: Web):
    _, environment = many(web)
    first = await environment.open()

    end = await do(environment, first, press("end"))
    before = await do(environment, end, press("page_up"))
    again = await do(environment, before, press("end"))
    same = await do(environment, again, press("end"))

    # Not what was left over after the parts before it: a whole screen, counted back from the end.
    assert names(end)[-1] == "Contact us" and len(names(end)) > 170 and len(render(end).text) > 5500
    assert around(end).startswith(
        "Only a part of this page is shown: it holds more than a screen shows. Before this part: "
        f"{501 - len(names(end))} elements and 25 characters of text. After it: nothing."
    )
    assert before.part.elements[1] == end.part.elements[0]
    assert again.part == end.part and same.version == again.version, "at its end, the key changes nothing"
    assert await at_the_top(environment) > 5000, "the page itself was taken to its end"


async def test_a_list_of_three_hundred_orders_is_read_through(web: Web):
    """Each row says a few sentences, so a screen holds some twenty of them: the window of the browser
    shows fewer. A page that was turned by the height of that window would show rows twice."""
    _, environment = many(web, "table")

    first = await environment.open()
    screens = await through(environment, first)

    rows = [name for screen in screens for name in names(screen) if re.fullmatch(r"\d{5}", name)]
    buttons = [name for screen in screens for name in names(screen) if name.startswith("Cancel (")]
    assert rows == [str(70000 + n) for n in range(1, 301)]
    assert buttons == [f"Cancel ({70000 + n})" for n in range(1, 301)]
    assert (
        said(screens[-1])[-1] == "Total: 300 orders." and "Total: 300 orders." not in first.shown_at_once()[1]
    )
    assert "Total: 300 orders." in first.body, "the observation holds all of the text, for code that reads it"
    assert 12 <= len(screens) <= 24
    for one, next_one in zip(screens, screens[1:]):
        assert (
            next_one.part.elements[0] == one.part.elements[1] and next_one.part.lines[0] == one.part.lines[1]
        )


async def test_a_window_that_shows_more_than_a_screen_holds_is_shown_in_parts_all_the_same(web: Web):
    """Very many small links: one window of the browser shows more of them than a screen holds. A key that
    turned the page by the height of the window left out the ones that the screen had no room for."""
    _, environment = many(web, "grid")

    first = await environment.open()
    in_the_window = await environment._page.evaluate(  # noqa: SLF001
        "() => Array.from(document.querySelectorAll('a')).filter((a) => a.getBoundingClientRect().top < innerHeight).length"
    )
    screens = await through(environment, first)

    assert in_the_window > len(names(first)) > 100, "the window shows more links than the first screen does"
    assert [name for screen in screens for name in names(screen)] == [f"i{n}" for n in range(1, 901)]
    assert said(screens[-1]) == ["The grid ends."]


async def test_a_column_beside_another_is_read_to_its_end_and_then_the_other(web: Web):
    """Two columns stand side by side and the page scrolls both. In the order of the page one comes first."""
    _, environment = many(web, "columns")

    first = await environment.open()
    screens = await through(environment, first)

    links = [name for screen in screens for name in names(screen)]
    rows = [line for screen in screens for line in said(screen) if line.startswith("Row ")]
    assert links == [f"Topic {n}" for n in range(1, 151)] + [
        f"More about row {n}" for n in range(10, 201, 10)
    ]
    assert [int(re.match(r"Row (\d+) ", row).group(1)) for row in rows] == list(range(1, 201))
    assert said(screens[-1])[-1] == "Both columns end."


async def test_a_long_form_is_shown_with_the_button_that_sends_it(web: Web):
    """What can be typed into was kept first when a screen was cut, and the button that sends a long form
    was among what was left out: a form that could be filled in and not sent."""
    _, environment = many(web, "form", "&count=260")
    first = await environment.open()

    screens = await through(environment, first)
    last = element(screens[-1], "field", "Field 260")
    typed = await do(environment, screens[-1], Action("type", {"element": last, "text": "x"}))

    assert first.part is not None and len(screens) >= 2
    fields = [f"Field {n}" for n in range(1, 261)]
    assert [name for screen in screens for name in names(screen)] == [*fields, "Save"]
    assert names(typed) == names(screens[-1]) and typed.part == screens[-1].part
    assert [one.value for one in typed.elements if one.name == "Field 260"] == ["x"]


# ── The text ─────────────────────────────────────────────────────────────────


async def test_a_block_that_says_more_than_a_line_is_read_as_several_lines(web: Web):
    """A paragraph that runs on, and a record that is one block of four hundred lines. Each was read as
    one line, cut where a line ends: the rest was read by nobody."""
    _, environment = many(web, "record")

    page = await environment.open()
    screens = await through(environment, page)

    lines = page.body.split("\n")
    paragraph = [line for line in lines if "The paragraph that runs on" in line]
    assert len(paragraph) >= 5 and all(len(line) <= 400 for line in lines)
    assert " ".join(paragraph) == " ".join(
        f"The paragraph that runs on is told here in sentence {k}, at some length." for k in range(1, 41)
    ), "cut between two words, and nothing is lost"
    record = [line for line in lines if re.match(r"\d{4} ", line)]
    assert record == [
        f"{n:04d} The record of order {70000 + n}, kept as it was written." for n in range(1, 401)
    ], "in text that is kept as it was written, a new line is a new line"
    assert [line for screen in screens for line in said(screen)] == lines, "and every line is shown, once"
    assert lines[-1] == "End of the record." and len(screens) >= 4
    assert [one.name for one in page.elements] == ["Kept by"] and around(page).startswith(
        "Only a part of this page is shown: it holds more than a screen shows. Before this part: nothing. "
        "After it: "
    )
    assert re.search(r"After it: [\d,]+ characters of text\. ", around(page))


async def test_the_elements_and_the_text_of_a_part_are_those_of_one_stretch_of_the_page(web: Web):
    """The links of a part are the links in the paragraphs that the part shows. A screen that showed the
    first links of a page beside the first words of it showed the links of paragraphs it did not show."""
    _, environment = many(web, "article")

    first = await environment.open()
    screens = await through(environment, first)

    assert len(screens) >= 3
    for screen in screens[1:-1]:
        of_links = {int(n) for name in names(screen) for n in re.findall(r"of section (\d+)$", name)}
        of_text = {
            int(n) for line in said(screen) for n in re.findall(r"^Paragraph \d of section (\d+)\.", line)
        }
        assert of_links and of_links <= of_text | {min(of_text) - 1}, (
            "a link stands in a paragraph of the part, or in the one that the part begins in the middle of"
        )
    everything = [line for screen in screens for line in said(screen)]
    assert everything == first.body.split("\n") and everything[-1] == "The article ends."
    assert [name for screen in screens for name in names(screen)] == [one.name for one in first.elements]


async def test_a_page_that_a_screen_shows_whole_is_turned_all_the_same(web: Web):
    """Nothing says that only a part is shown, and nothing more is there to show. The keys turn the page
    itself all the same, for what a page does when it is scrolled, and the same screen comes back. This
    page notes on itself how far it is scrolled: it changes with every turn, and reads as it did."""
    app = web.app()
    environment = web.environment(app, path="/long?lines=40&marks=1", sign_in=None)
    page = await environment.open()

    down = await do(environment, page, press("page_down"))
    there = await at_the_top(environment)
    up = await do(environment, down, press("page_up"))
    back = await at_the_top(environment)
    end = await do(environment, up, press("end"))

    assert page.part is None and "Only a part" not in render(page).text
    assert down.version == page.version and up.version == page.version and end.version == page.version
    assert there > 400 and 0 < there - back < 720, "down, and a page of the window up again"
    assert await at_the_top(environment) == there, "the key that goes on took the page to its end"


async def test_a_page_that_reads_otherwise_when_it_is_scrolled_is_turned_a_page_at_a_time(web: Web):
    """A page that a screen shows whole, and that says something else after every turn: a list that holds
    only the rows in view does, and here a bar that says how far the page is scrolled. Turned on to its
    end at one press, such a list would show its last rows and none of those between."""
    _, environment = many(web, "links", "&count=30&fixed=1&where=1&tail=1")
    page = await environment.open()

    down = await do(environment, page, press("page_down"))
    one = await at_the_top(environment)
    further = await do(environment, down, press("page_down"))
    two = await at_the_top(environment)

    assert page.part is None and "At the top." in page.body
    assert 500 < one < 720 and "Scrolled 6 down." in down.body, "one page of the window, and no further"
    assert 1100 < two < 1400 and further.version == down.version + 1


# ── The page itself is turned along ──────────────────────────────────────────


@pytest.mark.parametrize("more", ["", "&marks=1"])
async def test_the_page_is_turned_to_what_the_screen_shows(web: Web, more):
    """A person who watches sees what the screen shows, and a list that loads more when it is scrolled is
    scrolled. What begins the part stands at the top of the window: also on a page that notes on itself
    how far it is scrolled, which changes while the rest of a part is brought through the window."""
    _, environment = many(web, "links", more)
    first = await environment.open()

    second = await do(environment, first, press("page_down"))
    at_its_top = await environment._page.evaluate(  # noqa: SLF001
        """() => Array.from(document.querySelectorAll('li a')).find((a) => a.getBoundingClientRect().bottom > 1).textContent"""
    )
    third = await do(environment, second, press("page_down"))
    then = await environment._page.evaluate(  # noqa: SLF001
        """() => Array.from(document.querySelectorAll('li a')).find((a) => a.getBoundingClientRect().bottom > 1).textContent"""
    )

    assert at_its_top == names(second)[0] and await at_the_top(environment) > 1000
    assert then == names(third)[0] and third.part.elements[0] == second.part.elements[1]


async def test_a_page_that_does_not_change_while_it_is_turned_is_not_read_on_the_way(web: Web):
    """Whether a page wrote something while the rest of a part was brought through the window is known
    when the page has settled, and that takes a reading and a wait. A page that did not change at all
    wrote nothing: it is not read for that, at every page of the way."""
    _, environment = many(web, "links")
    first = await environment.open()
    read, quiet = [], environment._read_quiet  # noqa: SLF001

    async def counted(limit):
        read.append(limit)
        return await quiet(limit)

    environment._read_quiet = counted  # noqa: SLF001 - how many times the page is read on the way
    second = await do(environment, first, press("page_down"))

    assert second.part.elements[0] == first.part.elements[1] and read == []


async def test_a_page_is_turned_no_further_than_it_goes(web: Web):
    """At its end a page is not turned again and again: the first turn that moves nothing is the last."""
    app = web.app()
    environment = web.environment(app, path="/long?lines=40", sign_in=None)
    page = await environment.open()
    turns, turn = [], environment._scroll  # noqa: SLF001

    async def counted(by):
        turns.append(by)
        return await turn(by)

    environment._scroll = counted  # noqa: SLF001 - how many times the page is asked to turn
    await do(environment, page, press("page_down"))

    assert 2 <= len(turns) <= 3, "to the end of a page of two windows, and the one turn that moved nothing"


async def test_a_box_that_scrolls_by_itself_is_read_through_the_same_way(web: Web):
    """The page of many applications does not scroll: a part of it does."""
    _, environment = many(web, "table", "&how=box")
    first = await environment.open()

    screens = await through(environment, first)

    rows = [name for screen in screens for name in names(screen) if re.fullmatch(r"\d{5}", name)]
    assert rows == [str(70000 + n) for n in range(1, 301)]
    assert await at_the_top(environment, "#box") > 5000 and await at_the_top(environment) == 0


async def test_a_page_that_asks_to_be_scrolled_slowly_is_turned_at_once(web: Web):
    """Many pages ask the browser to scroll them slowly, so that a person sees where the page goes."""
    _, environment = many(web, "links", "&smooth=1")
    first = await environment.open()

    second = await do(environment, first, press("page_down"))
    there = await at_the_top(environment)
    later = await environment.wait(timeout=1.0)

    assert there > 1000 and later.version == second.version and await at_the_top(environment) == there


async def test_a_key_that_turns_the_page_does_not_reach_what_holds_the_cursor(web: Web):
    """A key of the keyboard goes to whatever holds the cursor. In a field of several lines it moves the
    cursor and the page stays. In a choice, on Linux, it changes what is chosen, and the page learns of a
    change that nobody asked for: by a key that counts as changing nothing."""
    app = web.app()
    environment = web.environment(app, path="/long", sign_in=None)
    page = await environment.open()
    typed = await do(
        environment, page, Action("type", {"element": element(page, "field", "Remark"), "text": "one\ntwo"})
    )
    on_the_choice = await do(environment, typed, press("tab"))

    down = await do(environment, on_the_choice, press("page_down"))
    up = await do(environment, down, press("page_up"))

    held = await environment._page.evaluate("() => document.activeElement.name")  # noqa: SLF001
    assert held == "order", "the choice holds the cursor"
    assert down.part.lines[0] == on_the_choice.part.lines[1] > 0, "the next part is shown"
    assert [e.value for e in up.elements if e.name == "Order"] == ["oldest first"], "the choice was changed"
    assert [e.value for e in up.elements if e.name == "Remark"] == ["one\ntwo"] and up.part.lines[0] == 0


async def test_a_list_that_loads_more_as_it_is_scrolled_shows_the_rows_that_it_loaded(web: Web):
    """The rows that a list loads stand at its end. At the last part of a page the keys take the page to
    its end, so the list loads, and the screen says that more stands after what it shows."""
    app = web.app()
    environment = web.environment(app, path="/endless?wide=1", sign_in=None)
    page = await environment.open()

    def rows(observation):
        return [int(n) for line in said(observation) for n in re.findall(r"^Row (\d+):", line)]

    more = await do(environment, page, press("end"))
    most = await do(environment, more, press("end"))
    at_its_end = await do(environment, most, press("end"))
    same = await do(environment, at_its_end, press("end"))

    assert rows(page) == list(range(1, 21)) and page.part is None, "twenty rows are what a screen holds"
    assert (
        rows(more)[-1] == 40
        and "40 rows" in said(more)
        and around(more).endswith(f"After it: nothing. {KEYS}")
    )
    assert rows(most)[-1] == 60 and "No more rows." in said(most)
    assert rows(at_its_end) == rows(most) and same.version == at_its_end.version == most.version, (
        "at its end, the key changes nothing"
    )
    assert [int(n) for n in re.findall(r"^Row (\d+):", most.body, flags=re.M)] == list(range(1, 61))


async def test_page_down_on_a_page_that_a_screen_shows_whole_loads_a_list_and_then_shows_its_parts(web: Web):
    """Twenty rows are what a screen holds. The key scrolls the page, the list loads twenty more, and now
    the page is shown in parts: from where it stands, so that no row is left out on the way."""
    app = web.app()
    environment = web.environment(app, path="/endless?wide=1", sign_in=None)
    page = await environment.open()

    screens = await through(environment, page)

    assert page.part is None and "20 rows" in said(page) and screens[1].part is not None
    assert "No more rows." in said(screens[-1]) and len(screens) >= 3
    rows = [int(n) for screen in screens for line in said(screen) for n in re.findall(r"^Row (\d+):", line)]
    assert sorted(set(rows)) == list(range(1, 61)), "every row was shown on the way"


async def test_page_down_at_the_last_part_takes_the_page_to_its_end_so_that_a_list_loads(web: Web):
    """The last part of a page may be longer than the window of the browser: its end is then not in view,
    and a list that loads more when its end is reached loaded nothing. A model that is shown the last
    part presses the key that goes on, and the page is taken to its end."""
    app = web.app()
    app.rows = 100
    environment = web.environment(app, path="/endless?wide=1&first=60", sign_in=None)
    page = await environment.open()

    def rows(observation):
        return [int(n) for line in said(observation) for n in re.findall(r"^Row (\d+):", line)]

    last = await do(environment, page, press("page_down"))
    asked_before = [path for _, path in app.requests if path.startswith("/endless/more")]
    grown = await do(environment, last, press("page_down"))
    next_one = await do(environment, grown, press("page_down"))

    assert rows(page)[0] == 1 and rows(last)[0] == rows(page)[-1] + 1 and rows(last)[-1] == 60
    assert around(last).endswith(f"After it: nothing. {KEYS}") and asked_before == [], (
        "the end of the last part is further down than the window shows: nothing was loaded yet"
    )
    assert rows(grown)[0] == 61, "the screen goes on with what the list loaded: no row is shown twice"
    assert "80 rows" in grown.body and rows(grown)[-1] == 80
    assert rows(next_one)[0] == 81, "and so it does at the next press"


# ── Where a part begins when the page was scrolled by something else ─────────


async def test_a_link_that_leads_to_a_place_on_the_same_page_shows_that_place(web: Web):
    """A list of sections at the top of an article, and each entry leads to its section. The page went
    there and the screen stayed where it was: the address had changed, and nothing else."""
    _, environment = many(web, "article")
    first = await environment.open()

    seventh = await do(environment, first, Action("click", {"element": element(first, "link", "Section 7")}))
    top = await do(
        environment, seventh, Action("click", {"element": element(seventh, "link", "Back to the top")})
    )

    assert seventh.address.endswith("#s7") and said(seventh)[0] == "Section 7"
    assert names(seventh)[0] == "Link 1 of paragraph 1 of section 7"
    assert "Before this part: " in around(seventh) and "Before this part: nothing" not in around(seventh)
    assert (
        top.part.elements[0] == 0 and top.part.lines[0] == 0 and said(top)[0] == "An article of 12 sections."
    )


async def test_a_bar_that_stays_at_the_top_says_nothing_about_where_the_page_stands(web: Web):
    """Its links are in view however far the page is scrolled: they were not scrolled past, and they are
    not where the page stands either."""
    _, environment = many(web, "article", "&fixed=1")
    first = await environment.open()

    ninth = await do(environment, first, Action("click", {"element": element(first, "link", "Section 9")}))

    assert names(first)[:3] == ["To the list", "Help", "All items"], (
        "the bar is read where the page writes it"
    )
    assert said(ninth)[0] == "Section 9" and not {"To the list", "Help"} & set(names(ninth)), (
        "a link before the bar was scrolled past, and the bar after it was not: the page does not stand there"
    )
    assert {"Help", "All items"} <= {one.name for one in ninth.elements}, "it can still be clicked, by its id"


async def test_a_page_that_is_opened_at_a_place_is_shown_from_that_place(web: Web):
    app = web.app()
    environment = web.environment(app, path="/many?what=article#s5", sign_in=None)

    page = await environment.open()

    assert said(page)[0] == "Section 5" and names(page)[0] == "Link 1 of paragraph 1 of section 5"


async def test_a_link_to_a_place_in_a_box_that_scrolls_by_itself_shows_that_place(web: Web):
    _, environment = many(web, "article", "&how=box")
    first = await environment.open()

    eighth = await do(environment, first, Action("click", {"element": element(first, "link", "Section 8")}))

    assert said(eighth)[0] == "Section 8" and await at_the_top(environment, "#box") > 1000


async def test_a_click_on_something_in_the_part_leaves_the_part_where_it_is(web: Web):
    """A click brings its target into view first, and that scrolls the page. The screen is still the one
    that was read: were it to begin somewhere else after every click, nothing on it would stay in place."""
    _, environment = many(web, "table")
    first = await environment.open()
    second = await do(environment, first, press("page_down"))
    low = [one for one in second.shown_at_once()[0] if one.role == "button"][-1]
    before = await at_the_top(environment)

    clicked = await do(environment, second, Action("click", {"element": low.id}))
    high = [one for one in clicked.shown_at_once()[0] if one.role == "button"][0]
    again = await do(environment, clicked, Action("click", {"element": high.id}))

    assert await at_the_top(environment) != before, "the click scrolled the page"
    assert clicked.part == second.part and again.part == second.part
    assert clicked.messages == (f"Asked to cancel {low.name[8:13]}.",)
    assert again.messages == (f"Asked to cancel {high.name[8:13]}.",)


async def test_an_action_on_what_stands_outside_the_part_shows_where_that_is(web: Web):
    """An element keeps its id, so one that was read on an earlier part can be acted on from a later one.
    The page goes there, and so does the screen: what was typed is seen."""
    _, environment = many(web, "table")
    first = await environment.open()
    find = element(first, "field", "Find")
    far = await do(environment, await do(environment, first, press("page_down")), press("page_down"))

    typed = await do(environment, far, Action("type", {"element": find, "text": "70200"}))

    assert "Find" not in names(far) and names(typed)[0] == "Find"
    assert [one.value for one in typed.shown_at_once()[0] if one.name == "Find"] == ["70200"]
    assert typed.part == first.part


async def test_the_part_stays_while_nothing_is_done(web: Web):
    """Reading a page again changes nothing: the same part, the same version."""
    _, environment = many(web, "article")
    first = await environment.open()
    third = await do(environment, await do(environment, first, press("page_down")), press("page_down"))

    again = await environment.observe()
    waited = await environment.wait(timeout=0.3)

    assert again.part == third.part and again.version == third.version == waited.version


# ── With what else a page may hold ───────────────────────────────────────────


async def test_a_page_with_a_clock_is_shown_in_parts_that_stay(web: Web):
    """A line that changes by itself takes the same room whatever it says at the moment."""
    app = web.app(clock_ms=40)
    environment = web.environment(app, path="/many?what=links", sign_in=None)
    first = await environment.open()

    second = await do(environment, first, press("page_down"))
    later = await environment.wait(timeout=0.4)
    last = await through(environment, later)

    assert later.version == second.version and later.part == second.part
    assert second.changing and second.changing[0].startswith("Time on the server: ")
    assert said(last[-1])[-1].startswith("Time on the server: ")
    shown = [name for screen in (first, *last) for name in names(screen)]
    assert shown == [f"Item number {n}" for n in range(1, 501)] + ["Contact us"]


async def test_what_a_frame_holds_is_shown_in_parts_with_the_page_around_it(web: Web):
    app = web.app()
    environment = web.environment(app, path="/frames?what=from&at=/many%3Fcount%3D300", sign_in=None)

    first = await environment.open()
    screens = await through(environment, first)

    shown = [name for screen in screens for name in names(screen)]
    assert [name for name in shown if name.startswith("Item number")] == [
        f"Item number {n}" for n in range(1, 301)
    ]
    assert "Contact us" in shown and len(screens) >= 2 and len(shown) == len(set(shown))


async def test_a_page_whose_sections_are_written_when_they_come_into_view_is_read_through(web: Web):
    """Many pages write what stands further down only when it is scrolled into view. A part of a page may
    be longer than the window of the browser: were the page taken from the beginning of one part to the
    beginning of the next, what stands between would never be in view, and never be written. So the
    rest of a part is brought through the window before the part is left, and where the page writes
    something on the way, the part is shown again as it is then."""
    _, environment = many(web, "article", "&later=1&count=16")

    first = await environment.open()
    screens = await through(environment, first, most=120)

    assert first.part is not None, "sixteen sections told in short are more than a screen holds"
    text = [line for screen in screens for line in said(screen)]
    never = [
        n for n in range(1, 17) if not any(line.startswith(f"Paragraph 3 of section {n}.") for line in text)
    ]
    assert never == [], "what these sections say was never shown"
    assert text[-1] == "The article ends."
    links = [name for screen in screens for name in names(screen) if name.startswith("Link 1 of paragraph 2")]
    assert sorted(set(links), key=links.index) == [
        f"Link 1 of paragraph 2 of section {n}" for n in range(1, 17)
    ]


async def test_a_link_to_a_place_on_a_page_that_is_scrolled_slowly_shows_that_place(web: Web):
    """Many pages ask the browser to scroll them slowly. The page is on its way for half a second after
    the click: read in the middle of that, it stands at neither place, and a moment later the screen that
    was read is no longer what the page shows."""
    _, environment = many(web, "article", "&smooth=1")
    first = await environment.open()

    eighth = await do(environment, first, Action("click", {"element": element(first, "link", "Section 8")}))
    later = await environment.wait(timeout=1.5)
    last = await do(environment, later, Action("click", {"element": element(later, "link", "Section 12")}))

    assert said(eighth)[0] == "Section 8", "the page was read before it had arrived"
    assert later.version == eighth.version and later.part == eighth.part
    # The last section cannot be brought to the top of the window: the page ends first. The screen shows
    # the page from where it stands then, and the section is on it.
    assert "Section 12" in said(last) and said(last)[-1] == "The article ends."


async def test_going_back_to_a_page_shows_it_where_it_was_left(web: Web):
    """The browser brings a page back as it was left: scrolled to where it was. That is where it stands."""
    _, environment = many(web, "article")
    first = await environment.open()
    ninth = await do(environment, first, Action("click", {"element": element(first, "link", "Section 9")}))
    link = element(ninth, "link", "Link 1 of paragraph 1 of section 9")

    away = await do(environment, ninth, Action("click", {"element": link}))
    back = await do(environment, away, Action("back", {}))

    assert away.title == "Order desk: one item" and away.part is None
    assert back.address.endswith("#s9") and said(back)[0] == "Section 9"


async def test_a_bar_that_says_how_far_the_page_is_scrolled_does_not_hold_the_part(web: Web):
    """The words of such a bar are other words whenever the page is scrolled. The page holds no more than
    it did: nothing was written that a part could miss, and one press of the key shows the next part."""
    _, environment = many(web, "links", "&fixed=1&where=1")
    first = await environment.open()

    second = await do(environment, first, press("page_down"))

    assert second.part.elements[0] == first.part.elements[1] > 100
    assert "Scrolled " in second.body and "At the top." in first.body


async def test_a_page_that_writes_something_every_time_it_is_scrolled_is_read_through_all_the_same(web: Web):
    """Where a page writes more while a part is brought through the window, the part is shown again. A
    page that writes a line whenever it is scrolled would be shown its first part for good: a part is
    shown again a few times, and then it is left. At its end such a page goes on growing, as a list
    does that never ends: the key goes on changing it."""
    _, environment = many(web, "links", "&restless=1")
    screens = [await environment.open()]

    for _ in range(20):
        screens.append(await do(environment, screens[-1], press("page_down")))

    shown = [name for screen in screens for name in names(screen)]
    assert sorted(set(shown), key=shown.index) == [f"Item number {n}" for n in range(1, 501)] + ["Contact us"]
    again = [one.part.elements[0] == other.part.elements[0] for one, other in zip(screens, screens[1:])]
    assert again[:4] == [True, True, True, False], "the first part was shown again three times, and then left"
    assert "Scrolled, for time 1." in screens[1].body and "Scrolled, for time 1." not in screens[0].body


async def test_a_list_that_loads_more_at_its_end_is_read_through_with_one_press_for_each_part(web: Web):
    """What such a list loads stands after the part that is shown. The part holds what it held: it is not
    shown again for that, and the next press shows the next part. Shown again, every part of a list
    that never ends took four presses."""
    app = web.app()
    app.rows = 200
    environment = web.environment(app, path="/endless?wide=1&first=60", sign_in=None)
    first = await environment.open()

    screens = await through(environment, first)

    rows = [int(n) for screen in screens for line in said(screen) for n in re.findall(r"^Row (\d+):", line)]
    assert rows == list(range(1, 201)), "every row, once: no part was shown a second time"
    assert "No more rows." in said(screens[-1]) and len(screens) <= 9


async def test_a_button_that_takes_the_page_to_a_place_slowly_shows_that_place(web: Web):
    """A script may ask for the same: the page is taken there at once."""
    _, environment = many(web, "article", "&smooth=1")
    first = await environment.open()

    ninth = await do(
        environment, first, Action("click", {"element": element(first, "button", "Go to section 9")})
    )
    there = await at_the_top(environment)
    later = await environment.wait(timeout=0.6)

    assert said(ninth)[0] == "Section 9" and there > 1000
    assert await at_the_top(environment) == there and later.version == ninth.version


async def test_a_name_and_what_it_stands_for_is_a_field_only_where_that_is_short(web: Web):
    """A list of names and what each stands for shows an order: its number, its state. A page that explains
    things is written the same way, and what a name stands for is paragraphs there. As what a field
    holds, that was shown by its beginning and its end, and no key brought the rest."""
    _, environment = many(web, "record")

    page = await environment.open()
    screens = await through(environment, page)

    assert [(one.role, one.name, one.value) for one in page.elements] == [
        ("field", "Kept by", "The order desk")
    ]
    lines = page.body.split("\n")
    at = lines.index("What it is for")
    told = " ".join(lines[at + 1 : at + 6])
    assert told.startswith("What the record is for is told here in sentence 1, at some length.")
    for about in ("What the record is for", "Who may read the record"):
        assert all(
            f"{about} is told here in sentence {k}, at some length." in " ".join(lines) for k in range(1, 13)
        )
    assert [line for screen in screens for line in said(screen)] == lines


async def test_a_page_that_asks_to_be_scrolled_slowly_is_scrolled_at_once_whoever_asks(web: Web):
    """By a rule of its style or by what its script asks for. A page that is on its way for half a second
    is read in the middle of that, standing at neither place."""
    _, environment = many(web, "article", "&smooth=1")
    await environment.open()

    at_once = await environment._page.evaluate(  # noqa: SLF001 - the page itself
        """() => {
          const asked = [];
          window.scrollTo({top: 900, behavior: 'smooth'}); asked.push(Math.round(scrollY));
          window.scrollBy({top: 300, behavior: 'smooth'}); asked.push(Math.round(scrollY));
          document.getElementById('s5').scrollIntoView({behavior: 'smooth'});
          asked.push(Math.round(document.getElementById('s5').getBoundingClientRect().top));
          window.scrollTo(0, 0); asked.push(Math.round(scrollY));
          document.documentElement.scrollTo({top: 400}); asked.push(Math.round(scrollY));
          return asked;
        }"""
    )

    assert at_once == [900, 1200, 0, 0, 400], "each of them had moved the page by the time it returned"


@pytest.mark.parametrize("button, section", [("Glide to section 7", 7), ("Slide to section 5", 5)])
async def test_a_script_that_moves_the_page_a_little_with_every_frame_is_waited_for(
    web: Web, button, section
):
    """The script of an older page moves the page itself, frame by frame, and nothing tells the browser
    where the page is going. It begins slowly: after several frames the page has not moved by a point.
    The page is on its way from the moment its script asks to move it, by either of the two ways there
    are to ask, until it has stopped."""
    _, environment = many(web, "article", "&smooth=1")
    first = await environment.open()

    arrived = await do(environment, first, Action("click", {"element": element(first, "button", button)}))
    there = await at_the_top(environment)
    later = await environment.wait(timeout=1.0)

    assert said(arrived)[0] == f"Section {section}", "the page was read before it had arrived"
    assert await at_the_top(environment) == there and later.version == arrived.version


async def test_a_page_that_says_more_than_a_reading_holds_says_so(web: Web):
    """A reading holds four hundred thousand characters of text: of a page that says more, that much is
    read, in parts as any long page, and a message says that the rest is not."""
    _, environment = many(web, "record", "&count=8000")

    page = await environment.open()
    end = await do(environment, page, press("end"))

    assert page.messages == (
        "This page says more than can be read: its text is read as far as a reading holds, and what stands "
        "after that is not.",
    )
    lines = page.body.split("\n")
    assert 400000 <= sum(len(line) for line in lines) < 400400 and "End of the record." not in page.body
    assert re.fullmatch(r"7\d{3} The record of order 77\d{3}, kept as it was written\.", lines[-1]), (
        "one block that says more than a reading holds by itself is read as far as that"
    )
    assert said(end)[-1] == lines[-1]


# ── Where things stand, and the ends of a page ───────────────────────────────


async def test_a_long_page_begins_with_what_it_places_above_its_own_top(web: Web):
    """Words that a page places above its top, as a header does that shows only later, no scrolling passed:
    nothing was scrolled. The page stands at its beginning, and its first part begins there."""
    app = web.app()
    environment = web.environment(app, path="/long", sign_in=None)

    page = await environment.open()

    assert page.part is not None and page.part.lines[0] == 0 and page.part.elements[0] == 0
    assert said(page)[:2] == ["The long page begins.", "Placed above the top."]


async def test_where_the_rows_of_a_box_stand_is_told_by_the_box(web: Web):
    """A row that the box has scrolled past, one that it shows, and one under its bottom: also where the
    window of the browser would show a row that the box does not."""
    _, environment = many(web, "table", "&how=box")
    await environment.open()
    await environment._page.evaluate("() => { document.getElementById('box').scrollTop = 900; }")  # noqa: SLF001

    read = await environment._read()  # noqa: SLF001 - the reading itself, before a screen is made of it
    truth = await environment._page.evaluate(  # noqa: SLF001
        """() => {
          const box = document.getElementById('box'), at = box.getBoundingClientRect();
          const top = at.top + box.clientTop, bottom = top + box.clientHeight;
          return Array.from(document.querySelectorAll('#box tbody tr')).map((row) => {
            const here = row.getBoundingClientRect();
            return here.bottom <= top + 1 ? 0 : here.top >= bottom - 1 ? 2 : 1;
          });
        }"""
    )
    under_the_box = await environment._page.evaluate(  # noqa: SLF001
        """() => Array.from(document.querySelectorAll('#box tbody tr')).filter((row) => {
          const here = row.getBoundingClientRect(), box = document.getElementById('box').getBoundingClientRect();
          return here.top >= box.bottom && here.top < innerHeight; }).length"""
    )

    rows = [how for (role, *_), how in zip(read["elements"], read["stands"]) if role == "row"]
    assert rows == truth and [truth.count(how) > 0 for how in (PAST, IN_VIEW, BELOW)] == [True, True, True]
    assert under_the_box >= 2, "rows that the window would show, and the box does not"


async def test_what_comes_after_a_part_is_reached_when_the_box_that_holds_it_shows_it(web: Web):
    _, environment = many(web, "table", "&how=box")
    await environment.open()

    reached = await environment._page.evaluate(  # noqa: SLF001
        f"""() => {{
          const reached = {_REACHED};
          const box = document.getElementById('box'), at = box.getBoundingClientRect();
          const rows = Array.from(document.querySelectorAll('#box tbody tr'));
          box.scrollTop = 600;
          const shown = rows.find((row) => row.getBoundingClientRect().top > at.top + 40);
          const under = rows.find((row) => row.getBoundingClientRect().top >= at.bottom + 20);
          const far = rows[rows.length - 1];
          return [reached(shown), under.getBoundingClientRect().top < innerHeight, reached(under), reached(far), reached(rows[0])];
        }}"""
    )

    assert reached == [True, True, False, False, True], (
        "in view, under the bottom of the box where the window still has room, far down, and passed"
    )


async def test_a_turn_says_whether_the_page_moved(web: Web):
    """At its end a page is not turned again and again: the first turn that moves nothing is the last."""
    app = web.app()
    environment = web.environment(app, path="/long?lines=40", sign_in=None)
    await environment.open()

    moved = [await environment._scroll(_DOWN) for _ in range(6)]  # noqa: SLF001

    assert moved[0] is True and moved[-1] is False and moved == sorted(moved, reverse=True)


async def test_page_up_at_the_first_part_takes_the_page_to_its_beginning(web: Web):
    """Typing into a field far down in the first part scrolled the page there. The part is still the
    first, and the key takes the page itself to its top: more than a page up."""
    _, environment = many(web, "form", "&count=260")
    first = await environment.open()
    typed = await do(
        environment, first, Action("type", {"element": element(first, "field", "Field 60"), "text": "x"})
    )
    far = await at_the_top(environment)

    top = await do(environment, typed, press("page_up"))

    assert typed.part.elements[0] == 0 and far > 1200, "the field is in the first part, and far down the page"
    assert await at_the_top(environment) == 0 and top.part == typed.part and top.version == typed.version


async def test_a_page_that_ends_in_empty_space_keeps_its_last_part(web: Web):
    """At the end of such a page the window shows nothing of it: everything was scrolled past. The last
    part is what was shown, and it stays: at the next press, and when the page is read again."""
    _, environment = many(web, "links", "&tail=1")
    first = await environment.open()
    screens = await through(environment, first)
    last = screens[-1]

    pressed = await do(environment, last, press("page_down"))
    again = await environment.observe()
    in_view = await environment._page.evaluate(  # noqa: SLF001
        "() => Array.from(document.querySelectorAll('a')).filter((a) => a.getBoundingClientRect().bottom > 0).length"
    )

    assert names(last)[-1] == "Contact us" and len(names(last)) < 170, "what was left for the last part"
    assert in_view == 0, "the window shows the empty space"
    assert (pressed.version, pressed.part) == (last.version, last.part), "at its end, the key changes nothing"
    assert (again.version, again.part) == (last.version, last.part)
    assert [name for screen in screens for name in names(screen)] == [one.name for one in first.elements]


async def test_a_page_that_is_opened_beyond_all_that_it_holds_shows_its_last_part(web: Web):
    """Opened at its empty end, everything of the page was scrolled past. What it shows is its last part:
    as much as a screen holds, counted back from the end."""
    app = web.app()
    environment = web.environment(app, path="/many?what=links&tail=1#foot", sign_in=None)

    page = await environment.open()

    assert names(page)[-1] == "Contact us" and len(names(page)) > 170 and len(render(page).text) > 5500
    assert around(page).endswith(f"After it: nothing. {KEYS}")


async def test_the_last_part_of_a_page_may_be_far_from_its_end_and_the_key_goes_there(web: Web):
    """Much empty space under the rows of a list, as under a list of large pictures, and the list loads
    more when its end comes into view. Six pages down, the end is not yet reached: the page is taken
    there, at the same press."""
    app = web.app()
    app.rows = 100
    environment = web.environment(app, path="/endless?wide=1&first=40&how=watch&gap=1", sign_in=None)
    page = await environment.open()
    last = await do(environment, page, press("page_down"))
    before = [path for _, path in app.requests if path.startswith("/endless/more")]

    loaded = await do(environment, last, press("page_down"))

    assert "40 rows" in said(last) and around(last).endswith(f"After it: nothing. {KEYS}") and before == []
    assert "60 rows" in loaded.body and "Row 60:" in loaded.body, "one press, and the list has loaded"


async def test_what_a_list_loads_after_everything_else_is_the_next_part(web: Web):
    """Nothing is said after the rows of this list: they end the page, and what the list loads stands
    after all that the page held."""
    app = web.app()
    app.rows = 200
    environment = web.environment(app, path="/endless?wide=1&first=60&bare=1", sign_in=None)
    first = await environment.open()

    screens = await through(environment, first)

    rows = [int(n) for screen in screens for line in said(screen) for n in re.findall(r"^Row (\d+):", line)]
    assert rows == list(range(1, 201)), "every row, once"
    assert "rows" not in first.body.replace("Order desk: all rows", ""), "nothing is said after the rows"
