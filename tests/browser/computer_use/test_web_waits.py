"""Nothing that is asked of a page is waited for without a limit.

A document whose script never comes back answers nothing, and neither does one that is on its way to
another. An action that waited for such a document never came back, and held its session for good. Here
the browser's driver is made to leave one question unanswered, and every action comes back in the time of
an action: refused, where nothing was sent yet, and failed, where something was. The pages are the test
desk's, on a local port: nothing here needs a model or CUGA's server.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest
from playwright.async_api import ElementHandle, Frame, Page

from cuga.backend.computer_use import Action, EnvironmentFailure, InvalidAction, Refused
from cuga.backend.computer_use import web as driver

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

LIMIT = 0.4  # the time of an action in these tests, in seconds


@contextlib.contextmanager
def unanswered(asked_through, holds: str):
    """While this lasts, a script that holds these words is not answered when it is asked through
    ``asked_through``. The questions that were left open end with the test."""
    evaluate, over, left = asked_through.evaluate, asyncio.Event(), []

    async def silent(self, expression, arg=None):
        if holds in expression:
            left.append(expression)
            await over.wait()
            return None
        return await evaluate(self, expression, arg)

    asked_through.evaluate = silent
    try:
        yield left
    finally:
        asked_through.evaluate = evaluate
        over.set()


async def timed(doing):
    began = time.monotonic()
    try:
        return await doing, time.monotonic() - began
    except Exception as exc:  # noqa: BLE001 - what the action raised is what the test is about
        return exc, time.monotonic() - began


async def test_a_click_is_refused_when_the_page_does_not_say_what_the_element_heads(web: Web):
    app = web.app()
    environment = web.environment(app, path="/frames", sign_in=None, action_timeout=LIMIT)
    page = await environment.open()

    with unanswered(ElementHandle, driver._UNDER_A_HEADING) as left:  # noqa: SLF001
        action = Action("click", {"element": element(page, "button", "Outside the frame")})
        raised, took = await timed(environment.act(action, expected_version=page.version))

    assert isinstance(raised, InvalidAction) and "nothing was sent" in str(raised), raised
    assert len(left) == 1 and took < LIMIT + 1.0, f"the action waited {took:.2f} s"
    assert environment.sent == [] and "Clicked outside" not in (await environment.observe()).body


async def test_a_choice_is_refused_when_the_page_does_not_say_what_can_be_chosen(web: Web):
    app = web.app()
    environment = web.environment(app, path="/frames", sign_in=None, action_timeout=LIMIT)
    page = await environment.open()

    with unanswered(ElementHandle, "node.options") as left:
        action = Action("choose", {"element": element(page, "choice", "Size"), "option": "large"})
        raised, took = await timed(environment.act(action, expected_version=page.version))

    assert isinstance(raised, InvalidAction) and "nothing was sent" in str(raised), raised
    assert len(left) == 1 and took < LIMIT + 1.0, f"the action waited {took:.2f} s"
    assert environment.sent == []


async def test_a_choice_is_refused_when_the_page_does_not_say_whether_it_takes_a_file(web: Web):
    app = web.app()
    environment = web.environment(app, path="/frames", sign_in=None, action_timeout=LIMIT)
    page = await environment.open()

    with unanswered(ElementHandle, "node.type === 'file'") as left:
        action = Action("choose", {"element": element(page, "choice", "Size"), "option": "large"})
        raised, took = await timed(environment.act(action, expected_version=page.version))

    assert isinstance(raised, InvalidAction) and "nothing was sent" in str(raised), raised
    assert len(left) == 1 and took < LIMIT + 1.0, f"the action waited {took:.2f} s"


async def test_a_click_on_a_heading_fails_when_the_page_does_not_say_whether_its_menu_shows(web: Web):
    """The pointer is on the heading by then: whether that did anything is not known."""
    app = web.app()
    environment = web.environment(app, path="/hover", sign_in=None, action_timeout=LIMIT)
    page = await environment.open()

    with unanswered(ElementHandle, driver._ONE_IS_SEEN) as left:  # noqa: SLF001
        action = Action("click", {"element": element(page, "link", "Orders")})
        raised, took = await timed(environment.act(action, expected_version=page.version))

    assert isinstance(raised, EnvironmentFailure), raised
    assert not isinstance(raised, Refused), "a refusal would say that nothing was sent"
    assert len(left) == 1 and took < 2 * LIMIT + 1.0, f"the action waited {took:.2f} s"
    assert not any("at=orders" in path for _, path in app.requests), "the heading was clicked"


async def test_going_back_fails_when_the_page_does_not_take_it(web: Web):
    app = web.app()
    environment = web.environment(app, path="/frames", sign_in=None, action_timeout=LIMIT)
    page = await environment.open()

    with unanswered(Page, "history.back") as left:
        raised, took = await timed(environment.act(Action("back", {}), expected_version=page.version))

    assert isinstance(raised, EnvironmentFailure), raised
    assert not isinstance(raised, Refused), "a refusal would say that nothing was sent"
    assert len(left) == 1 and took < LIMIT + 1.0, f"the action waited {took:.2f} s"


async def test_the_end_key_comes_back_when_a_document_does_not_answer_it(web: Web):
    """The documents are taken to their end all at once, and one that does not answer is not waited for
    longer than an action is. The reading after tells what the page shows then."""
    app = web.app()
    environment = web.environment(app, path="/frames", sign_in=None, action_timeout=LIMIT)
    page = await environment.open()

    with unanswered(Frame, driver._TURN) as left:  # noqa: SLF001
        after, took = await timed(
            environment.act(Action("press", {"key": "end"}), expected_version=page.version)
        )

    assert not isinstance(after, Exception), after
    assert len(left) == 2, "the page's own document and the one in its frame"
    assert after.version == page.version and took < LIMIT + 1.5, f"the action waited {took:.2f} s"
