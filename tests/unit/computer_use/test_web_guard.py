"""The guard of a web session's requests, without a browser: what it does with a request it is shown.

Playwright asks the guard about every request a session makes. Whether a request would take the page itself
to another site is told by the request; these tests hand it requests of each kind.
"""

from __future__ import annotations

from typing import Any, Optional

import pytest

from cuga.backend.computer_use.web import WebEnvironment

pytestmark = pytest.mark.unit


class _Request:
    def __init__(self, url: str, *, navigation: bool, frame: Any) -> None:
        self.url = url
        self._navigation = navigation
        self._frame = frame

    def is_navigation_request(self) -> bool:
        return self._navigation

    @property
    def frame(self) -> Any:
        if isinstance(self._frame, Exception):
            raise self._frame
        return self._frame


class _Route:
    def __init__(self, request: _Request) -> None:
        self.request = request
        self.answered: Optional[int] = None
        self.passed = False

    async def fulfill(self, *, status: int, content_type: str, body: str) -> None:
        self.answered = status

    async def continue_(self) -> None:
        self.passed = True


def a_page(parent: Any = None) -> Any:
    class Frame:
        parent_frame = parent

    return Frame()


FRAMELESS = RuntimeError("Frame for this navigation request is not available")


@pytest.mark.parametrize(
    "request_, stopped",
    [
        (_Request("https://elsewhere.example/", navigation=True, frame=a_page()), True),
        # A new page that opens makes its first request before its frame exists, and Playwright cannot name
        # the frame then. It is a navigation all the same, and it is held to the allowed sites.
        (_Request("https://elsewhere.example/", navigation=True, frame=FRAMELESS), True),
        (_Request("https://elsewhere.example/frame", navigation=True, frame=a_page(parent=a_page())), False),
        (_Request("https://elsewhere.example/picture.png", navigation=False, frame=a_page()), False),
        (_Request("https://elsewhere.example/worker", navigation=False, frame=FRAMELESS), False),
        (_Request("https://desk.example/menu", navigation=True, frame=FRAMELESS), False),
    ],
)
async def test_a_request_that_takes_a_page_to_another_site_is_stopped(request_, stopped):
    environment = WebEnvironment(None, "https://desk.example/")
    route = _Route(request_)

    await environment._guard(route)  # noqa: SLF001 - what Playwright calls

    assert (route.answered == 403, route.passed) == (stopped, not stopped)
    assert environment.refused_addresses == ([request_.url] if stopped else [])
