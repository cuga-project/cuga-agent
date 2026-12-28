"""A person watches the page that the agent works on: pictures of it as it changes.

Watching sends nothing to the application. No picture is given while the page may show a stored
secret, and an environment whose profile has masks gives none at all. The application is the web
order desk on a local port. Nothing here needs a model or CUGA's server.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import AsyncIterator, List

import pytest

from cuga.backend.computer_use import Action, Secret, hosting
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.profile import Mask
from cuga.backend.computer_use.testing import web_desk_profile as web_data

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

JPEG = b"\xff\xd8"


class Watcher:
    """Somebody who watches: keeps every picture that comes, until told to stop."""

    def __init__(self, pictures: AsyncIterator[bytes]) -> None:
        self.got: List[bytes] = []
        self.task = asyncio.ensure_future(self._watch(pictures))

    async def _watch(self, pictures: AsyncIterator[bytes]) -> None:
        async for picture in pictures:
            self.got.append(picture)

    async def until(self, count: int, within: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + within
        while len(self.got) < count:
            assert asyncio.get_running_loop().time() < deadline, f"{len(self.got)} picture(s), {count} wanted"
            await asyncio.sleep(0.02)

    async def quiet(self, for_seconds: float = 0.5, within: float = 10.0) -> int:
        """Wait until no picture has come for a while, and say how many there are. A browser on a busy
        machine sends the picture of a page a good while after the page was drawn."""
        deadline = asyncio.get_running_loop().time() + within
        count, since = len(self.got), asyncio.get_running_loop().time()
        while asyncio.get_running_loop().time() - since < for_seconds:
            assert asyncio.get_running_loop().time() < deadline, "the pictures never stopped coming"
            await asyncio.sleep(0.02)
            if len(self.got) != count:
                count, since = len(self.got), asyncio.get_running_loop().time()
        return count

    async def stop(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


def typing(observation, name, text) -> Action:
    return Action("type", {"element": element(observation, "field", name), "text": text})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


async def test_a_person_who_watches_gets_the_page_at_once_and_again_when_it_changes(web: Web):
    app = web.app()
    environment = web.environment(app)
    menu = await environment.open()  # it signed on: the password it typed holds no picture back
    asked = list(app.requests)
    watcher = Watcher(environment.pictures())
    try:
        await watcher.until(1)
        assert watcher.got[0].startswith(JPEG)
        await asyncio.sleep(0.3)
        assert app.requests == asked, "watching sends nothing to the application"

        await do(environment, menu, click(menu, "link", "Find an order"))

        await watcher.until(2)
        assert watcher.got[-1].startswith(JPEG) and watcher.got[-1] != watcher.got[0]
    finally:
        await watcher.stop()


async def test_two_people_watch_at_once_and_one_who_stops_leaves_the_other_watching(web: Web):
    environment = web.environment()
    menu = await environment.open()
    first, second = Watcher(environment.pictures()), Watcher(environment.pictures())
    try:
        await first.until(1)
        await second.until(1)
        await first.stop()

        await do(environment, menu, click(menu, "link", "Find an order"))

        await second.until(2)
    finally:
        await second.stop()


async def test_no_picture_is_given_while_the_page_shows_a_stored_secret(web: Web):
    """Counting the pictures is not the test. While an action is made ready, before anything is typed, the
    browser may draw the page once more and send a picture of it as it stands: the page without the
    secret. In a run of all the tests that happened every other time, and was counted as a picture of
    the secret. So every picture that comes from then on is held against the page as it was before."""
    environment = web.environment()
    menu = await environment.open()
    find = await do(environment, menu, click(menu, "link", "Find an order"))
    watcher = Watcher(environment.pictures())
    try:
        await watcher.until(1)
        held = await watcher.quiet()  # every picture of the page as it was first drawn has come
        before = watcher.got[-1]
        # A plain field shows what is typed into it, and the application says the number back.
        typed = await do(environment, find, typing(find, "Order number", Secret("note")))
        said = await do(environment, typed, click(typed, "button", "Find"))
        assert said.messages == ("No order (hidden)",)
        await asyncio.sleep(1.0)
        assert all(picture == before for picture in watcher.got[held:]), (
            "the field and the new page were drawn, and a picture of one of them was given"
        )
        given = len(watcher.got)

        await do(environment, said, click(said, "link", "Menu"))

        await watcher.until(given + 1)  # the page as it is now: the browser is asked for it
        assert watcher.got[-1] != before
    finally:
        await watcher.stop()


async def test_a_password_field_shows_dots_and_the_pictures_go_on(web: Web):
    environment = web.environment(sign_in=None)
    sign_on = await environment.open()
    watcher = Watcher(environment.pictures())
    try:
        await watcher.until(1)

        await do(environment, sign_on, typing(sign_on, "Password", Secret("password")))

        await watcher.until(2)
    finally:
        await watcher.stop()


async def test_a_minimized_window_shows_its_page_as_one_that_is_shown_and_can_be_watched(web: Web):
    """A site may turn away a browser with no window, so a browser may have one and keep it minimized."""
    environment = web.environment(minimized=True)
    menu = await environment.open()
    cdp = await environment._context.new_cdp_session(environment._page)
    window = await cdp.send("Browser.getWindowForTarget")
    await cdp.detach()

    assert window["bounds"]["windowState"] == "minimized"
    assert await environment._page.evaluate("document.visibilityState") == "visible"
    watcher = Watcher(environment.pictures())
    try:
        await watcher.until(1)
        found = await do(environment, menu, click(menu, "link", "Find an order"))
        assert found.stable and found.title == "Order desk: find an order"
        await watcher.until(2)
    finally:
        await watcher.stop()


async def test_the_pictures_end_when_the_session_ends(web: Web):
    environment = web.environment()
    await environment.open()
    watcher = Watcher(environment.pictures())
    await watcher.until(1)

    await environment.close()

    await asyncio.wait_for(watcher.task, 5.0)


async def settled(watcher: Watcher, quiet: float = 0.5) -> None:
    """Until no new picture has come for ``quiet`` seconds: the page has stopped changing."""
    count = -1
    while count != len(watcher.got):
        count = len(watcher.got)
        await asyncio.sleep(quiet)


# The pixels of the picture an img element shows, and of a picture given as bytes, the same way.
_SHOWN_AND_WANTED = """async ([wanted]) => {
  const pixels = (img) => {
    const canvas = document.createElement('canvas');
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    const drawn = canvas.getContext('2d');
    drawn.drawImage(img, 0, 0);
    const data = drawn.getImageData(0, 0, canvas.width, canvas.height).data;
    let sum = 0;
    for (let i = 0; i < data.length; i += 7) sum = (sum * 31 + data[i]) >>> 0;
    return sum;
  };
  const picture = new Image();
  picture.src = 'data:image/jpeg;base64,' + wanted;
  await picture.decode();
  return [pixels(document.getElementById('screen')), pixels(picture)];
}"""


async def test_an_img_element_shows_the_newest_picture_once_the_page_stops_changing(web: Web, browser):
    """What the chat page does: an img element whose address is the stream. A browser shows a picture of
    such a stream only once the head of the next one has come, and the pictures of a page come only when
    it changes."""
    import base64

    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse, StreamingResponse
    from starlette.routing import Route

    environment = web.environment()
    menu = await environment.open()
    drawn = Watcher(environment.pictures())  # what the browser that shows the application drew last

    async def page(request):
        return HTMLResponse('<img id="screen" src="/screen">')

    async def screen(request):
        return StreamingResponse(hosting.stream(environment.pictures()), media_type=hosting.STREAM_TYPE)

    app = Starlette(routes=[Route("/", page), Route("/screen", screen)])
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=1)
    )
    serving = asyncio.ensure_future(server.serve())
    viewer = await browser.new_context()
    try:
        while not server.started:
            await asyncio.sleep(0.02)
        shown = await viewer.new_page()
        await shown.goto(f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/")
        await drawn.until(1)

        await do(environment, menu, click(menu, "link", "Find an order"))
        await settled(drawn)

        wanted = base64.b64encode(drawn.got[-1]).decode()
        deadline = asyncio.get_running_loop().time() + 3.0
        while True:
            on_the_page, newest = await shown.evaluate(_SHOWN_AND_WANTED, [wanted])
            if on_the_page == newest or asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0.1)
        assert on_the_page == newest, "the img element shows an older picture than the newest one"
    finally:
        await viewer.close()
        await drawn.stop()
        server.should_exit = True
        await serving


def masked_profile():
    return web_data.profile().model_copy(update={"masks": (Mask(text="[0-9]{4}"),)})


async def test_an_environment_whose_profile_has_masks_gives_no_pictures(web: Web):
    plain = ComputerUse(environment=web.factory(web.app()), profile=web_data.profile(), idle_seconds=None)
    masked = ComputerUse(environment=web.factory(web.app()), profile=masked_profile(), idle_seconds=None)
    try:
        assert plain.pictures("chat") is None, "no session is open in the conversation yet"
        await plain.open("chat")
        await masked.open("chat")

        watching = plain.pictures("chat")
        assert watching is not None
        assert (await asyncio.wait_for(anext(watching), 5.0)).startswith(JPEG)
        await watching.aclose()
        assert masked.pictures("chat") is None, "a picture cannot hide what a mask hides"
    finally:
        await plain.aclose()
        await masked.aclose()


async def test_the_server_finds_the_screens_of_one_conversation_and_of_no_other(web: Web, monkeypatch):
    desk = ComputerUse(environment=web.factory(web.app()), profile=web_data.profile(), name="desk")
    private = ComputerUse(environment=web.factory(web.app()), profile=masked_profile(), name="private")
    monkeypatch.setitem(hosting._HOSTED, ("a test",), SimpleNamespace(environments=[desk, private]))
    try:
        await desk.open("mine")
        await private.open("mine")

        assert hosting.screens("mine") == ["desk"]
        assert hosting.screens("someone else's") == []
        assert hosting.pictures("someone else's", "desk") is None
        assert hosting.pictures("mine", "private") is None
        watching = hosting.pictures("mine", "desk")
        assert watching is not None
        assert (await asyncio.wait_for(anext(watching), 5.0)).startswith(JPEG)
        await watching.aclose()
    finally:
        await desk.aclose()
        await private.aclose()
