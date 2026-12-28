"""What a session's calls to the browser cost in walks of the call stack.

The browser library takes the call stack at every call it gets: to say in an error which of its calls
failed, and to tell a recording where the call was made. The walk it would take asks every frame for its
file, and for a frame of no file Python looks through every module that is loaded: six thousandths of a
second a frame in a server that has loaded CUGA, at every call, with nothing else running meanwhile. A
server that is started as a module has two such frames under everything it does.
"""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable, Dict

import pytest

from cuga.backend.computer_use import Action

from .conftest import element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

# Code that was written while the program ran: its frame belongs to no file.
OF_NO_FILE = "async def through(what):\n    return await what()\n"


async def through_a_frame_of_no_file(what: Callable[[], Awaitable[Any]]) -> Any:
    made: dict = {}
    exec(compile(OF_NO_FILE, "<written while the program ran>", "exec"), made)  # noqa: S102 - the test's own text
    return await made["through"](what)


@pytest.fixture
def counted(monkeypatch) -> Dict[str, int]:
    """How often the call stack was walked the dear way, and how often a frame was asked for its module."""
    seen = {"walks": 0, "frames asked": 0}
    walk, ask = inspect.stack, inspect.getmodule

    def walked(*arguments: Any, **named: Any) -> Any:
        seen["walks"] += 1
        return walk(*arguments, **named)

    def asked(*arguments: Any, **named: Any) -> Any:
        seen["frames asked"] += 1
        return ask(*arguments, **named)

    monkeypatch.setattr(inspect, "stack", walked)
    monkeypatch.setattr(inspect, "getmodule", asked)
    return seen


async def test_a_session_asks_the_browser_and_no_frame_is_asked_for_its_module(web, counted):
    environment = web.environment()

    async def a_session() -> Any:
        seen = await environment.open()
        find = Action("click", {"element": element(seen, "link", "Find an order")})
        seen = await environment.act(find, expected_version=seen.version)
        return await environment.observe()

    last = await through_a_frame_of_no_file(a_session)

    assert last.title and last.stable, "the session went its way"
    assert counted == {"walks": 0, "frames asked": 0}


async def test_an_error_of_the_browser_still_names_the_call_that_failed_and_where_it_was_made(browser):
    # The names come from the frames of the walk: the last of the library's own before the caller's.
    from playwright.async_api import Error

    context = await browser.new_context()
    try:
        page = await context.new_page()
        with pytest.raises(Error) as wrong:
            await page.evaluate("() => { throw new Error('as the page said') }")
        with pytest.raises(Error) as refused:
            await through_a_frame_of_no_file(lambda: page.goto("http://127.0.0.1:1/"))
    finally:
        await context.close()

    assert str(refused.value).startswith("Page.goto: "), str(refused.value)
    assert str(wrong.value).startswith("Page.evaluate: ") and "as the page said" in str(wrong.value)
