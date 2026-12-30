"""A frame inside a page: a document of its own, read where it stands and acted on as part of the page.

An application of the older kind keeps its form in a frame, or is made of frames and nothing else, and a
page of today shows a form of another site that way. The reader read the page's own document only, so
such a page showed nothing to act on. The pages are the test desk's, on a local port: nothing here needs a
model or CUGA's server.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from cuga.backend.computer_use import Action, Secret

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

BEFORE, AFTER = ("link", "Start again"), ("button", "Outside the frame")
IN_THE_FRAME = [
    ("field", "Customer"),
    ("choice", "Size"),
    ("button", "Send"),
    ("button", "Send at once"),
]


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


def typing(observation, name, text) -> Action:
    return Action("type", {"element": element(observation, "field", name), "text": text})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


def named(observation):
    return [(e.role, e.name) for e in observation.elements]


def frames(web: Web, what: str = "", **options):
    app = web.app()
    return app, web.environment(
        app, path="/frames" + (f"?what={what}" if what else ""), sign_in=None, **options
    )


async def test_what_stands_in_a_frame_is_read_where_the_frame_stands(web: Web):
    """Its elements come between the ones before the frame and the ones after it, and so does its text."""
    _, environment = frames(web)

    page = await environment.open()

    assert page.stable and page.title == "Order desk: frames" and page.address.endswith("/frames")
    assert named(page) == [BEFORE, *IN_THE_FRAME, AFTER]
    assert page.body.splitlines() == ["Above the frame.", "Inside the frame.", "Below the frame."], (
        "and the words inside the mark of the frame, for a browser that shows no frames, are not read"
    )
    assert page.messages == ()


async def test_a_document_that_can_be_written_in_as_a_whole_is_a_field_and_is_typed_into(web: Web):
    """An editor of the older kind keeps its text in a frame whose whole document can be written in: its
    mark says so, or its script switches it to writing. The document is one field. It is named as it
    names itself, or as the frame that shows it is named, and what it holds is its value and no text of
    the page."""
    app, environment = frames(web, "editor")
    page = await environment.open()

    written = await do(environment, page, typing(page, "Message", "Deliver after ten"))
    noted = await do(environment, written, typing(written, "Note to the driver", "Leave it at the gate"))
    saved = await do(environment, noted, click(noted, "button", "Save the message"))

    fields = [(e.name, e.value, e.editable) for e in page.elements if e.role == "field"]
    assert fields == [("Message", "Write here.", True), ("Note to the driver", "No note yet.", True)]
    assert named(page) == [
        BEFORE,
        ("field", "Message"),
        ("field", "Note to the driver"),
        ("button", "Save the message"),
        AFTER,
    ]
    assert page.body.splitlines() == ["Above the frame.", "Below the frame."]
    assert [e.value for e in noted.elements if e.role == "field"] == [
        "Deliver after ten",
        "Leave it at the gate",
    ]
    assert saved.messages == ("Saved: Deliver after ten / Leave it at the gate",)
    assert app.said == [("Deliver after ten", "Leave it at the gate")]


async def test_a_frame_that_stands_after_much_text_is_read_where_it_stands_and_shown_with_that_part(web: Web):
    """A page that says a great deal before its frame holds more than a screen shows. What the frame says
    stands where the frame does, among the lines of the page, and what it holds is shown with the part of
    the page that the frame stands in."""
    _, environment = frames(web, "after-much")

    page = await environment.open()
    end = await do(environment, page, Action("press", {"key": "end"}))
    typed = await do(environment, end, typing(end, "Customer", "Dana Levi"))

    lines = page.body.splitlines()
    assert named(page) == [BEFORE, *IN_THE_FRAME, AFTER], "the observation holds all of the page"
    assert lines[:2] == ["Above the frame.", "Line 1 of a page that says a great deal before its frame."]
    assert lines[200:] == [
        "Line 200 of a page that says a great deal before its frame.",
        "Inside the frame.",
        "Below the frame.",
    ]
    shown, said = page.shown_at_once()
    assert [(one.role, one.name) for one in shown] == [BEFORE] and "Inside the frame." not in said
    shown, said = end.shown_at_once()
    assert [(one.role, one.name) for one in shown] == [*IN_THE_FRAME, AFTER] and list(said[-2:]) == lines[-2:]
    assert typed.part == end.part and [e.value for e in typed.elements if e.name == "Customer"] == [
        "Dana Levi"
    ]


async def test_the_end_key_goes_to_the_end_of_a_frame_that_holds_nothing_to_act_on(web: Web):
    """A list in a frame loads its next rows when the frame is scrolled to its end. The key goes to the
    end of every document that was read, also of one with nothing in it to act on."""
    app, environment = frames(web, "endless")
    page = await environment.open()

    more = await do(environment, page, Action("press", {"key": "end"}))

    def rows(observation):
        return [line for line in observation.body.splitlines() if line.startswith("Row ")]

    assert rows(page) == [f"Row {n}" for n in range(1, 21)] and named(page) == [BEFORE, AFTER]
    assert rows(more) == [f"Row {n}" for n in range(1, 41)] and more.stable
    assert sum(path.startswith("/endless/more") for _, path in app.requests) == 1


async def test_a_frame_that_answers_late_still_shows_the_frames_that_it_holds(web: Web):
    """All the frames of a page share one short wait. A frame that takes longer answers the reading after:
    what it said is kept under the number it was asked with. The frames that it holds are found by that
    number. Found by the number of the later reading they were not found at all, and a page on a slow
    machine settled without what its inner frames hold, and said nothing."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    app, environment = frames(web, "nested")
    evaluate, slow = Frame.evaluate, []

    async def late_at_first(frame, expression, arg=None):
        if expression is driver._READ and frame.url.endswith("/frames/outer") and not slow:  # noqa: SLF001
            slow.append(arg["reading"])
            await asyncio.sleep(0.4)
        return await evaluate(frame, expression, arg)

    Frame.evaluate = late_at_first
    try:
        page = await environment.open()
        typed = await do(environment, page, typing(page, "Customer", "Lea"))
    finally:
        Frame.evaluate = evaluate

    assert slow, "the outer frame was read"
    assert named(page) == [BEFORE, *IN_THE_FRAME, AFTER], "what the inner frame holds is missing"
    assert "Inside the frame." in page.body and page.messages == ()
    assert [e.value for e in typed.elements if e.name == "Customer"] == ["Lea"]


async def test_an_action_is_held_against_a_page_whose_frames_have_all_answered(web: Web):
    """Before an action is sent, the page is read once more: the action names the screen it was chosen
    on. A frame that takes longer than the short wait of the frames was left out of that reading, so
    the page seemed another one, and the action was refused: "the screen changed". On a machine that
    is busy this happened to every action on a page with frames."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    app, environment = frames(web)
    page = await environment.open()
    evaluate, slow = Frame.evaluate, []

    async def late_once_more(frame, expression, arg=None):
        if expression is driver._READ and frame.url.endswith("/frames/form") and len(slow) < 2:  # noqa: SLF001
            slow.append(arg["reading"])
            await asyncio.sleep(0.35)
        return await evaluate(frame, expression, arg)

    Frame.evaluate = late_once_more
    try:
        typed = await do(environment, page, typing(page, "Customer", "Lea"))
    finally:
        Frame.evaluate = evaluate

    assert slow, "the frame was read, and took its time"
    assert [e.value for e in typed.elements if e.name == "Customer"] == ["Lea"]
    assert named(typed) == [BEFORE, *IN_THE_FRAME, AFTER]


async def test_a_frame_that_answers_no_more_holds_an_action_no_longer_than_an_action_is_given(web: Web):
    """A frame that answered when the screen was made, and answers no reading after that: the action is
    refused, since the page is no longer the one it was chosen on, and it is refused in the time that
    an action is given."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import StaleObservation
    from cuga.backend.computer_use import web as driver

    app, environment = frames(web, action_timeout=0.6)
    page = await environment.open()
    evaluate = Frame.evaluate

    async def never(frame, expression, arg=None):
        if expression is driver._READ and frame.url.endswith("/frames/form"):  # noqa: SLF001
            await asyncio.sleep(30)
        return await evaluate(frame, expression, arg)

    Frame.evaluate = never
    began = time.monotonic()
    try:
        with pytest.raises(StaleObservation):
            await do(environment, page, typing(page, "Customer", "Lea"))
    finally:
        Frame.evaluate = evaluate
    took = time.monotonic() - began

    assert 0.5 < took < 1.8, f"the action was held for {took:.1f} s"
    assert app.framed == [], "nothing was sent"


async def test_a_frame_whose_document_goes_away_while_it_is_read_is_waited_for(web: Web):
    """A frame that is between two documents, as after its form was sent, fails its reading. The next
    document is on its way: the page has not settled before that one is read."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    _, environment = frames(web)
    evaluate, until = Frame.evaluate, time.monotonic() + 0.7

    async def between_two(frame, expression, arg=None):
        if expression is driver._READ and frame.parent_frame is not None and time.monotonic() < until:  # noqa: SLF001
            raise RuntimeError("the document went away")
        return await evaluate(frame, expression, arg)

    Frame.evaluate = between_two
    try:
        page = await environment.open()
    finally:
        Frame.evaluate = evaluate

    assert page.stable and named(page) == [BEFORE, *IN_THE_FRAME, AFTER], (
        "the page counted as settled while its frame had no document"
    )


async def test_a_frame_that_cannot_be_asked_about_is_left_out_and_the_page_is_read_all_the_same(web: Web):
    """A frame may go away between the reading of its page and the reading of what it holds."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    _, environment = frames(web)
    asked = Frame.evaluate_handle

    async def gone(frame, expression, arg=None):
        if expression is driver._FRAME_OF:  # noqa: SLF001 - the question about a frame itself
            raise RuntimeError("the frame is gone")
        return await asked(frame, expression, arg)

    Frame.evaluate_handle = gone
    try:
        page = await environment.open()
    finally:
        Frame.evaluate_handle = asked

    assert page.stable and named(page) == [BEFORE, AFTER]
    assert page.body.splitlines() == ["Above the frame.", "Below the frame."] and page.messages == ()


async def test_a_form_in_a_frame_is_filled_in_and_sent_as_any_form_is(web: Web):
    """Typing, choosing and clicking go to the document that holds the element. The frame then loads its
    answer, and the page has settled when the frame has."""
    app, environment = frames(web)
    page = await environment.open()

    typed = await do(environment, page, typing(page, "Customer", "Dana"))
    chosen = await do(
        environment, typed, Action("choose", {"element": element(typed, "choice", "Size"), "option": "large"})
    )
    sent = await do(environment, chosen, click(chosen, "button", "Send"))

    assert [e.value for e in typed.elements if e.name == "Customer"] == ["Dana"]
    assert [e.value for e in chosen.elements if e.name == "Size"] == ["large"]
    assert sent.stable and sent.messages == ("Sent for Dana, large",) and app.framed == [("Dana", "large")]
    assert sent.address == page.address, "the page stayed, and its frame went on"
    assert named(sent) == named(page)


async def test_an_element_in_a_frame_keeps_its_id_from_one_reading_to_the_next(web: Web):
    _, environment = frames(web)
    page = await environment.open()

    outside = await do(environment, page, click(page, "button", "Outside the frame"))
    typed = await do(environment, outside, typing(outside, "Customer", "Dana"))

    assert "Clicked outside" in outside.body
    ids = [[e.id for e in read.elements] for read in (page, outside, typed)]
    assert ids[0] == ids[1] == ids[2] and len(set(ids[0])) == 6
    again = await environment.observe()
    assert again.version == typed.version, "a page with a frame that stands still is the same screen"


async def test_a_frame_in_a_frame_is_read_and_acted_on_the_same_way(web: Web):
    app, environment = frames(web, "nested")
    page = await environment.open()

    typed = await do(environment, page, typing(page, "Customer", "Lea"))
    sent = await do(environment, typed, click(typed, "button", "Send"))

    assert named(page) == [BEFORE, *IN_THE_FRAME, AFTER]
    assert page.body.splitlines() == [
        "Above the frame.",
        "The outer frame.",
        "Inside the frame.",
        "Still the outer frame.",
        "Below the frame.",
    ]
    assert sent.messages == ("Sent for Lea, small",) and app.framed == [("Lea", "small")]


async def test_a_frame_of_another_site_is_not_read_and_the_page_says_so(web: Web):
    """What another site says inside a page would reach the model as if this site said it, and what is
    typed there goes to that site. It is read when the site is named as one the session may use."""
    app, environment = frames(web, "other")

    page = await environment.open()

    assert named(page) == [BEFORE, AFTER]
    assert page.body.splitlines() == ["Above the frame.", "Below the frame."]
    assert page.messages == (
        f"A part of this page comes from {app.other_site} and is not read: that site is outside the sites "
        "this session may use.",
    )


async def test_a_frame_that_a_redirect_sends_to_another_site_goes_there_and_is_not_read(web: Web):
    """Only the page's own move to another site is stopped, also where a redirect makes it. A frame may be
    sent to another site, as it may be given one: what it holds then is not read, and the page says so."""
    from urllib.parse import quote

    app = web.app()
    sent_on = app.address + "/away?to=" + quote(app.other_site + "/frames/form", safe="")
    environment = web.environment(app, path="/frames?what=from&at=" + quote(sent_on, safe=""), sign_in=None)

    page = await environment.open()

    assert ("GET", "/frames/form") in app.requests, "the frame went where it was sent"
    assert named(page) == [BEFORE, AFTER] and environment.refused_addresses == []
    assert page.messages == (
        f"A part of this page comes from {app.other_site} and is not read: that site is outside the sites "
        "this session may use.",
    )


async def test_a_frame_of_a_site_that_the_session_may_use_is_read_and_acted_on(web: Web):
    app = web.app()
    environment = web.environment(app, path="/frames?what=other", sign_in=None, allowed=[app.other_site])
    page = await environment.open()

    typed = await do(environment, page, typing(page, "Customer", "Omar"))
    sent = await do(environment, typed, click(typed, "button", "Send"))

    assert named(page) == [BEFORE, *IN_THE_FRAME, AFTER] and page.messages == ()
    assert sent.messages == ("Sent for Omar, small",) and app.framed == [("Omar", "small")]


async def test_a_frame_that_is_put_in_place_of_another_is_read_and_its_elements_keep_their_ids(web: Web):
    _, environment = frames(web, "replaced")
    page = await environment.open()

    another = await do(environment, page, click(page, "button", "Another form"))
    typed = await do(environment, another, typing(another, "Customer", "Noa"))

    assert another.messages == ("The second form",) and another.stable
    assert [e.id for e in another.elements] == [e.id for e in page.elements], (
        "the same form in the same place: what stands for an element that is gone takes over its id"
    )
    assert [e.value for e in typed.elements if e.name == "Customer"] == ["Noa"]


async def test_a_page_that_is_made_of_frames_only_is_read_and_a_link_opens_in_the_frame_it_names(web: Web):
    """The oldest kind of page: a menu in one frame, and the work in the frame beside it. A link of the
    menu names the frame it opens in. That is no other tab: the session's one tab holds that frame."""
    _, environment = frames(web, "set")
    page = await environment.open()

    second = await do(environment, page, click(page, "link", "The second form"))
    note = await do(environment, second, click(second, "link", "A note"))
    left = await do(environment, note, click(note, "link", "Leave the frames"))

    menu = [("link", "The second form"), ("link", "A note"), ("link", "Leave the frames")]
    assert page.title == "Order desk: frames" and named(page) == [*menu, *IN_THE_FRAME]
    assert page.body.splitlines() == ["Menu", "Inside the frame."]
    assert second.messages == ("The second form",) and named(second) == named(page)
    assert named(note) == menu and note.body.splitlines() == ["Menu", "Note 7."]
    assert left.title == "Note 1" and left.body == "Note 1." and left.elements == ()


async def test_frames_that_nobody_can_see_are_not_read(web: Web):
    """A frame is a common way to load something that is not shown: one with no size, one of a single
    point, one that is hidden, one inside something hidden."""
    app, environment = frames(web, "hidden")

    page = await environment.open()

    assert named(page) == [BEFORE, AFTER] and page.messages == ()
    assert page.body.splitlines() == ["Above the frame.", "Below the frame."]
    assert sum(path.startswith("/frames/form") for _, path in app.requests) == 5, "they were loaded"


async def test_of_very_many_frames_the_first_are_read_and_the_rest_are_counted(web: Web):
    _, environment = frames(web, "many")

    page = await environment.open()

    assert page.body.splitlines() == [
        "Above the frame.",
        *(f"Note {n}." for n in range(1, 13)),
        "Below the frame.",
    ]
    assert page.messages == ("3 more frames of this page are not read.",)


async def test_the_frames_of_a_page_are_counted_together_wherever_they_stand(web: Web):
    """So many frames of one page are read: of the page, and not of each document in it."""
    _, environment = frames(web, "spread")

    page = await environment.open()

    notes = [line for line in page.body.splitlines() if line.startswith("Note ")]
    assert len(notes) == 10, "two frames that hold eight each: the two, and ten of what they hold"
    assert page.messages == ("6 more frames of this page are not read.",)


async def test_frames_are_read_so_many_deep_and_no_deeper(web: Web):
    """A frame in a frame in a frame in a frame is read. What stands deeper is counted and told."""
    _, environment = frames(web, "deep")

    page = await environment.open()

    assert page.body.splitlines() == [
        "Above the frame.",
        "Level 6.",
        "Level 5.",
        "Level 4.",
        "Level 3.",
        "Below the frame.",
    ]
    assert page.messages == ("1 more frame of this page is not read.",)


async def test_a_question_that_a_frame_asks_is_the_screen_and_its_answer_goes_on_in_the_frame(web: Web):
    _, environment = frames(web)
    page = await environment.open()

    asked = await do(environment, page, click(page, "button", "Send at once"))
    answered = await do(environment, asked, click(asked, "answer", "OK"))

    assert asked.body == "Send it at once?" and [e.name for e in asked.elements] == ["OK", "Cancel"]
    assert answered.messages == ("Sent at once", 'The page asked: "Send it at once?" It was answered yes.')


async def test_a_secret_that_is_typed_into_a_frame_does_not_come_back_with_the_page(web: Web):
    app, environment = frames(web)
    page = await environment.open()

    typed = await do(environment, page, typing(page, "Customer", Secret("note")))
    sent = await do(environment, typed, click(typed, "button", "Send"))

    assert [e.value for e in typed.elements if e.name == "Customer"] == ["(hidden)"]
    assert sent.messages == ("Sent for (hidden), small",)
    assert app.framed == [("a-reason-nobody-may-log", "small")]


async def test_a_session_signs_on_where_the_sign_on_stands_in_a_frame(web: Web):
    """A desk that is shown inside a larger page has its sign-on there. The stored sign-on is typed into
    the fields that the reading holds, wherever they stand."""
    app = web.app()
    environment = web.environment(app, path="/frames?what=desk")

    page = await environment.open()

    assert app.signed_on and "Signed on as clerk" in page.messages
    assert ("link", "Find an order") in named(page) and AFTER in named(page)
    assert page.title == "Order desk: frames"


async def test_a_frame_that_the_page_writes_in_place_and_one_that_may_run_no_script_are_read(web: Web):
    _, environment = frames(web, "written")
    page = await environment.open()

    inside = await do(environment, page, click(page, "button", "Inside"))

    assert named(page) == [BEFORE, ("button", "Inside"), AFTER]
    assert page.body.splitlines() == ["Above the frame.", "Written in place.", "Note 5.", "Below the frame."]
    assert page.messages == () and inside.stable and inside.version == page.version


async def test_going_back_takes_a_frame_back_to_what_it_showed_before(web: Web):
    """What a frame loads is a step of the page's history, as a browser keeps it."""
    _, environment = frames(web)
    page = await environment.open()
    sent = await do(environment, page, click(page, "button", "Send"))

    back = await do(environment, sent, Action("back", {}))

    assert sent.messages == ("Sent for , small",) and back.messages == ()
    assert back.address == page.address and named(back) == named(page)


async def test_what_a_page_outside_the_sites_of_the_session_holds_is_not_read_either(web: Web):
    """The session stands on a page of another site, and that page shows a page of this site in a frame.
    Nothing of the page is read, and nothing is asked of what it holds. No link, form or redirect leads to
    such a page: the session goes there while the site is allowed, and the site is then taken from the
    allowed ones."""
    from urllib.parse import quote

    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    app = web.app()
    app.help_address = app.other_site + "/frames?what=from&at=" + quote(app.address + "/frames/form", safe="")
    environment = web.environment(app, allowed=[app.other_site])
    menu = await environment.open()
    there = await do(environment, menu, click(menu, "link", "Help"))
    environment._allowed.discard(app.other_site)  # noqa: SLF001 - as if a guard had let the page through
    asked, evaluate = [], Frame.evaluate

    async def counted(frame, expression, arg=None):
        if expression is driver._READ and frame.parent_frame is not None:  # noqa: SLF001 - the reading itself
            asked.append(frame.url)
        return await evaluate(frame, expression, arg)

    Frame.evaluate = counted
    try:
        outside = await environment.observe()
        again = await environment.observe()
    finally:
        Frame.evaluate = evaluate

    assert there.title == "Order desk: frames" and ("button", "Send") in named(there), "read while allowed"
    assert outside.title == "Not allowed" and outside.elements == () and outside.body == ""
    assert outside.messages == (
        "This page is outside the sites this session may use. A redirect led here. What it shows is not read, "
        "and nothing can be done on it: go back.",
    ), "what a page says that no guard answered for"
    assert environment.refused_addresses == [app.help_address]
    assert again == outside and ("GET", "/frames/form") in app.requests, "the page loaded its frame"
    assert asked == [], f"a frame of a page that is not read was read: {asked}"


def in_its_own_process(app, path: str, **options):
    """A browser that gives every site a process of its own, and an environment in it. The browser of these
    tests keeps a page and its frames in one process unless it is told otherwise, and there a frame that
    hangs is a page that hangs."""
    from cuga.backend.computer_use.web import Chromium, WebEnvironment

    from .conftest import _STARTED

    browser = Chromium(executable_path=_STARTED[0] if _STARTED else None, args=["--site-per-process"])
    return browser, WebEnvironment(browser, app.address + path, allowed=[app.other_site], **options)


async def test_a_frame_that_never_answers_is_given_up_on_once_and_the_page_says_so(web: Web):
    """A browser gives a frame of another site a process of its own, and a script that never comes back
    then holds up that frame and not the page. Such a frame answers no reading. It is waited for as a
    request is that never ends: once, and not at every reading after it."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    app = web.app()
    browser, environment = in_its_own_process(app, "/frames?what=busy", settle_timeout=8.0)
    asked, evaluate = [], Frame.evaluate

    async def counted(frame, expression, arg=None):
        if expression is driver._READ and "/frames/busy" in frame.url:  # noqa: SLF001 - the reading itself
            asked.append(arg["reading"])
        return await evaluate(frame, expression, arg)

    Frame.evaluate = counted
    try:
        started = time.monotonic()
        page = await environment.open()
        took = time.monotonic() - started
        began = time.monotonic()
        outside = await do(environment, page, click(page, "button", "Outside the frame"))
        then = time.monotonic() - began
        began = time.monotonic()
        for _ in range(5):
            await environment.observe()
        five = time.monotonic() - began
    finally:
        Frame.evaluate = evaluate
        await environment.close()
        await browser.aclose()

    assert len(asked) == 1, (
        f"the frame was asked {len(asked)} times: a reading that does not answer is waited for, and not "
        "asked for a second time"
    )
    assert five < 0.3, f"five readings of the page waited {five:.2f} s for the frame that was given up on"
    assert page.stable and took < 6.0, f"it was given up on at the end of the time: {took:.1f} s"
    assert page.messages == ("A part of this page does not answer and is not read.",)
    assert named(page) == [BEFORE, AFTER]
    assert "Clicked outside" in outside.body and outside.stable and then < 1.0, (
        f"the action waited {then:.2f} s for a frame that was given up on"
    )


async def test_a_frame_that_answered_and_then_answers_no_more_is_given_up_on_the_same_way(web: Web):
    """The page is another screen then: what the frame showed is gone from it, and it says why. An action
    that was chosen on the screen before is refused, as on any screen that changed by itself."""
    from cuga.backend.computer_use import StaleObservation

    app = web.app()
    browser, environment = in_its_own_process(
        app, "/frames?what=busy&after=700", settle_timeout=8.0, hung=1.0
    )
    try:
        page = await environment.open()
        await asyncio.sleep(1.0)  # and now its script has gone, not to come back
        with pytest.raises(StaleObservation):
            await do(environment, page, click(page, "button", "Outside the frame"))
        began = time.monotonic()
        without = await environment.wait(timeout=6.0)
        took = time.monotonic() - began
        began = time.monotonic()
        outside = await do(environment, without, click(without, "button", "Outside the frame"))
        then = time.monotonic() - began
    finally:
        await environment.close()
        await browser.aclose()

    assert page.stable and "Busy." in page.body and page.messages == ()
    assert without.stable and took < 3.0, f"given up on at the end of the time: {took:.2f} s"
    assert "Busy." not in without.body and without.messages == (
        "A part of this page does not answer and is not read.",
    )
    assert "Clicked outside" in outside.body and outside.stable and then < 1.0
