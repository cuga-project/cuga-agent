"""A menu that opens when the pointer is on its heading, and a list that loads as it is scrolled.

Neither shows all it has to a reading: the items of the menu are hidden until the pointer comes, and the
rows of the list are not there until its end comes into view. No action is added for the first: a click
on such a heading puts the pointer on it first. For the second there is one more key. The pages are the
test desk's, on a local port: nothing here needs a model or CUGA's server.
"""

from __future__ import annotations

import time

import pytest

from cuga.backend.computer_use import Action

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

HEADINGS = [
    ("link", "Orders"),
    ("button", "Account"),
    ("button", "Tools"),
    ("link", "Help"),
    ("button", "More"),
]
OPENED = "The pointer is on {}, and that showed what was hidden there: nothing was clicked."


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


def named(observation):
    return [(e.role, e.name) for e in observation.elements]


def menus(web: Web):
    app = web.app()
    return app, web.environment(app, path="/hover", sign_in=None)


def asked_for(app, at: str) -> int:
    return sum(path == f"/hover?at={at}" for _, path in app.requests)


# ── A menu that opens when the pointer is on its heading ─────────────────────


async def test_a_heading_shows_its_menu_when_it_is_clicked_and_is_not_clicked_itself(web: Web):
    """The items of the menu are hidden until the pointer is on the heading. A click on the heading puts
    the pointer there first. That showed the menu, so the menu is what the click gave: the heading is a
    link, and following it would have led away from the menu that was wanted."""
    app, environment = menus(web)
    page = await environment.open()

    opened = await do(environment, page, click(page, "link", "Orders"))
    there = await do(environment, opened, click(opened, "link", "Open orders"))

    assert named(page) == [*HEADINGS, ("link", "Open the drawer"), ("link", "the other desk")], (
        "a heading that is words only is one too. Words beside a link that can be seen head nothing, and "
        "neither does an item with no words of its own"
    )
    beside = [e.value for e in page.elements if e.name == "the other desk"]
    assert beside == ["See also the other desk"], "the words beside the link are told with it, as of any row"
    assert named(opened)[:3] == [("link", "Orders"), ("link", "Open orders"), ("link", "Closed orders")]
    assert opened.messages == (OPENED.format('link "Orders"'),) and opened.stable
    assert "You are at: the start" in opened.body and asked_for(app, "orders") == 0
    assert "You are at: open" in there.body and there.messages == ()


async def test_a_second_click_on_the_heading_whose_menu_is_open_clicks_it(web: Web):
    app, environment = menus(web)
    page = await environment.open()
    opened = await do(environment, page, click(page, "link", "Orders"))

    followed = await do(environment, opened, click(opened, "link", "Orders"))

    assert "You are at: orders" in followed.body and asked_for(app, "orders") == 1


async def test_a_heading_that_is_words_only_opens_its_menu_the_same_way(web: Web):
    """Nothing says that such words can be clicked. They are a heading because controls that nobody can
    see yet stand under them."""
    _, environment = menus(web)
    page = await environment.open()

    opened = await do(environment, page, click(page, "button", "Account"))
    there = await do(environment, opened, click(opened, "link", "Settings"))

    assert ("link", "Settings") in named(opened) and ("link", "Leave") in named(opened)
    assert opened.messages == (OPENED.format('button "Account"'),)
    assert "You are at: settings" in there.body


async def test_words_that_are_marked_as_the_heading_of_a_menu_open_it_the_same_way(web: Web):
    """No item of a list, no link and no button: the page marks the words as what opens a menu."""
    app, environment = menus(web)
    page = await environment.open()

    opened = await do(environment, page, click(page, "button", "More"))
    about = await do(environment, opened, click(opened, "link", "About"))

    assert ("link", "About") in named(opened) and opened.messages == (OPENED.format('button "More"'),)
    assert "You are at: about" in about.body and asked_for(app, "about") == 1


async def test_a_menu_inside_a_menu_opens_one_after_the_other(web: Web):
    _, environment = menus(web)
    page = await environment.open()

    first = await do(environment, page, click(page, "link", "Orders"))
    second = await do(environment, first, click(first, "link", "Closed orders"))
    there = await do(environment, second, click(second, "link", "Last year"))

    assert ("link", "Last year") not in named(first) and ("link", "Last year") in named(second)
    assert second.messages == (OPENED.format('link "Closed orders"'),)
    assert "You are at: last-year" in there.body


async def test_a_menu_that_the_pages_script_opens_a_moment_after_the_pointer_came_is_waited_for(web: Web):
    _, environment = menus(web)
    page = await environment.open()

    opened = await do(environment, page, click(page, "button", "Tools"))
    there = await do(environment, opened, click(opened, "link", "Export"))

    assert ("link", "Export") in named(opened) and opened.messages == (OPENED.format('button "Tools"'),)
    assert "You are at: export" in there.body


async def test_where_the_pointer_shows_nothing_the_click_goes_on_as_before(web: Web):
    """A link with no menu is not slowed. And a link that stands beside controls which nothing shows is
    clicked after the pointer showed none of them."""
    app, environment = menus(web)
    page = await environment.open()
    started = time.monotonic()

    helped = await do(environment, page, click(page, "link", "Help"))
    took = time.monotonic() - started
    drawer = await do(environment, helped, click(helped, "link", "Open the drawer"))

    assert "You are at: help" in helped.body and helped.messages == () and took < 1.0
    assert "You are at: drawer" in drawer.body and drawer.messages == () and asked_for(app, "never") == 0


# ── A list that loads as it is scrolled ──────────────────────────────────────


def rows(observation):
    return [line for line in observation.body.splitlines() if line.startswith("Row ")]


@pytest.mark.parametrize("how", ["page", "box", "watch"])
async def test_the_end_key_takes_a_list_to_its_end_and_what_it_loads_then_is_read(web: Web, how):
    """The page goes by its own scrolling, by the scrolling of a box of its own, or by the end of the list
    coming into view. The key takes the page and every part of it that scrolls to their end, and the page
    that asks for more then is waited for as after any action."""
    app = web.app()
    environment = web.environment(app, path=f"/endless?how={how}", sign_in=None)
    page = await environment.open()

    more = await do(environment, page, Action("press", {"key": "end"}))
    most = await do(environment, more, Action("press", {"key": "end"}))
    same = await do(environment, most, Action("press", {"key": "end"}))

    assert rows(page) == [f"Row {n}" for n in range(1, 21)] and "20 rows" in page.body
    assert rows(more) == [f"Row {n}" for n in range(1, 41)] and more.stable
    assert rows(most) == [f"Row {n}" for n in range(1, 61)] and "No more rows." in most.body
    assert same.version == most.version, "a list that has no more is the same screen at its end"
    assert sum(path.startswith("/endless/more") for _, path in app.requests) == 2


async def test_a_part_that_hides_what_does_not_fit_in_it_is_not_scrolled(web: Web):
    """Nobody can scroll such a part. A script can: the key does only what a person could."""
    app = web.app()
    environment = web.environment(app, path="/endless?how=clipped", sign_in=None)
    page = await environment.open()

    at_its_end = await do(environment, page, Action("press", {"key": "end"}))

    assert len(rows(page)) == 20 and at_its_end.version == page.version
    assert not any(path.startswith("/endless/more") for _, path in app.requests)


async def test_a_page_that_is_only_long_is_read_whole_and_the_end_key_changes_nothing(web: Web):
    app = web.app()
    environment = web.environment(app, path="/endless?how=long", sign_in=None)
    page = await environment.open()

    at_its_end = await do(environment, page, Action("press", {"key": "end"}))

    assert len(rows(page)) == 60 and at_its_end.version == page.version
    assert not any(path.startswith("/endless/more") for _, path in app.requests)
