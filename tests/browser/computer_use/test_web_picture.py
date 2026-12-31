"""A picture of a page for a model that reads pictures, in a real browser.

The web environment gives an image of what the browser shows, the screen it is an image of, and the
place of every element in it, and it says which element is at a point. These tests hold it to what
the design asks: a point is the element that a click there would reach and never one that only lies
under it; taking a picture changes nothing on the page; and an image never shows more than the
reading says.

The application is the web order desk, with its pages of frames, of questions and of files.
"""

from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import pytest

from cuga.backend.computer_use import Action, Profile, Secret
from cuga.backend.computer_use.masks import HIDES_TEXT, with_masks
from cuga.backend.computer_use.picture import PAINT, Pictured, size_of

from .conftest import Web, element
from .test_web_files import files, folders  # noqa: F401 - folders is a fixture
from .test_web_frames import frames
from .test_web_questions import asked

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


def typing(observation, name, text) -> Action:
    return Action("type", {"element": element(observation, "field", name), "text": text})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


def pixel(image: bytes, x: float, y: float) -> Any:
    from PIL import Image

    with Image.open(io.BytesIO(image)) as opened:
        return opened.convert("RGB").getpixel((int(x), int(y)))


def place(taken, role, name):
    return taken.places[element(taken.observation, role, name)]


# ── The image, the screen and the places ─────────────────────────────────────


async def test_a_picture_is_the_page_as_it_is_now_with_the_place_of_every_element(web: Web):
    environment = web.environment()
    menu = await environment.open()

    taken = await environment.picture()

    assert isinstance(environment, Pictured)
    assert taken.observation == menu, "the screen of the picture is the screen that a reading gives"
    assert size_of(taken.image) == (taken.width, taken.height) == (1280, 720), "one pixel for one of the page"
    assert taken.withheld == "" and taken.keys == {}
    assert set(taken.places) == {one.id for one in menu.elements}, "every element that the window shows"
    for one in menu.elements:
        assert await environment.at(*taken.places[one.id].middle) == one.id, (one.role, one.name)
    link = place(taken, "link", "Find an order")
    assert 8 <= link.x < 60 and link.width > 60 and 14 <= link.height <= 24, "where the browser drew it"
    assert pixel(taken.image, 640, 600) == (255, 255, 255), "and the image is what the browser shows"


async def test_taking_a_picture_changes_nothing_on_the_page(web: Web):
    """The page counts every change that it notices itself. A page whose script answers a change would
    otherwise be another page after its picture than before."""
    environment = web.environment()
    await environment.open()
    page = environment._page  # noqa: SLF001 - what the page itself noticed
    await page.evaluate(
        "() => { window.noticed = 0; new MutationObserver((all) => { window.noticed += all.length; })"
        ".observe(document, {subtree: true, childList: true, attributes: true, characterData: true}); }"
    )
    changed = await page.evaluate("() => window.__cu.changed")
    before = await environment.observe()

    for _ in range(3):
        taken = await environment.picture()

    assert await page.evaluate("() => window.noticed") == 0
    assert await page.evaluate("() => window.__cu.changed") == changed, (
        "the wait for the page did not start again"
    )
    assert taken.observation.version == before.version and environment.sent == []


async def test_a_point_is_the_innermost_element_that_a_click_there_would_reach(web: Web):
    app = web.app()
    environment = web.environment(app, path="/classic", sign_in=None)
    page = await environment.open()
    taken = await environment.picture()

    first = element(page, "field", "First Name")
    box = taken.places[first]

    assert await environment.at(*box.middle) == first
    assert await environment.at(box.x - 40, box.y + box.height / 2) in (None, first), (
        "its words name it, or nothing"
    )
    assert await environment.at(3, 3) is None, "the edge of the page is no element"
    assert await environment.at(5000, 5000) is None, "and neither is a point outside the window"
    choice = element(page, "choice", "Account type")
    assert await environment.at(*taken.places[choice].middle) == choice


async def test_the_words_of_a_label_stand_for_the_field_that_the_label_names(web: Web):
    environment = web.environment(web.app(), path="/long?lines=3", sign_in=None)
    page = await environment.open()
    taken = await environment.picture()
    remark = element(page, "field", "Remark")
    box = taken.places[remark]

    assert await environment.at(box.x - 20, box.y + box.height - 4) == remark, 'the word "Remark" before it'


async def test_what_lies_under_something_else_is_not_what_is_at_the_point(web: Web):
    """A layer over the page takes every click. The button under it has a place in the picture, and a
    click at that place would not reach it: so no element is there."""
    app = web.app()
    environment = web.environment(app, path="/covered", sign_in=None)
    page = await environment.open()

    taken = await environment.picture()

    save = place(taken, "button", "Save")
    assert await environment.at(*save.middle) is None
    assert app.saved == 0 and environment.sent == []
    assert [one.name for one in page.elements] == ["Save"]


async def test_an_element_that_the_window_does_not_show_has_no_place(web: Web):
    environment = web.environment(web.app(), path="/long?lines=200", sign_in=None)
    page = await environment.open()
    remark = element(page, "field", "Remark")
    assert remark in (await environment.picture()).places, "at the top of the page, which the window shows"

    turned = await do(environment, page, Action("press", {"key": "end"}))
    taken = await environment.picture()

    assert taken.observation.version == turned.version
    assert element(turned, "field", "Remark") == remark and remark not in taken.places, (
        "the page was turned to its end: the field is still an element of it, and the window shows it no more"
    )
    assert await environment.at(100, 130) is None, "where it stood there are lines of text now"


async def test_a_page_of_very_many_elements_says_where_they_are_all_at_once(web: Web):
    """Five hundred links. Asked one by one, their places took a second. The page's own document is asked
    once, and only the links that the window shows have a place."""
    from playwright.async_api import ElementHandle

    environment = web.environment(web.app(), path="/many?what=links&count=500", sign_in=None)
    page = await environment.open()
    asked, box_of = [], ElementHandle.bounding_box

    async def counted(node):
        asked.append(node)
        return await box_of(node)

    ElementHandle.bounding_box = counted
    try:
        taken = await environment.picture()
    finally:
        ElementHandle.bounding_box = box_of

    assert len(page.elements) == 501 and asked == [], "no element was asked for its place by itself"
    assert 20 < len(taken.places) < 60, "the links that the window shows, and no others"
    for one in list(taken.places)[::7]:
        assert await environment.at(*taken.places[one].middle) == one
    assert taken.observation.elements[-1].id not in taken.places, "the link at the foot is far below"


async def test_a_page_that_is_shown_in_pictures_is_turned_by_what_a_picture_shows(web: Web):
    """A screen of text holds as much of a page as five windows show, and a key shows the next such part.
    A picture shows one window. Turned by parts, the page would never show in a picture what stands
    between the top of one part and the top of the next."""

    async def where(environment) -> int:
        return await environment._page.evaluate("() => Math.round(scrollY)")  # noqa: SLF001

    app = web.app()
    in_words = web.environment(app, path="/many?what=links&count=500", sign_in=None)
    shown = await in_words.open()
    await do(in_words, shown, Action("press", {"key": "page_down"}))
    by_parts = await where(in_words)

    in_pictures = web.environment(app, path="/many?what=links&count=500", sign_in=None)
    await in_pictures.open()
    stood = [0]
    for key in ("page_down", "page_down", "page_up", "end"):
        taken = await in_pictures.picture()
        await do(in_pictures, taken.observation, Action("press", {"key": key}))
        stood.append(await where(in_pictures))

    window = taken.height
    assert by_parts > 3 * window, "by parts: several windows at one key"
    assert stood[1] == stood[2] - stood[1] == stood[2] - stood[3], "by pictures: the same way each time"
    assert 0.5 * window < stood[1] < window, (
        "less than a window, so that nothing between two pictures is missed"
    )
    assert stood[4] > 10 * window, "and end is the end of the page"


async def test_an_element_in_a_frame_has_its_place_in_the_picture_of_the_page(web: Web):
    _, environment = frames(web)
    page = await environment.open()

    taken = await environment.picture()

    assert set(taken.places) == {one.id for one in page.elements}
    for role, name in (("field", "Customer"), ("choice", "Size"), ("button", "Send")):
        inside = element(page, role, name)
        assert await environment.at(*taken.places[inside].middle) == inside, name
    outside = element(page, "button", "Outside the frame")
    assert await environment.at(*taken.places[outside].middle) == outside
    assert (
        taken.places[element(page, "field", "Customer")].y
        > taken.places[element(page, "link", "Start again")].y
    )


async def test_a_picture_is_taken_of_a_page_whose_frames_have_all_answered(web: Web):
    """A picture is the page read anew, and all the frames of a page share one short wait. A frame that
    took longer was left out of that reading: the picture was of a page without its form, and a model
    that reads pictures found nothing there to act on. On a machine that is busy for a moment that
    happened to any picture of a page with frames. The reading that an action is held against waits
    for such a frame, and a picture is read the same way."""
    from playwright.async_api import Frame

    from cuga.backend.computer_use import web as driver

    _, environment = frames(web)
    page = await environment.open()
    evaluate, slow = Frame.evaluate, []

    async def late_once(frame, expression, arg=None):
        if expression is driver._READ and frame.url.endswith("/frames/form") and not slow:  # noqa: SLF001
            slow.append(arg["reading"])
            await asyncio.sleep(0.35)
        return await evaluate(frame, expression, arg)

    Frame.evaluate = late_once
    try:
        taken = await environment.picture()
    finally:
        Frame.evaluate = evaluate

    assert slow, "the frame was read, and took its time"
    assert taken.observation == page, "the screen of the picture holds what the frame holds"
    assert taken.withheld == "" and set(taken.places) == {one.id for one in page.elements}


# ── An image never shows more than the reading says ──────────────────────────


async def test_a_frame_of_another_site_is_painted_over_and_holds_no_element(web: Web):
    """The reading does not hold it: what another site says would reach the model as if this site said it.
    A picture of the page would show it all the same."""
    from playwright.async_api import Frame

    app, environment = frames(web, "other")
    page = await environment.open()

    taken = await environment.picture()

    assert "is not read" in page.messages[0]
    frame = await (await environment._page.frames[1].frame_element()).bounding_box()  # noqa: SLF001
    inside = (frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] / 2)
    assert pixel(taken.image, *inside) == PAINT
    assert pixel(taken.image, frame["x"] + 4, frame["y"] + 4) == PAINT
    asked, evaluate = [], Frame.evaluate_handle

    async def counted(frame, expression, arg=None):
        asked.append(frame.url)
        return await evaluate(frame, expression, arg)

    Frame.evaluate_handle = counted
    try:
        assert await environment.at(*inside) is None
    finally:
        Frame.evaluate_handle = evaluate
    assert asked and not any(address.startswith(app.other_site) for address in asked), (
        "and nothing is asked of the frame of the other site"
    )
    below = place(taken, "button", "Outside the frame")
    assert pixel(taken.image, below.x + below.width + 30, below.y + 5) != PAINT, "the page around it is shown"

    allowed = web.environment(app, path="/frames?what=other", sign_in=None, allowed=[app.other_site])
    await allowed.open()
    read = await allowed.picture()
    assert pixel(read.image, *inside) != PAINT, "a frame of a site that the session may use is shown"


# Puts a frame over the corner of the page, as a notice of another site stands over one, and comes back
# when the browser has drawn it. Nothing of the page moves for it.
_A_FRAME_OVER_THE_PAGE = """(address) => new Promise((drawn) => {
  const frame = document.createElement('iframe');
  frame.id = 'late';
  frame.src = address;
  frame.style.cssText = 'position: fixed; right: 0; bottom: 0; width: 320px; height: 200px; background: #fff';
  frame.addEventListener('load', () => requestAnimationFrame(() => requestAnimationFrame(drawn)));
  document.body.append(frame);
})"""


async def test_a_frame_that_comes_while_the_picture_is_taken_is_painted_over_too(web: Web):
    """The frames to paint over were listed before the browser drew the image, and the image was held only
    against the places of the elements. A frame of another site that came in between, over a page that
    did not move for it, was in the image as the browser drew it."""
    app, environment = frames(web)
    await environment.open()
    page, came = environment._page, []  # noqa: SLF001 - the page that the picture is taken of
    draw = page.screenshot

    async def drawn_a_moment_late(*, type, scale, timeout):  # noqa: A002 - the names that the driver gives
        if not came:
            came.append(await page.evaluate(_A_FRAME_OVER_THE_PAGE, app.other_site + "/frames/form"))
        return await draw(type=type, scale=scale, timeout=timeout)

    page.screenshot = drawn_a_moment_late
    try:
        taken = await environment.picture()
    finally:
        page.screenshot = draw

    late = await (await page.query_selector("#late")).bounding_box()
    assert came and taken.image is not None
    assert pixel(taken.image, late["x"] + late["width"] / 2, late["y"] + late["height"] / 2) == PAINT
    assert pixel(taken.image, late["x"] + 6, late["y"] + 6) == PAINT
    assert "is not read" in " ".join(taken.observation.messages), "and the screen of the image says so"


# Sends the frame that holds a note to another address, and comes back when the browser has drawn it.
_THE_NOTE_GOES = """(address) => new Promise((drawn) => {
  const frame = document.querySelectorAll('iframe')[1];
  frame.addEventListener('load', () => requestAnimationFrame(() => requestAnimationFrame(drawn)));
  frame.src = address;
})"""


async def test_a_frame_that_was_read_and_shows_another_site_when_the_picture_is_taken_is_painted_over(
    web: Web,
):
    """The reading holds the note that the frame showed. The frame goes to another site after the reading
    and before the browser draws the image: no reading holds what it shows then, and it was in the image."""
    app, environment = frames(web, "written")
    await environment.open()
    page, went = environment._page, []  # noqa: SLF001 - the page that the picture is taken of
    draw = page.screenshot

    async def drawn_a_moment_late(*, type, scale, timeout):  # noqa: A002 - the names that the driver gives
        if not went:
            went.append(await page.evaluate(_THE_NOTE_GOES, app.other_site + "/frames/form"))
        return await draw(type=type, scale=scale, timeout=timeout)

    page.screenshot = drawn_a_moment_late
    try:
        taken = await environment.picture()
    finally:
        page.screenshot = draw

    frame = await (await page.query_selector_all("iframe"))[1].bounding_box()
    assert went and taken.image is not None
    assert pixel(taken.image, frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] / 2) == PAINT
    assert "Note 5." not in taken.observation.body, (
        "the screen of the image is a reading of the page as it is"
    )
    assert "is not read" in " ".join(taken.observation.messages)


async def test_no_image_is_given_while_the_page_may_show_a_stored_secret(web: Web):
    environment = web.environment()
    menu = await environment.open()
    found = await do(environment, menu, click(menu, "link", "Find an order"))
    typed = await do(
        environment,
        found,
        Action("type", {"element": element(found, "field", "Order number"), "text": Secret("note")}),
    )

    held_back = await environment.picture()

    assert held_back.image is None and held_back.withheld == "the page may show a stored secret"
    assert held_back.observation.version == typed.version and held_back.places == {}
    assert "a-reason-nobody-may-log" not in str(held_back.observation)

    cleared = await do(
        environment, held_back.observation, typing(held_back.observation, "Order number", "1183")
    )
    shown = await environment.picture()
    assert shown.image is not None and shown.observation.version == cleared.version


async def test_no_image_is_given_of_a_page_outside_the_sites_of_the_session(web: Web):
    from urllib.parse import quote

    app = web.app()
    app.help_address = app.address + "/away?to=" + quote(app.other_site + "/frames/form", safe="")
    environment = web.environment(app)
    menu = await environment.open()
    away = await do(environment, menu, click(menu, "link", "Help"))

    taken = await environment.picture()

    assert away.title == "Not allowed"
    assert taken.image is None and taken.withheld == "this page is outside the sites this session may use"
    assert taken.observation.elements == () and await environment.at(100, 100) is None


async def test_a_question_of_the_page_has_no_image_and_its_answers_are_what_two_keys_stand_for(web: Web):
    _, environment, _, question = await asked(web)

    taken = await environment.picture()

    assert taken.observation == question and taken.image is None
    assert taken.withheld == "a box of the browser stands open, which is no part of the page"
    assert taken.keys == {
        "enter": element(question, "answer", "OK"),
        "escape": element(question, "answer", "Cancel"),
    }
    assert taken.cursor is None
    began = time.monotonic()
    assert await environment.at(100, 100) is None
    assert time.monotonic() - began < 1, (
        "the page is not asked while the box stands open: it would not answer"
    )


async def test_a_question_that_asks_for_words_holds_the_cursor_in_its_field(web: Web):
    _, environment, _, question = await asked(web, "Rename")

    taken = await environment.picture()

    assert taken.cursor == element(question, "field", "Answer") and set(taken.keys) == {"enter", "escape"}


async def test_a_box_to_pick_a_file_in_has_no_image_and_what_is_typed_names_the_file(web: Web, folders):  # noqa: F811
    _, environment = files(web, folders)
    page = await environment.open()
    box = await do(environment, page, click(page, "button", "Add a picture"))

    taken = await environment.picture()

    assert taken.observation == box and taken.image is None
    assert taken.cursor == element(box, "choice", "File")
    assert taken.keys == {"escape": element(box, "answer", "Cancel")}


async def test_the_field_that_holds_the_cursor_of_the_page_is_told_with_the_picture(web: Web):
    environment = web.environment()
    menu = await environment.open()
    found = await do(environment, menu, click(menu, "link", "Find an order"))
    assert (await environment.picture()).cursor is None, "nothing holds it on a page that was just opened"

    typed = await do(environment, found, typing(found, "Order number", "11"))

    assert (await environment.picture()).cursor == element(typed, "field", "Order number")


# ── A profile's masks ────────────────────────────────────────────────────────


def with_a_profile(web: Web, masks, **options):
    profile = Profile.model_validate({"name": "desk", "kind": "web", "signatures": [], "masks": masks})
    inner = web.environment(**options)
    return with_masks(lambda: inner, profile)()


async def test_an_element_that_a_mask_hides_is_painted_over_in_the_picture_of_a_real_page(web: Web):
    environment = with_a_profile(web, [{"element": {"role": "field", "name": "Order number"}}])
    menu = await environment.open()
    found = await do(environment, menu, click(menu, "link", "Find an order"))
    typed = await do(environment, found, typing(found, "Order number", "1182"))

    taken = await environment.picture()

    hidden = place(taken, "field", "Order number")
    assert taken.observation == typed and typed.elements[0].value == "(hidden)"
    for x, y in (
        hidden.middle,
        (hidden.x + 3, hidden.y + 3),
        (hidden.x + hidden.width - 3, hidden.y + hidden.height - 3),
    ):
        assert pixel(taken.image, x, y) == PAINT
    button = place(taken, "button", "Find")
    assert pixel(taken.image, *button.middle) != PAINT, "the button beside it is shown"
    assert await environment.at(*hidden.middle) == element(typed, "field", "Order number"), (
        "and it can be typed into"
    )


async def test_where_a_mask_hides_words_of_the_page_no_image_is_given(web: Web):
    environment = with_a_profile(web, [{"text": r"Signed on as \w+"}])

    await environment.open()
    taken = await environment.picture()

    assert taken.image is None and taken.withheld == HIDES_TEXT
    assert taken.observation.messages == ("(hidden)",)
