"""The web environment against a real browser: the contract every environment keeps, and what is the web's own.

The application is the web order desk, served on a local port by the test's own
process. Nothing here needs a model or CUGA.
"""

from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import quote

import pytest

from cuga.backend.computer_use import (
    SignOnRefused,
    Action,
    EnvironmentFailure,
    InvalidAction,
    Refused,
    Secret,
    SessionClosed,
    StaleObservation,
    render,
)
from cuga.backend.computer_use.render import what_the_screen_holds
from cuga.backend.computer_use.testing.contract import check_environment, check_stall
from cuga.backend.computer_use.web import Chromium, SignIn

from .conftest import CREDENTIALS, Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


def typing(observation, name, text) -> Action:
    return Action("type", {"element": element(observation, "field", name), "text": text})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


async def at(web, *clicks, **options):
    """An environment that was opened and then taken through these links and buttons."""
    environment = web.environment(**options)
    observation = await environment.open()
    for role, name in clicks:
        observation = await do(environment, observation, click(observation, role, name))
    return environment, observation


# ── The contract ─────────────────────────────────────────────────────────────


async def test_the_web_environment_keeps_the_contract(web):
    passed = await check_environment(
        lambda: web.environment(web.app()), change=lambda o: click(o, "link", "Find an order")
    )

    assert passed == [
        "actions_are_described",
        "open_returns_a_state",
        "observing_changes_nothing",
        "an_old_version_is_refused",
        "an_invalid_action_is_refused",
        "a_change_raises_the_version",
        "waiting_is_bounded",
        "a_closed_session_refuses",
    ]


async def test_a_page_that_never_settles_is_reported_as_not_stable(web):
    started = time.monotonic()

    # Its clock alone would not do that: a part that keeps changing by itself is not waited for. The bar
    # that a script moves on this page is the page at work, for good.
    stalled = await check_stall(
        lambda: web.environment(web.app(live_bar=True), settle_timeout=0.4),
        stall=lambda o: click(o, "link", "Live view"),
    )

    assert stalled.stable is False and stalled.title == "Order desk: live"
    assert time.monotonic() - started < 5.0, "the wait has an end"


# ── A part that keeps changing by itself ─────────────────────────────────────

# A line with a number that the test moves on by hand: a clock that is as slow as the test wants it.
_A_CLOCK = (
    "() => { const line = document.createElement('p'); line.innerHTML = 'Time: <span id=\"clock\">0</span>';"
    " document.body.appendChild(line); }"
)
_TICK = "() => { const clock = document.getElementById('clock'); clock.textContent = Number(clock.textContent) + 1; }"


async def test_a_clock_does_not_hold_up_a_page_that_has_otherwise_settled(web):
    """An action that landed on such a page waited for the whole limit, five seconds, and came back as not
    settled, which costs a model one more call."""
    environment = web.environment(web.app())
    menu = await environment.open()
    started = time.monotonic()

    live = await do(environment, menu, click(menu, "link", "Live view"))

    assert live.stable and time.monotonic() - started < 2.0
    assert len(live.changing) == 1 and re.fullmatch(r"Time on the server: \d+", live.changing[0])
    assert render(live).text.splitlines()[2:4] == [
        "Changes by itself, and is not waited for:",
        f"- {live.changing[0]}",
    ]
    assert "Time on the server" not in what_the_screen_holds(live), (
        "a person is not quoted what will have changed"
    )


async def test_a_clock_that_has_gone_on_is_the_same_screen(web):
    environment = web.environment(web.app(), path="/live", sign_in=None)
    first = await environment.open()
    await asyncio.sleep(0.2)

    later = await environment.observe()

    assert later.body != first.body, "the clock is read as it is at each moment"
    assert (later.version, later.digest) == (first.version, first.digest)


async def test_an_action_that_was_chosen_before_a_clock_went_on_is_taken(web):
    """On a page that shows a clock every action was refused: the screen it was chosen on was never the
    screen any more, and a model chose again and again until its calls ran out."""
    environment = web.environment(web.app(signed_on=True), path="/live", sign_in=None)
    live = await environment.open()
    await asyncio.sleep(0.3)  # a model that thinks: the clock goes on meanwhile

    menu = await do(environment, live, click(live, "link", "Menu"))

    assert menu.title == "Order desk: main menu" and menu.stable


async def test_a_number_that_keeps_changing_is_known_from_its_second_time(web):
    """Until then it is content like any other: what came once by itself has to be read first. A screen that
    was read before the number was known to keep changing holds it as content, and an action chosen on that
    screen is still taken, when nothing differs but that number."""
    environment = web.environment(web.app(), path="/late", sign_in=None)
    await environment.open()
    await environment._page.evaluate(_A_CLOCK)  # noqa: SLF001 - a page that shows a clock, moved by the test
    before = await environment.observe()

    await environment._page.evaluate(_TICK)  # noqa: SLF001
    once = await environment.observe()
    assert once.version == before.version + 1 and once.changing == (), "one change is no clock"
    with pytest.raises(StaleObservation):
        await environment.act(click(before, "button", "Ask for the report"), expected_version=before.version)

    await environment._page.evaluate(_TICK)  # noqa: SLF001
    known = await environment.observe()
    assert known.changing == ("Time: 2",)
    # The reading on which the part is first known is the screen that was read before: an approval that
    # was asked for a moment earlier still names it.
    assert (known.version, known.digest) == (once.version, once.digest)

    asked = await environment.act(click(once, "button", "Ask for the report"), expected_version=once.version)

    assert asked.stable and environment.sent[-1].name == "click"


async def test_words_that_keep_changing_are_known_from_their_third_time(web):
    """Words that take turns say more than a number that counts: they are other words each time. Three
    times at about their length, with nothing done to the page, is what tells a part that keeps changing."""
    environment = web.environment(web.app(), path="/late", sign_in=None)
    await environment.open()
    shows = (
        "() => { const line = document.createElement('p'); line.innerHTML = 'The light is <span id=\"light\">red</span>';"
        " document.body.appendChild(line); }"
    )
    turn = "(colour) => { document.getElementById('light').textContent = colour; }"
    await environment._page.evaluate(shows)  # noqa: SLF001 - a page with a part that the test rewrites
    seen = [(await environment.observe()).version]

    for colour in ("tan", "red"):
        await environment._page.evaluate(turn, colour)  # noqa: SLF001
        now = await environment.observe()
        assert now.changing == () and now.version == seen[-1] + 1
        seen.append(now.version)
    await environment._page.evaluate(turn, "tan")  # noqa: SLF001
    known = await environment.observe()
    assert known.changing == ("The light is tan",)

    await environment._page.evaluate(turn, "red")  # noqa: SLF001
    assert (await environment.observe()).version == known.version


async def test_a_clock_that_was_learned_on_one_page_is_known_on_the_next(web):
    """A clock stands on every page of an application. A page that has just come would be another screen
    with every tick, until its own clock had been seen to go: an approval that was asked for on it was
    void when the person answered, and the person was asked three times."""
    environment = web.environment(web.app(clock_ms=3_600_000))  # a clock on every page, moved by the test
    menu = await environment.open()
    assert menu.changing == ()
    for _ in range(2):
        await environment._page.evaluate(_TICK)  # noqa: SLF001
    assert (await environment.observe()).changing == ("Time on the server: 2",)
    menu = await environment.observe()

    find = await do(environment, menu, click(menu, "link", "Find an order"))

    assert find.changing == ("Time on the server: 0",), "known at the first reading of the new page"
    await environment._page.evaluate(_TICK)  # noqa: SLF001
    later = await environment.observe()
    assert (later.version, later.digest) == (find.version, find.digest) and later.body != find.body


async def test_an_action_is_refused_when_more_than_the_clock_changed(web):
    """What came by itself beside the clock has to be read before the next action."""
    environment = web.environment(web.app(signed_on=True), path="/live", sign_in=None)
    live = await environment.open()
    late = (
        "() => { const more = document.createElement('p'); more.textContent = 'Order 1183 was cancelled';"
        " document.body.appendChild(more); }"
    )

    await environment._page.evaluate(late)  # noqa: SLF001 - as a page that shows something new by itself
    with pytest.raises(StaleObservation):
        await environment.act(click(live, "link", "Menu"), expected_version=live.version)

    now = await environment.observe()
    assert now.version == live.version + 1 and "Order 1183 was cancelled" in now.body


async def test_an_action_is_refused_when_an_element_changed_beside_the_clock(web):
    """What an action rests on is held as before: its page, its elements and the messages."""
    environment = web.environment(web.app(signed_on=True), path="/live", sign_in=None)
    live = await environment.open()

    await environment._page.evaluate(  # noqa: SLF001 - as a page that calls its link something else by itself
        "() => { [...document.links].find((link) => link.textContent === 'Menu').textContent = 'Main menu'; }"
    )
    with pytest.raises(StaleObservation):
        await environment.act(click(live, "link", "Menu"), expected_version=live.version)


async def test_a_part_that_says_other_words_is_content_again(web):
    """A clock that stops and says what is wrong is no clock any more: text of another length is other words,
    and they are read as a change of the page."""
    environment = web.environment(web.app(), path="/live", sign_in=None)
    live = await environment.open()
    assert len(live.changing) == 1
    await environment._page.evaluate(  # noqa: SLF001 - the page's clock is stopped, and says so
        "() => { for (let id = 1; id < 100; id++) clearInterval(id);"
        " document.getElementById('clock').textContent = 'not known, the clock has stopped'; }"
    )

    stopped = await environment.observe()

    assert stopped.changing == () and stopped.version == live.version + 1
    assert "not known, the clock has stopped" in stopped.body


async def test_text_that_stands_loose_in_a_large_block_is_the_blocks_own_content(web):
    """A part that keeps changing is small: a number, a time, a word or two. A number that is rewritten
    in the middle of a block with much else in it is a change of the page, each time."""
    environment = web.environment(web.app(), path="/late", sign_in=None)
    await environment.open()
    await environment._page.evaluate(  # noqa: SLF001 - a block of a dozen parts, with a number loose at its end
        "() => { const block = document.createElement('div'); block.id = 'block';"
        " for (let at = 0; at < 12; at++) { const part = document.createElement('span');"
        " part.textContent = 'Part ' + at + '. '; block.appendChild(part); }"
        " block.appendChild(document.createTextNode('0')); document.body.appendChild(block); }"
    )
    tick = "() => { const number = document.getElementById('block').lastChild; number.data = String(Number(number.data) + 1); }"
    seen = (await environment.observe()).version

    for _ in range(4):
        await environment._page.evaluate(tick)  # noqa: SLF001
        now = await environment.observe()
        assert now.changing == () and now.version == seen + 1
        seen = now.version


async def test_a_count_that_goes_up_once_with_every_action_is_content(web):
    """A number that an action of ours changes is what the action did, however often it has changed."""
    environment = web.environment(web.app(), path="/late", sign_in=None)
    await environment.open()
    counted = (
        "() => { const count = document.createElement('p'); count.textContent = 'Saved 0 times';"
        " const save = document.createElement('button'); save.textContent = 'Save';"
        " save.onclick = () => { count.textContent = 'Saved ' + (parseInt(count.textContent.slice(6)) + 1) + ' times'; };"
        " document.body.append(count, save); }"
    )
    await environment._page.evaluate(counted)  # noqa: SLF001
    shown = await environment.observe()

    for times in (1, 2, 3, 4, 5):
        after = await do(environment, shown, click(shown, "button", "Save"))
        assert f"Saved {times} times" in after.body and after.version == shown.version + 1
        assert after.changing == ()
        shown = after


async def test_text_that_is_still_being_written_is_waited_for(web):
    """An answer that comes letter by letter is rewritten many times a second too. It grows, and a page
    that is read while it grows gives half an answer."""
    environment = web.environment(web.app(), path="/written", sign_in=None)

    opened = await environment.open()

    assert opened.stable and opened.body == "The total of the day is 4217." and opened.changing == ()


# ── Reading a page ───────────────────────────────────────────────────────────


async def test_opening_signs_on_and_shows_the_first_page(web):
    app = web.app()
    environment = web.environment(app)

    observation = await environment.open()

    assert app.signed_on and observation.stable
    assert render(observation, state="menu").text == (
        "Screen: Order desk: main menu\n"
        f"At: {app.address}/menu | state: menu | version {observation.version}\n"
        "Messages:\n"
        "- Signed on as clerk\n"
        "Elements:\n"
        '[e4] link "List orders"\n'
        '[e5] link "Find an order"\n'
        '[e6] link "New order"\n'
        '[e7] link "Live view"\n'
        '[e8] link "Help"\n'
        '[e9] button "Sign off"'
    ), "the two fields and the button of the sign-on page had the first three ids of the session"


# ── The ids ──────────────────────────────────────────────────────────────────

REPORT = ["Count the orders", "Show the picture", "Work it out"]


async def report_page(web):
    """A page with three buttons, which the test then changes as a page's own script would."""
    environment = web.environment(web.app(), path="/report", sign_in=None)
    opened = await environment.open()
    assert [(e.id, e.name) for e in opened.elements] == list(zip(["e1", "e2", "e3"], REPORT))

    async def change(script: str):
        await environment._page.evaluate(script)  # noqa: SLF001 - the page changes by itself
        return await environment.observe()

    return environment, opened, change


def ids(observation) -> dict:
    return {e.name: e.id for e in observation.elements}


async def test_an_element_keeps_its_id_when_the_page_changes_around_it(web):
    """What comes before an element moves it down the page. Its id is not its place."""
    environment, opened, change = await report_page(web)

    grown = await change(
        "const one = document.createElement('button'); one.textContent = 'New on top';"
        "document.getElementById('count').before(one);"
    )

    assert [(e.id, e.name) for e in grown.elements] == [
        ("e4", "New on top"),
        ("e1", "Count the orders"),
        ("e2", "Show the picture"),
        ("e3", "Work it out"),
    ]
    assert ids(await environment.observe()) == ids(grown), "the new element keeps the id it was given"


async def test_an_element_keeps_its_id_under_another_name(web):
    """A button that says something else once it was clicked is the same button."""
    environment, opened, change = await report_page(web)

    renamed = await change("document.getElementById('sum').textContent = 'Work it out again';")

    assert ids(renamed) == {"Count the orders": "e1", "Show the picture": "e2", "Work it out again": "e3"}
    assert renamed.version > opened.version, "the page shows something else"


async def test_an_id_is_never_given_to_another_element(web):
    environment, opened, change = await report_page(web)

    fewer = await change("document.getElementById('count').remove();")
    again = await change(
        "const one = document.createElement('button'); one.textContent = 'Another';"
        "document.getElementById('picture').before(one);"
    )

    assert ids(fewer) == {"Show the picture": "e2", "Work it out": "e3"}
    assert ids(again) == {"Another": "e4", "Show the picture": "e2", "Work it out": "e3"}


async def test_of_things_with_one_name_each_keeps_its_own_id(web):
    """Three buttons that are called the same. The first goes: the other two are not the first two."""
    environment, opened, change = await report_page(web)
    three = await change(
        "for (const n of [1, 2, 3]) { const one = document.createElement('button'); one.id = 'twin' + n;"
        " one.textContent = 'Twin'; document.body.append(one); }"
    )
    assert [e.id for e in three.elements if e.name == "Twin"] == ["e4", "e5", "e6"]

    two = await change("document.getElementById('twin1').remove();")

    assert [e.id for e in two.elements if e.name == "Twin"] == ["e5", "e6"]


async def test_an_element_that_the_page_makes_anew_takes_over_the_id_of_the_one_it_stands_for(web):
    """A page that builds its buttons again shows the same buttons. Nothing changed for whoever reads
    it, so an action that was chosen before is taken, and on the button that is there now."""
    environment, opened, change = await report_page(web)

    rebuilt = await change(
        "for (const old of document.querySelectorAll('button')) {"
        "  const made = old.cloneNode(true);"
        "  made.addEventListener('click', () => { document.getElementById('result').textContent = 'Made anew: ' + made.id; });"
        "  old.replaceWith(made); }"
    )

    assert ids(rebuilt) == ids(opened) and rebuilt.version == opened.version
    after = await do(environment, opened, click(opened, "button", "Work it out"))
    assert after.body == "Made anew: sum"


async def test_an_id_that_came_to_name_another_element_is_a_new_version(web):
    """Two buttons with one name. The first goes and one more comes after the second: the page shows
    the same as before, and the id of the first now names the one that came. An action that was chosen
    by that id was chosen for another button, so it is refused."""
    environment, opened, change = await report_page(web)
    two = await change(
        "for (const n of [1, 2]) { const one = document.createElement('button'); one.id = 'twin' + n;"
        " one.textContent = 'Twin'; document.body.append(one); }"
    )
    first = [e.id for e in two.elements if e.name == "Twin"][0]

    turned = await change(
        "document.getElementById('twin1').remove();"
        "const one = document.createElement('button'); one.textContent = 'Twin'; document.body.append(one);"
    )

    assert turned.digest == two.digest, "what the page shows is the same"
    assert [e.id for e in turned.elements if e.name == "Twin"] == ["e5", "e4"]
    with pytest.raises(StaleObservation):
        await environment.act(Action("click", {"element": first}), expected_version=two.version)


async def test_a_node_that_is_two_elements_has_an_id_for_each(web):
    """What a definition list says of a name is a field. When it can be clicked as well, it is a button
    too: one node of the page, read as two elements."""
    environment, opened, change = await report_page(web)

    listed = await change(
        "const list = document.createElement('dl');"
        "list.innerHTML = '<dt>Status</dt><dd tabindex=\"0\">Open</dd>';"
        "document.body.append(list);"
    )

    twice = [(e.id, e.role) for e in listed.elements if e.id not in ("e1", "e2", "e3")]
    assert twice == [("e4", "field"), ("e5", "button")]
    again = await environment.observe()
    assert [(e.id, e.role) for e in again.elements] == [(e.id, e.role) for e in listed.elements]
    assert again.version == listed.version


async def test_the_nodes_of_another_reading_are_not_acted_on(web):
    """The page keeps the nodes of its newest reading. An element of an earlier one is looked for among
    the nodes it was read from, and not at its old place among others."""
    environment, opened, change = await report_page(web)
    second = next(e for e in opened.elements if e.name == "Show the picture")
    await environment._page.evaluate("document.getElementById('count').remove()")  # noqa: SLF001
    await environment._read()  # noqa: SLF001 - a reading that nobody made a screen of

    with pytest.raises(InvalidAction, match="button 'Show the picture' is not on the page any more"):
        await environment._node(second)  # noqa: SLF001 - what every action asks before it acts


async def test_what_two_pages_share_keeps_its_id_from_one_to_the_next(web):
    environment, menu = await at(web)

    find = await do(environment, menu, click(menu, "link", "Find an order"))

    shared = element(menu, "button", "Sign off")
    assert element(find, "button", "Sign off") == shared
    assert not set(ids(find).values()) & (set(ids(menu).values()) - {shared}), "the rest of the page is new"


async def test_no_id_names_two_things_in_one_session(web):
    environment, screen = await at(web)
    named = {}

    for role, name in [
        ("link", "List orders"),
        ("link", "Next page"),
        ("link", "1184"),
        ("link", "Menu"),
        ("link", "New order"),
        ("link", "Menu"),
        ("link", "Find an order"),
    ]:
        for e in screen.elements:
            assert named.setdefault(e.id, (e.role, e.name)) == (e.role, e.name), f"{e.id} named two things"
        screen = await do(environment, screen, click(screen, role, name))

    assert len(named) > 20


async def test_a_page_is_read_as_links_buttons_fields_rows_and_pairs(web):
    environment, orders = await at(web, ("link", "List orders"))

    listed = [(e.role, e.name, e.value) for e in orders.elements]
    assert ("choice", "Show", "all") in listed and ("button", "Apply", "") in listed
    assert ("row", "1180", "Noa Peretz, monitor x2, open") in listed, "a row is named by its first cell"
    assert ("link", "1180", "") in listed and ("link", "Next page", "") in listed
    assert orders.elements[0].options == ("all", "open", "cancelled"), "a choice says what it offers"
    assert orders.body == "Page 1 of 3\nOrder Customer Item Status", (
        "text that is not part of an element is the text of the page, and the headings of a table are one line"
    )

    order = await do(environment, orders, click(orders, "link", "1182"))

    assert [(e.role, e.name, e.value, e.editable) for e in order.elements][:6] == [
        ("field", "Order", "1182", False),
        ("field", "Customer", "Dana Levi", False),
        ("field", "Item", "keyboard", False),
        ("field", "Quantity", "3", False),
        ("field", "Total", "147.00", False),
        ("field", "Status", "open", False),
    ], "a pair of a definition list is a field that cannot be typed into"


async def test_a_page_of_the_older_kind_is_read_as_a_person_reads_it(web):
    """Many applications are written this way: a form laid out as a table with no labels, text in plain
    containers, a link that is only a picture, and scripts in place of buttons. A field is called by the
    words beside it or in the cell before it, a row that lays out a form is no entry of a list, and the
    text is read wherever it stands."""
    environment = web.environment(web.app(), path="/classic", sign_in=None)

    page = await environment.open()

    assert [(e.role, e.name, e.value, e.editable) for e in page.elements] == [
        ("link", "rules", "", False),
        ("link", "Help", "", False),
        ("link", "About", "", False),
        ("button", "Notes, 2 new", "", False),  # it shows "2": the name its author gave it says more
        ("link", "Back to the customer", "", False),  # a picture, called by what it stands for
        ("link", "print-page", "", False),  # a picture that says nothing: called by what the page calls it
        ("link", "receipt.htm", "", False),  # or by where it leads, without what a server adds to an address
        ("field", "First Name", "", True),  # the cell before, without its colon
        ("field", "Last Name", "", True),  # and without the star of a field that must be filled in
        ("field", "City", "", True),  # the cell before the empty one, though the field is wrapped in its own
        ("choice", "Account type", "CHECKING", True),
        ("checkbox", "Send me news", "off", True),  # the words after a box to tick
        ("field", "Phone", "", True),  # the words before a field, in the same cell
        ("button", "Save", "", False),
        ("field", "Remarks", "", True),  # a label that stands above its field
        ("row", "2026-12-01", "Account opened, Undo", False),
        ("link", "Undo (2026-12-01)", "", False),  # called the same in every row: told apart by the row
        ("row", "2026-12-09", "Address changed, Undo", False),
        ("link", "Undo (2026-12-09)", "", False),
        (
            "button",
            "Order more (Paper)",
            "",
            False,
        ),  # called the same in every box: told apart by its heading
        ("button", "Order more (Toner)", "", False),
        ("link", "Buy (Blue pen)", "", False),  # told apart by what the picture in its box stands for
        ("link", "Buy (Red pen)", "", False),
        (
            "link",
            "More",
            "",
            False,
        ),  # two boxes with one heading: a name that tells nothing apart is not added
        ("link", "More", "", False),
        *[
            ("link", name, "", False)
            for name in ("Orders", "Customers", "Reports", "Settings", "Imprint", "Jobs")
        ],
        # "Imprint" stands twice, each time among many links: nothing is made up to tell them apart
        *[
            ("link", name, "", False)
            for name in ("Contact", "Privacy", "Terms", "Status", "Imprint", "Press")
        ],
        ("button", "Show earlier entries", "", False),  # anything that a script makes a button
        ("button", "Delete", "", False),
        ("button", "Keep a draft", "", False),
    ]
    assert page.elements[10].options == ("CHECKING", "SAVINGS")
    assert page.body.splitlines() == [
        "Customers are kept by their last name.",  # text in a plain container, joined as it was written
        "Read the rules first.",  # what a link says stays inside its sentence
        "Kept since 2019 and checked every year",  # boxes side by side are read with a space between
        "Open on weekdays closed on holidays",  # and so is a line break
        "Date What happened",  # the headings of a table are one line
        "Paper",
        "Toner",
        "Extras",
        "Extras",
    ], "what an element already says, and a line that holds only links, is not said again as text"
    assert (
        'choice "Account type" = "CHECKING" (editable) (options: "CHECKING", "SAVINGS")' in render(page).text
    )


async def test_what_nobody_can_see_is_not_read(web):
    environment = web.environment(web.app(), path="/classic", sign_in=None)

    page = await environment.open()

    everything = render(page).text
    for hidden in ("Hidden entry", "Hidden button", "A hidden word"):
        assert hidden not in everything


async def test_a_form_laid_out_as_a_table_is_filled_in_by_the_names_a_person_sees(web):
    app = web.app()
    environment = web.environment(app, path="/classic", sign_in=None)
    page = await environment.open()

    page = await do(environment, page, typing(page, "First Name", "Dana"))
    page = await do(environment, page, typing(page, "Last Name", "Levi"))
    choice = Action("choose", {"element": element(page, "choice", "Account type"), "option": "SAVINGS"})
    page = await do(environment, page, choice)
    page = await do(environment, page, click(page, "checkbox", "Send me news"))
    assert page.elements[11].value == "on"
    page = await do(environment, page, typing(page, "Phone", "555-0100"))
    saved = await do(environment, page, click(page, "button", "Save"))

    assert app.customers == [("Dana", "Levi", "SAVINGS", True, "555-0100")]
    assert saved.stable and "Customer saved: Dana Levi" in saved.body.splitlines(), (
        "the answer stands in a plain container, and it is read"
    )


async def test_a_message_that_only_the_name_of_its_style_marks_is_a_message(web):
    app = web.app()
    environment = web.environment(app, path="/classic", sign_in=None)
    page = await environment.open()
    page = await do(environment, page, typing(page, "First Name", "Dana"))

    refused = await do(environment, page, click(page, "button", "Save"))

    assert refused.messages == ("The last name is required",) and app.customers == []
    assert "The last name is required" not in refused.body, "a message is not told a second time as text"


async def test_a_box_that_only_says_something_is_closed_and_what_it_said_is_told_once(web):
    """A page says something in a box of the browser's own. Nothing has to be answered: the box is closed,
    the page goes on, and the next reading says what it said. A box that asks is held open and answered by
    an action: test_web_questions.py."""
    app = web.app()
    environment = web.environment(app, path="/classic", sign_in=None)
    page = await environment.open()
    question = await do(environment, page, click(page, "button", "Delete"))
    declined = await do(environment, question, click(question, "answer", "Cancel"))
    assert app.deleted == 0
    assert declined.messages == ('The page asked: "Delete this customer?" It was answered no.',)

    told = await do(environment, declined, click(declined, "button", "Keep a draft"))

    assert told.messages == ('The page said: "A draft was kept"',), "what was asked before is not told again"
    assert told.body.splitlines()[-1] == "Draft kept", "a box that only says something lets the page go on"


async def test_a_password_is_never_shown(web):
    environment = web.environment(sign_in=None)
    sign_on = await environment.open()

    typed = await do(environment, sign_on, typing(sign_on, "Password", "open-sesame"))

    assert typed.title == "Order desk: sign on"
    assert next(e for e in typed.elements if e.name == "Password").value == ""
    assert "open-sesame" not in render(typed).text


async def test_a_secret_is_typed_by_its_name_and_is_not_shown_afterwards(web):
    app = web.app()
    environment, confirm = await at(
        web, ("link", "Find an order"), app=app
    )  # the find page has one plain field to type into
    typed = await do(environment, confirm, typing(confirm, "Order number", Secret("note")))

    assert next(e for e in typed.elements if e.name == "Order number").value == "(hidden)"
    assert CREDENTIALS["note"] not in render(typed).text

    sent = await do(environment, typed, click(typed, "button", "Find"))

    assert ("GET", f"/find?number={CREDENTIALS['note']}") in app.requests, "the application got the value"
    assert CREDENTIALS["note"] not in render(sent).text, "also when the application says it back"
    assert sent.messages == ("No order (hidden)",)


async def test_a_sign_on_that_is_refused_does_not_open_a_session(web):
    app = web.app(users={"clerk": "changed-yesterday"})
    environment = web.environment(app)

    with pytest.raises(SignOnRefused, match="the sign-on was refused"):
        await environment.open()

    assert not app.signed_on
    with pytest.raises(SessionClosed):
        await environment.observe()


async def test_closing_signs_off_and_ends_the_session(web):
    app = web.app()
    environment, _order = await at(web, ("link", "List orders"), ("link", "1182"), app=app)

    await environment.close()
    await environment.close()

    assert app.signed_on is False and ("POST", "/signoff") in app.requests
    with pytest.raises(SessionClosed):
        await environment.observe()


async def test_a_session_that_was_dropped_refuses(web):
    environment, menu = await at(web)

    environment.drop()

    with pytest.raises(SessionClosed):
        await environment.act(click(menu, "link", "Find an order"), expected_version=menu.version)


# ── Acting ───────────────────────────────────────────────────────────────────


async def test_typing_changes_nothing_in_the_application_until_a_button_is_clicked(web):
    app = web.app()
    environment, form = await at(web, ("link", "New order"), app=app)
    before = len(app.requests)

    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
        form = await do(environment, form, typing(form, name, text))

    assert len(app.requests) == before and len(app.orders) == 9
    assert [e.value for e in form.elements if e.role == "field"] == ["Ada Stone", "dock", "2"]

    created = await do(environment, form, click(form, "button", "Create order"))

    assert created.title == "Order desk: order 1189" and created.messages == ("Order 1189 created",)
    assert app.orders["1189"].total == "258.00"


async def test_a_choice_is_made_by_the_text_of_its_option(web):
    environment, orders = await at(web, ("link", "List orders"))

    chosen = await do(
        environment,
        orders,
        Action("choose", {"element": element(orders, "choice", "Show"), "option": "cancelled"}),
    )
    narrowed = await do(environment, chosen, click(chosen, "button", "Apply"))

    assert next(e for e in chosen.elements if e.role == "choice").value == "cancelled"
    assert [(e.name, e.value) for e in narrowed.elements if e.role == "row"] == [
        ("1184", "Sam Rivera, mouse x4, cancelled")
    ]
    with pytest.raises(InvalidAction, match="has no option 'shipped'"):
        await do(
            environment,
            narrowed,
            Action("choose", {"element": element(narrowed, "choice", "Show"), "option": "shipped"}),
        )


async def test_back_goes_to_the_page_before(web):
    environment, find = await at(web, ("link", "Find an order"))

    back = await do(environment, find, Action("back"))

    assert back.title == "Order desk: main menu" and back.stable


@pytest.mark.parametrize(
    "action, problem",
    [
        (("type", ("link", "List orders"), {"text": "x"}), "link 'List orders' cannot be typed into"),
        (("type", ("button", "Sign off"), {"text": "x"}), "button 'Sign off' cannot be typed into"),
        (("choose", ("link", "List orders"), {"option": "x"}), "link 'List orders' is not a choice"),
        (Action("press", {"key": "f13"}), "unknown key 'f13'"),
        (Action("click", {"element": "e99"}), "no element 'e99' on this page"),
        (Action("swipe", {}), "unknown action 'swipe'"),
    ],
)
async def test_an_action_that_does_not_fit_the_page_is_refused_and_sends_nothing(web, action, problem):
    app = web.app()
    environment, menu = await at(web, app=app)
    before = list(app.requests)
    if not isinstance(action, Action):
        name, (role, called), rest = action
        action = Action(name, {"element": element(menu, role, called), **rest})

    with pytest.raises(InvalidAction, match=problem):
        await do(environment, menu, action)

    assert app.requests == before and environment.sent == []


async def test_an_element_under_another_cannot_be_clicked_and_nothing_is_sent(web):
    """The button is there and enabled, and a layer over the page takes every click. A script would have
    clicked it all the same."""
    app = web.app()
    environment = web.environment(app, path="/covered", action_timeout=0.4)
    covered = await environment.open()

    with pytest.raises(InvalidAction, match="covered, hidden or still moving"):
        await do(environment, covered, click(covered, "button", "Save"))

    assert app.saved == 0 and ("POST", "/covered") not in app.requests and environment.sent == []


async def test_an_element_that_leaves_the_page_just_before_the_click_is_refused_and_nothing_is_sent(web):
    """The page takes the button away between the check of the action and the click itself."""
    environment = web.environment(web.app(), path="/report", sign_in=None, action_timeout=0.4)
    report = await environment.open()
    prepare = environment._prepare  # noqa: SLF001 - the moment in question is inside the environment

    async def prepare_and_then_the_button_goes(action, current):
        send = await prepare(action, current)
        await environment._page.evaluate("document.getElementById('sum').remove()")  # noqa: SLF001
        return send

    environment._prepare = prepare_and_then_the_button_goes  # noqa: SLF001

    with pytest.raises(InvalidAction, match="covered, hidden or still moving"):
        await do(environment, report, click(report, "button", "Work it out"))

    assert environment.sent == [] and (await environment.observe()).body == "Nothing yet."


async def test_a_failure_that_does_not_say_how_far_the_action_got_leaves_its_outcome_unknown(web):
    """A browser that goes away in the middle of an action says nothing about the action. Whether the
    click reached the page is then not known, and the environment must not say that nothing was sent."""
    environment = web.environment(web.app(), path="/report", sign_in=None)
    report = await environment.open()

    async def the_browser_goes_away() -> None:
        raise RuntimeError("Target page, context or browser has been closed")

    async def prepare(action, current):
        return the_browser_goes_away

    environment._prepare = prepare  # noqa: SLF001 - the moment in question is inside the environment

    with pytest.raises(EnvironmentFailure, match="the action failed in the browser: RuntimeError") as failure:
        await do(environment, report, click(report, "button", "Work it out"))

    assert not isinstance(failure.value, Refused), "a refusal would say that nothing was sent"


async def test_a_browser_that_ends_after_the_action_was_sent_has_refused_nothing(own_browser):
    """The form reached the application, and the browser ended before the page settled. The application
    may have made the change all the same. A refusal would say that nothing was sent, and the next
    change would then be asked for as if nothing were in doubt."""
    web = Web(own_browser)
    try:
        app = web.app(busy_seconds=1.0)
        environment, form = await at(web, ("link", "New order"), app=app, settle_timeout=5.0)
        for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
            form = await do(environment, form, typing(form, name, text))

        acting = asyncio.ensure_future(do(environment, form, click(form, "button", "Create order")))
        deadline = time.monotonic() + 5.0
        while ("POST", "/new") not in app.requests:
            # A click that is refused sends no form, and this wait would then have no end. An action
            # that ended before the form went out says here what ended it.
            if acting.done():
                await acting
                pytest.fail("the action ended, and the form was not sent")
            if time.monotonic() > deadline:
                acting.cancel()
                await asyncio.wait({acting}, timeout=5.0)  # it has ended before the browser is closed
                pytest.fail("the form was not sent within five seconds of the click")
            await asyncio.sleep(0.01)
        await own_browser.aclose()  # the browser ends while the application works on the change

        with pytest.raises(
            EnvironmentFailure, match="the session ended after the action was sent"
        ) as failure:
            await acting
        assert not isinstance(failure.value, Refused), "a refusal would say that nothing was sent"
        deadline = time.monotonic() + 5.0
        while len(app.orders) < 10 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert len(app.orders) == 10, "the application made the change"
    finally:
        await web.close()


async def test_an_element_that_left_the_page_since_it_was_read_is_refused(web):
    environment = web.environment(web.app(), path="/report", sign_in=None)
    report = await environment.open()
    button = next(e for e in report.elements if e.name == "Work it out")
    await environment._page.evaluate("document.getElementById('sum').remove()")  # noqa: SLF001

    with pytest.raises(InvalidAction, match="button 'Work it out' is not on the page any more"):
        await environment._node(button)  # noqa: SLF001 - what every action asks before it acts


# ── What the web does by itself ──────────────────────────────────────────────


async def test_a_page_that_changes_by_itself_gets_a_new_version_and_refuses_the_old_one(web):
    """The click starts a timer in the page and shows nothing. The page looks settled, and is. Its message
    arrives much later. Nothing could have waited for it, so what protects the next action is the version."""
    environment = web.environment(web.app(), path="/late", sign_in=None)
    opened = await environment.open()

    asked = await do(environment, opened, click(opened, "button", "Ask for the report"))

    assert asked.stable and asked.messages == (), "the page had settled before its message came"
    later = asked
    deadline = time.monotonic() + 5.0
    while not later.messages and time.monotonic() < deadline:
        later = await environment.wait(timeout=0.2)

    assert later.messages == ("The night run is done",) and later.version > asked.version
    with pytest.raises(StaleObservation):
        await environment.act(Action("press", {"key": "tab"}), expected_version=asked.version)


async def test_a_slow_answer_is_not_settled_yet_and_is_not_a_failure(web):
    """The server takes longer over the form than the environment waits. That is a page that has not
    settled, with nothing lost: waiting shows the result, and the order is there once."""
    app = web.app(busy_seconds=1.2)
    environment, form = await at(web, ("link", "New order"), app=app, settle_timeout=0.3)
    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
        form = await do(environment, form, typing(form, name, text))
    started = time.monotonic()

    waiting = await do(environment, form, click(form, "button", "Create order"))

    assert time.monotonic() - started < 1.0, "the action came back at its own limit, not at the server's"
    assert waiting.stable is False and waiting.title == "Order desk: new order"
    # An action that comes now waits for the page, for as long as an action is given. The page that
    # arrives is another screen than the one the action was chosen on, so the action is not sent.
    with pytest.raises(StaleObservation):
        await do(environment, waiting, click(waiting, "button", "Create order"))

    arrived = await environment.wait(timeout=5.0)

    assert arrived.stable and arrived.messages == ("Order 1189 created",)
    assert len(app.orders) == 10 and [r for r in app.requests if r == ("POST", "/new")] == [("POST", "/new")]


async def test_an_action_on_a_page_that_does_not_arrive_in_the_time_of_an_action_is_refused(web):
    """The server takes longer than an action is given. The page cannot be read, so the action is refused
    with nothing sent: the form is not sent a second time."""
    app = web.app(busy_seconds=2.5)
    environment, form = await at(web, ("link", "New order"), app=app, settle_timeout=0.3, action_timeout=0.5)
    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
        form = await do(environment, form, typing(form, name, text))
    waiting = await do(environment, form, click(form, "button", "Create order"))
    began = time.monotonic()

    with pytest.raises(InvalidAction, match="the page is on its way to another one"):
        await do(environment, waiting, click(waiting, "button", "Create order"))

    assert 0.4 < time.monotonic() - began < 1.5, "it was waited for as long as an action is given"
    arrived = await environment.wait(timeout=5.0)
    assert arrived.stable and arrived.messages == ("Order 1189 created",)
    assert len(app.orders) == 10 and [r for r in app.requests if r == ("POST", "/new")] == [("POST", "/new")]


@pytest.mark.parametrize(
    "button, shown, asked_for",
    [
        ("Count the orders", "9 orders", "/report/count"),
        ("Show the picture", "The picture is shown.", "/report/picture"),
        ("Work it out", "The sum is 42.", None),
    ],
)
async def test_a_click_comes_back_when_the_page_has_finished_what_the_click_began(
    web, button, shown, asked_for
):
    """A page fills itself in after a click: by a request of its script, by a picture it loads, or step by
    step with its own timers. The action waits for the request, for the picture, and for the page to go
    quiet, so that what comes back is the page as the click left it."""
    app = web.app()
    environment = web.environment(app, path="/report", sign_in=None)
    report = await environment.open()

    after = await do(environment, report, click(report, "button", button))

    assert after.stable and after.body == shown
    assert asked_for is None or ("GET", asked_for) in app.requests
    assert (await environment.observe()).version == after.version, "nothing more changed afterwards"


@pytest.mark.parametrize("how", ["plain", "frame"])
async def test_a_form_that_goes_late_because_the_browser_is_busy_is_still_waited_for(web, how):
    """A form is sent a frame after the click that sends it, and a browser that has other work draws that
    frame late. Until then nothing on the page says that it will leave. The action waits by the page's own
    frames and not for a fixed time, so it comes back with the page the form led to, not with the form."""
    app = web.app()
    environment = web.environment(app, path=f"/held?how={how}", sign_in=None)
    notes = await environment.open()
    notes = await do(environment, notes, typing(notes, "Note", "call back"))

    kept = await do(environment, notes, click(notes, "button", "Keep"))

    assert kept.stable and kept.title == "Order desk: note kept"
    assert kept.messages == ("Note kept: call back",)


async def test_after_an_action_the_page_is_read_when_it_has_drawn_two_frames_however_late(web):
    """What a real click causes is held back until the page has drawn its next frame: a form is sent just
    after that frame, and not at the click. So the first reading after an action waits for two frames of
    the page, and not for a fixed time. Here the frames of the page come late, and the reading waits."""
    environment, find = await at(web, ("link", "Find an order"))
    await environment._page.evaluate(  # noqa: SLF001 - a browser whose frames come late
        "() => { const draw = window.requestAnimationFrame.bind(window); window.__drawn = 0;"
        " window.requestAnimationFrame = (then) =>"
        " setTimeout(() => draw((at) => { window.__drawn += 1; then(at); }), 30); }"
    )
    read, drawn = environment._read, []  # noqa: SLF001 - the moment in question is inside the environment
    sent_before = len(environment.sent)

    async def read_and_note_the_frames(limit=None):
        drawn.append((len(environment.sent), await environment._page.evaluate("window.__drawn")))  # noqa: SLF001
        return await read(limit)

    environment._read = read_and_note_the_frames  # noqa: SLF001

    typed = await do(environment, find, typing(find, "Order number", "1182"))

    after_the_action = [frames for sent, frames in drawn if sent == sent_before + 1]
    assert typed.stable and after_the_action[0] == 2, f"frames drawn at each reading: {drawn}"


async def test_a_page_that_draws_no_frames_is_not_waited_for_long(web):
    """A page that nobody can see draws no frames. The wait for two frames then ends by the page's own
    clock, so an action on such a page costs a quarter of a second more, and not the whole limit."""
    environment, find = await at(web, ("link", "Find an order"))
    await environment._page.evaluate("window.requestAnimationFrame = () => 0")  # noqa: SLF001 - no frame is drawn
    started = time.monotonic()

    typed = await do(environment, find, typing(find, "Order number", "1182"))

    assert typed.stable and time.monotonic() - started < 2.0


async def test_a_page_that_has_begun_to_leave_is_not_settled_before_any_request_is_seen(web):
    """The browser tells of a request a moment after the page has begun to leave for it. In that moment the
    page looks finished: complete, quiet, and nothing on its way. The page itself notes that it is leaving,
    so it is not taken for settled. Here the environment is told of no request at all."""
    app = web.app(busy_seconds=0.4)
    environment = web.environment(app)
    environment._request_started = lambda request: None  # noqa: SLF001 - as if no request were ever told of
    menu = await environment.open()
    form = await do(environment, menu, click(menu, "link", "New order"))
    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "2")):
        form = await do(environment, form, typing(form, name, text))

    created = await do(environment, form, click(form, "button", "Create order"))

    assert created.stable and created.messages == ("Order 1189 created",)
    assert [r for r in app.requests if r == ("POST", "/new")] == [("POST", "/new")]


async def test_a_page_that_left_for_nothing_is_settled_again_after_a_while(web):
    """A page says that it is leaving, and what it left for is no page: a download, or an answer with
    nothing in it. The page stays. It is waited for as long as a page is given to leave, and is then taken
    for settled as it is."""
    app = web.app()
    environment = web.environment(app, path="/held", sign_in=None)
    notes = await environment.open()
    started = time.monotonic()

    after = await do(environment, notes, click(notes, "link", "A link that leads nowhere"))

    waited = time.monotonic() - started
    assert after.stable and after.title == "Order desk: notes" and after.version == notes.version
    assert 0.9 < waited < 3.0, (
        f"waited {waited:.2f} s: for as long as a page is given to leave, and not for ever"
    )
    assert ("GET", "/nothing") in app.requests


async def test_a_page_built_from_blocks_is_read_as_a_person_sees_it(web):
    """A business application of today: its rows, its choice and its labels are plain blocks, and its
    buttons show a drawing. A person sees a table, a dropdown, a labelled field and two results."""
    app = web.app()
    environment = web.environment(app, path="/staff", sign_in=None)

    page = await environment.open()

    shown = [(e.role, e.name, e.value) for e in page.elements]
    assert shown == [
        ("field", "Employee Name", ""),
        ("button", "Job Title", "-- Select --"),
        ("row", "0001", "Amelia Brown, QA Lead"),
        ("checkbox", "0001", "off"),
        ("button", "pencil fill (0001)", ""),
        ("button", "trash (0001)", ""),
        ("row", "0002", "Ben Carter, Sales Manager"),
        ("checkbox", "0002", "off"),
        ("button", "pencil fill (0002)", ""),
        ("button", "trash (0002)", ""),
        ("link", "ACME LIMITED", "00445790 - Incorporated on 27 November 1947 | 1 High Street, London"),
        ("link", "ACME LIMITED", "09384423 - Incorporated on 12 January 2015 | 2 Low Road, Leeds"),
    ], shown
    assert page.body == "Id Name Job Title Actions", "what an element tells is not told again as text"


async def test_a_choice_that_is_a_block_is_opened_and_one_of_its_options_is_taken(web):
    app = web.app()
    environment = web.environment(app, path="/staff", sign_in=None)
    page = await environment.open()

    opened = await do(environment, page, click(page, "button", "Job Title"))
    options = [
        e.name for e in opened.elements if e.role == "button" and e.name in ("QA Lead", "Sales Manager")
    ]
    assert options == ["QA Lead", "Sales Manager"], (
        "the options are there to be clicked once the choice is open"
    )

    chosen = await do(environment, opened, click(opened, "button", "Sales Manager"))
    assert ("button", "Job Title", "Sales Manager") in [(e.role, e.name, e.value) for e in chosen.elements]

    edited = await do(environment, chosen, click(chosen, "button", "pencil fill (0002)"))
    assert "Editing 0002" in edited.body, (
        "a button that shows a drawing is clicked by the name of the drawing"
    )


@pytest.mark.parametrize("what", ["line", "picture", "older", "unanswered"])
async def test_a_request_that_never_ends_does_not_keep_the_page_from_settling(web, what):
    """A real page kept one request open for good, and never counted as settled: every action on it waited
    for the whole time a screen is given, and was then reported as still changing."""
    app = web.app()
    environment = web.environment(app, path=f"/open-line?what={what}", sign_in=None, settle_timeout=8.0)
    started = time.monotonic()

    page = await environment.open()

    assert page.stable and "ready" in page.body, page
    assert time.monotonic() - started < 6.0, "it settled, and was not given up on at the end of the time"
    again = await environment.wait(timeout=8.0)
    assert again.stable and again.version == page.version


@pytest.mark.parametrize("what", ["line", "picture", "older", "unanswered"])
async def test_a_request_that_never_ends_is_waited_for_once_and_not_after_every_action(web, what):
    """A real site kept one request open for as long as its page was shown: the answer had come, and the
    browser never said that the request had ended. Every action on the page waited for it anew, a second
    and a half each time."""
    app = web.app()
    waited_for = 2.0  # how long a request that does not end is waited for, here
    environment = web.environment(
        app, path=f"/open-line?what={what}", sign_in=None, settle_timeout=8.0, hung=waited_for
    )
    page = await environment.open()
    assert page.stable and "ready" in page.body, page

    for count in (1, 2):
        started = time.monotonic()
        page = await do(environment, page, click(page, "button", "Note it"))
        took = time.monotonic() - started
        assert page.stable and f"Noted {count}" in page.body, page
        assert took < waited_for, f"action {count} waited {took:.2f} s for a request that was given up on"


@pytest.mark.parametrize("what", ["line", "picture", "older", "unanswered"])
async def test_what_an_action_asks_for_is_waited_for_on_a_page_whose_older_request_was_given_up_on(web, what):
    """Only the request that was given up on is not waited for again. One that an action causes is."""
    app = web.app()
    environment = web.environment(app, path=f"/open-line?what={what}", sign_in=None, settle_timeout=8.0)
    page = await environment.open()
    assert page.stable, page

    shown = await do(environment, page, click(page, "button", "Show the picture"))

    assert shown.stable and "The picture is shown." in shown.body, (
        "the page was read before the picture that the click asked for had arrived"
    )


@pytest.mark.parametrize("what", ["older", "unanswered"])
async def test_what_a_script_asks_for_after_its_older_request_was_given_up_on_is_waited_for(web, what):
    """The page holds every request of its script as under way, the one that never ends among them. Each has
    a number of its own, so the one that a click begins is not taken for the one that was given up on."""
    app = web.app()
    app.late_seconds = 0.6  # the count takes longer than a page is given to go quiet
    environment = web.environment(app, path=f"/open-line?what={what}", sign_in=None, settle_timeout=8.0)
    page = await environment.open()
    assert page.stable, page

    counted = await do(environment, page, click(page, "button", "Ask for the count"))

    assert counted.stable and f"There are {len(app.orders)} orders." in counted.body, (
        "the page was read before what the click asked for was answered"
    )


async def test_a_request_that_was_given_up_on_and_ended_later_leaves_the_next_one_waited_for(web):
    app = web.app()
    app.late_seconds = 1.0
    environment = web.environment(
        app, path="/open-line?what=slow", sign_in=None, settle_timeout=8.0, hung=0.3
    )
    started = time.monotonic()
    page = await environment.open()
    assert page.stable and time.monotonic() - started < 0.9, "given up on, before it was answered"
    await asyncio.sleep(1.2)  # and now it is answered
    app.late_seconds = 0.15  # the next one is answered within the time a request is waited for

    counted = await do(environment, page, click(page, "button", "Ask for the count"))

    assert counted.stable and f"There are {len(app.orders)} orders." in counted.body


async def started_its_worker(environment):
    """The page that starts a worker, once the worker answers for it."""
    page = await environment.open()
    for _ in range(100):
        if "ready" in page.body:
            return page
        page = await environment.wait(timeout=0.2)
    raise AssertionError(f"the worker of the page did not start: {page.body!r}")


async def test_a_request_that_a_worker_of_the_page_answers_is_waited_for(web):
    """A page may start a worker that answers its requests inside the browser. Of such a request the
    browser tells only when it has ended. Until then nobody but the page knows that it is under way: the
    page itself holds what its script asks for, from the moment it asks."""
    app = web.app()
    environment = web.environment(app, path="/worker", sign_in=None)
    page = await started_its_worker(environment)

    answered = await do(environment, page, click(page, "button", "Ask the worker"))

    assert answered.stable and "It was answered by the worker." in answered.body, (
        "the page was read before the worker had answered"
    )


async def test_a_request_that_a_worker_never_answers_is_given_up_on_and_the_next_one_is_waited_for(web):
    """Each request of a page's script has a number, so the one that a click begins is not taken for the
    one that was given up on. And one that has ended is under way no more: it is not waited for a second
    time when the next action comes."""
    app = web.app()
    environment = web.environment(app, path="/worker?what=never", sign_in=None, settle_timeout=8.0, hung=1.0)
    started = time.monotonic()
    page = await started_its_worker(environment)
    took = time.monotonic() - started

    first = await do(environment, page, click(page, "button", "Ask the worker"))
    began = time.monotonic()
    second = await do(environment, first, click(first, "button", "Ask the worker"))
    then = time.monotonic() - began

    assert page.stable and took < 6.0, f"the page with a request that never ends did not settle: {took:.1f} s"
    assert first.stable and "It was answered by the worker." in first.body
    assert second.stable and then < app.worker_ms / 1000 + 0.8, (
        f"the second request took {then:.2f} s: the first, which had ended, was waited for once more"
    )


async def test_waits_that_are_shorter_than_the_time_for_a_request_add_up_to_it(web):
    """The time a request is waited for counts from the action. A wait does not start it again: a model
    that waits a little, several times, would otherwise never see the page settle."""
    app = web.app()
    environment = web.environment(
        app, path="/open-line?what=line", sign_in=None, settle_timeout=0.4, hung=1.0
    )
    page = await environment.open()
    assert not page.stable, "0.4 s were given, and a request is waited for during one second here"

    for _ in range(8):
        page = await environment.wait(timeout=0.4)
        if page.stable:
            break

    assert page.stable and "ready" in page.body, page


async def test_a_notice_that_fades_before_it_is_taken_away_is_gone_when_the_click_comes_back(web):
    """A real site's notice faded for 0.4 seconds after its button was clicked, and was taken away then. The
    click came back with the notice still on the page, and the action after it was refused, because the
    screen had changed by then."""
    app = web.app()
    environment = web.environment(app, path="/fading", sign_in=None)
    page = await environment.open()
    assert "This desk keeps notes about your visit." in page.body

    closed = await do(environment, page, click(page, "button", "Close the notice"))

    assert closed.stable and "This desk keeps notes about your visit." not in closed.body, closed.body
    assert "Close the notice" not in [e.name for e in closed.elements]
    later = await environment.wait(timeout=1.0)
    assert later.version == closed.version, "nothing changed by itself after the click came back"


async def test_what_moves_for_long_or_for_good_is_not_waited_for(web):
    """A wheel that turns for good and a bar that fills for twenty seconds say nothing about when to read."""
    app = web.app()
    environment = web.environment(app, path="/fading", sign_in=None)
    started = time.monotonic()
    page = await environment.open()

    filling = await do(environment, page, click(page, "button", "Fill the bar"))

    assert page.stable and filling.stable
    assert time.monotonic() - started < 3.0, "neither the wheel nor the bar was waited for"


async def test_a_line_that_a_page_keeps_open_for_news_is_not_waited_for_at_all(web):
    """Such a line is meant to stay open. A page that has one would make every action wait."""
    app = web.app()
    environment = web.environment(
        app, path="/open-line?what=stream", sign_in=None, settle_timeout=3.0, hung=60.0
    )

    page = await environment.open()

    assert page.stable and page.body == "ready", "settled, though a request is waited for a minute here"


async def test_a_page_that_is_still_arriving_is_not_taken_for_a_page_with_nothing_on_it(web):
    """A real application answered its sign-in with a page whose text came slowly. Nothing on it changed
    for a while, since nothing was there yet, and it was read as a settled page that holds nothing."""
    app = web.app()
    environment = web.environment(app, path="/slow-page?to=it", sign_in=None, settle_timeout=8.0)
    before = await environment.open()

    page = await do(environment, before, click(before, "link", "The page that arrives slowly"))

    assert page.stable and page.title == "Order desk: slowly" and page.body == "All of it has arrived.", page


async def test_a_link_to_another_site_is_not_followed(web):
    app = web.app()
    environment, menu = await at(web, app=app)

    refused = await do(environment, menu, click(menu, "link", "Help"))

    assert environment.refused_addresses == [app.help_address]
    assert refused.title == "Not allowed" and refused.messages == (
        "This address is outside the sites this session may use. Nothing was requested from it.",
    )
    assert (await do(environment, refused, Action("back"))).title == "Order desk: main menu"


async def test_a_site_that_is_named_as_allowed_is_followed(web):
    other = web.app(signed_on=True)
    app = web.app()
    app.help_address = other.address + "/late"
    environment = web.environment(app, allowed=[other.address])
    menu = await environment.open()

    there = await do(environment, menu, click(menu, "link", "Help"))

    assert there.title == "Order desk: night run" and environment.refused_addresses == []


# ── One tab ──────────────────────────────────────────────────────────────────

# The menu's link to the help pages, as the page's own scripts find it.
_HELP = "[...document.links].find((link) => link.textContent === 'Help')"


async def tabs(environment) -> list:
    """The addresses of the session's browser tabs, once a tab that was going to open has opened."""
    await asyncio.sleep(0.3)
    return [page.url for page in environment._context.pages]


async def test_a_link_that_opens_a_new_tab_opens_in_the_session_tab(web):
    other = web.app(signed_on=True)
    app = web.app()
    app.help_address = other.address + "/late"
    environment = web.environment(app, allowed=[other.address])
    menu = await environment.open()
    await environment._page.evaluate(f"{_HELP}.target = '_blank'")

    there = await do(environment, menu, click(menu, "link", "Help"))

    assert there.title == "Order desk: night run"
    assert await tabs(environment) == [other.address + "/late"]
    assert (await do(environment, there, Action("back"))).title == "Order desk: main menu"


async def test_a_link_that_opens_another_site_in_a_new_tab_is_refused_in_the_session_tab(web):
    """A real site's links to other sites opened new tabs. The guard refused them, but the reading was of the
    tab that stayed: the agent was told that nothing changed, and waited."""
    app = web.app()
    environment, menu = await at(web, app=app)
    await environment._page.evaluate(f"{_HELP}.target = '_blank'")

    refused = await do(environment, menu, click(menu, "link", "Help"))

    assert refused.title == "Not allowed" and refused.messages == (
        "This address is outside the sites this session may use. Nothing was requested from it.",
    )
    assert environment.refused_addresses == [app.help_address]
    assert await tabs(environment) == [app.help_address]


async def test_a_page_whose_links_all_open_new_tabs_opens_them_in_the_session_tab(web):
    environment, menu = await at(web)
    await environment._page.evaluate(
        "document.head.append(Object.assign(document.createElement('base'), {target: '_blank'}))"
    )

    found = await do(environment, menu, click(menu, "link", "Find an order"))

    assert found.title == "Order desk: find an order" and len(await tabs(environment)) == 1


async def test_a_window_that_a_script_opens_opens_in_the_session_tab(web):
    environment, menu = await at(web)
    await environment._page.evaluate(
        "[...document.links].find((link) => link.textContent === 'Find an order').addEventListener('click', "
        "(event) => { event.preventDefault(); window.open('/find', 'finder', 'width=400'); })"
    )

    found = await do(environment, menu, click(menu, "link", "Find an order"))

    assert found.title == "Order desk: find an order" and len(await tabs(environment)) == 1


@pytest.mark.parametrize(
    "sent_by",
    [
        "",  # its button
        "document.querySelector('button').addEventListener('click', (event) => "
        "{ event.preventDefault(); document.querySelector('form').submit(); })",  # a script, with no event to see
    ],
    ids=["by its button", "by a script"],
)
async def test_a_form_that_is_sent_to_a_new_tab_is_sent_in_the_session_tab(web, sent_by):
    environment, find = await at(web, ("link", "Find an order"))
    await environment._page.evaluate(f"document.querySelector('form').target = '_blank'; {sent_by}")
    typed = await do(environment, find, typing(find, "Order number", "nothing"))

    said = await do(environment, typed, click(typed, "button", "Find"))

    assert said.messages == ("No order nothing",) and len(await tabs(environment)) == 1


async def test_a_tab_that_opens_all_the_same_is_closed_and_the_next_reading_says_so(web):
    environment, menu = await at(web)

    # As a browser may open one, past what a page's script can turn into the session's tab.
    stray = await environment._context.new_page()
    await tabs(environment)
    now = await environment.observe()

    assert stray.is_closed() and len(await tabs(environment)) == 1
    assert now.messages[-1] == (
        "Another tab opened, at an address not yet known. This session works in one tab: it was closed."
    )
    assert now.version != menu.version, "an action on the older reading is refused, so the agent looks again"
    found = await do(environment, now, click(now, "link", "Find an order"))
    assert found.title == "Order desk: find an order" and "Another tab" not in " ".join(found.messages)


def sent_on(app, to: str) -> str:
    """An address of ``app`` that answers by sending the browser on to ``to``: a redirect."""
    return app.address + "/away?to=" + quote(to, safe="")


async def test_a_start_page_that_sends_the_browser_to_another_site_is_not_signed_on_there(web):
    """The other site is asked for nothing. The session is not opened, and the stored sign-on is typed into
    no form."""
    other = web.app()
    environment = web.environment(web.app(), path="/away?to=" + quote(other.address + "/signon", safe=""))

    with pytest.raises(EnvironmentFailure, match=re.escape(f"went to {other.address}, which is not among")):
        await environment.open()

    assert other.requests == [] and not other.signed_on


async def test_a_redirect_to_another_site_asks_that_site_for_nothing_and_only_going_back_is_possible(web):
    """Playwright does not ask the guard of requests about the next address of a redirect, so the browser
    went there. The other site's page was not read, but it ran in the session's tab: it could ask a
    question in a box of the browser's own, and send a form of its own making to the application."""
    other = web.app()
    app = web.app()
    app.help_address = sent_on(app, other.address + "/signon")
    environment, menu = await at(web, app=app)

    there = await do(environment, menu, click(menu, "link", "Help"))

    assert other.requests == [], "the other site was asked for nothing"
    assert environment.refused_addresses == [other.address + "/signon"]
    assert there.title == "Not allowed" and there.elements == () and there.body == ""
    assert there.messages == (
        "This address is outside the sites this session may use. Nothing was requested from it.",
    )
    with pytest.raises(InvalidAction, match="this page is outside the sites this session may use"):
        await do(environment, there, Action("press", {"key": "enter"}))
    assert (await do(environment, there, Action("back"))).title == "Order desk: main menu"


async def test_a_redirect_is_held_to_the_allowed_sites_at_every_address_that_it_leads_to(web):
    """One that stays within the allowed sites is followed, to another site as well. One that leaves them
    after an address that is allowed is stopped where it leaves."""
    other, elsewhere = web.app(signed_on=True), web.app()
    stays, leaves = web.app(), web.app()
    stays.help_address = sent_on(stays, other.address + "/late")
    leaves.help_address = sent_on(leaves, sent_on(leaves, elsewhere.address + "/signon"))
    followed = web.environment(stays, allowed=[other.address])
    stopped = web.environment(leaves)

    menu = await followed.open()
    there = await do(followed, menu, click(menu, "link", "Help"))
    menu = await stopped.open()
    refused = await do(stopped, menu, click(menu, "link", "Help"))

    assert there.title == "Order desk: night run" and followed.refused_addresses == []
    assert refused.title == "Not allowed" and stopped.refused_addresses == [elsewhere.address + "/signon"]
    assert sum(path.startswith("/away?to=") for _, path in leaves.requests) == 2, "its own two were asked"
    assert elsewhere.requests == [], "and the site that the second one leads to was asked for nothing"


async def test_a_secret_that_a_form_puts_into_the_address_is_hidden_there_too(web):
    """A form that is sent by GET puts what was typed into the next address, encoded for an address."""
    card = "4111 1111 1111 1111"
    credentials = {**CREDENTIALS, "card": card}.__getitem__
    environment = web.environment(web.app(), path="/held", sign_in=None, credentials=credentials)
    notes = await environment.open()
    typed = await do(environment, notes, typing(notes, "Note", Secret("card")))

    kept = await do(environment, typed, click(typed, "button", "Keep"))

    assert kept.title == "Order desk: note kept" and "/held?note=" in kept.address
    assert "4111" not in kept.address + " ".join(kept.messages) and "(hidden)" in kept.address, kept.address


async def test_a_sign_on_that_is_sent_in_the_address_leaves_the_password_hidden_there(web):
    """An older kind of application sends its sign-on form in the address and answers there. The stored
    password is a secret of the session from then on, as a secret typed by its name is."""
    environment = web.environment(web.app(sign_on_by_get=True))

    menu = await environment.open()

    assert menu.title == "Order desk: main menu" and "/signon?user=clerk&password=" in menu.address
    assert CREDENTIALS["password"] not in menu.address and "password=(hidden)" in menu.address, menu.address


async def test_a_failure_before_anything_is_sent_is_a_refusal_and_not_an_unknown_outcome(web):
    """A stored secret that is not there: nothing was sent, so nothing is unknown about the application."""
    environment, find = await at(web, ("link", "Find an order"))

    with pytest.raises(InvalidAction, match="nothing was sent"):
        await do(environment, find, typing(find, "Order number", Secret("no-such-secret")))


async def test_a_sign_on_that_is_answered_late_is_not_taken_for_a_refusal(web):
    """The application takes longer to answer the sign-on than a page is given to settle. That is a failure
    to be tried again: a refusal would keep every conversation from the application for ten minutes."""
    environment = web.environment(web.app(sign_on_seconds=2.0), settle_timeout=1.0)

    with pytest.raises(EnvironmentFailure, match="the sign-on was not answered in time") as failed:
        await environment.open()

    assert not isinstance(failed.value, SignOnRefused)
    again = web.environment(web.app(sign_on_seconds=0.5), settle_timeout=3.0)
    assert (await again.open()).title == "Order desk: main menu", "with time enough it signs on"


async def test_a_browser_that_went_away_is_started_again_for_the_next_session(web):
    """The browser's process can end, killed for its memory for example. The next session starts another."""
    own = Chromium(executable_path=web.browser._options.get("executable_path"))  # noqa: SLF001
    try:
        await (await own.new_context()).close()
        await own._browser.close()  # noqa: SLF001 - as the end of its process leaves it

        context = await own.new_context()

        assert own._browser.is_connected()  # noqa: SLF001
        await context.close()
    finally:
        await own.aclose()


async def test_a_browser_that_cannot_be_started_leaves_no_driver_running():
    """Every try starts Playwright's driver, a process of its own, before the browser."""
    own = Chromium(executable_path="/no/such/browser")

    for _ in range(2):
        with pytest.raises(Exception, match="no/such/browser"):
            await own.new_context()

        assert own._playwright is None  # noqa: SLF001 - stopped, not left for the next try to replace


async def test_a_sign_in_names_its_fields_and_its_button(web):
    app = web.app()
    wrong_names = web.environment(app, sign_in=SignIn(user_field="Login"))

    with pytest.raises(EnvironmentFailure, match="the sign-on page has no field 'Login'"):
        await wrong_names.open()

    assert not app.signed_on
