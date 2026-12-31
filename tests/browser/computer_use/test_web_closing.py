"""Sessions of a web application are closed at once, as when a server is told to stop.

To close a session is to sign off, and the application takes its time to answer. The sessions sign off side
by side, and one whose sign-off is cut off still lets its page go. The order desk of these tests holds a
sign-off back for as long as a test says.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, List

import pytest

from cuga.backend.computer_use import SessionKey, SessionRegistry

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]


class _HeldSignOffs:
    """Makes an order desk answer a sign-off only after a while, or when it is let. It notes when each
    sign-off arrived and when it was answered."""

    def __init__(self, app: Any, *, seconds: float = 0.0) -> None:
        self.seconds, self.let = seconds, threading.Event()
        self.arrived: List[float] = []
        self.answered: List[float] = []
        serve = app._serve  # noqa: SLF001 - the desk of the tests, made slow for one of them

        def served(handler: Any, method: str) -> Any:
            signs_off = method == "POST" and handler.path.startswith("/signoff")
            if signs_off:
                self.arrived.append(time.monotonic())
                self.let.wait(timeout=self.seconds)
                self.answered.append(time.monotonic())
            return serve(handler, method)

        app._serve = served  # noqa: SLF001


async def _until(what: Any, within: float = 10.0) -> None:
    until = time.monotonic() + within
    while not what():
        assert time.monotonic() < until, "it did not come"
        await asyncio.sleep(0.02)


async def test_the_sessions_of_an_application_sign_off_side_by_side(web):
    app = web.app()
    held = _HeldSignOffs(app, seconds=0.6)
    registry = SessionRegistry()
    for at in range(4):
        await registry.open(SessionKey("tenant", f"conversation-{at}", "order-desk"), web.factory(app))

    began = time.monotonic()
    cut_off = await asyncio.wait_for(registry.close_all(), timeout=30)
    took = time.monotonic() - began

    assert len(held.arrived) == 4, "every session signed off"
    assert max(held.arrived) < min(held.answered), (
        "a session began to sign off only when the one before it had been answered: "
        f"{[round(at - began, 2) for at in held.arrived]} against {[round(at - began, 2) for at in held.answered]}"
    )
    assert took < 4 * 0.6, f"one after another they take longer than that: {took:.2f} s"
    assert cut_off == 0
    assert all(environment._page is None for environment in web.environments)  # noqa: SLF001


async def test_a_close_that_is_cut_off_in_the_middle_of_its_sign_off_lets_its_page_go(web):
    app = web.app()
    held = _HeldSignOffs(app, seconds=20.0)
    pages_before = len(web.browser._browser.contexts)  # noqa: SLF001 - what the browser itself holds open
    environment = web.environment(app)
    await environment.open()
    assert len(web.browser._browser.contexts) == pages_before + 1  # noqa: SLF001

    closing = asyncio.ensure_future(environment.close())
    await _until(lambda: held.arrived)  # the application has the sign-off, and does not answer it
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(closing, timeout=5)
    held.let.set()

    assert environment._page is None and environment._context is None  # noqa: SLF001
    assert len(web.browser._browser.contexts) == pages_before, "its page stayed open in the browser"  # noqa: SLF001
    await environment.close()  # closed already: nothing to do, and no error
