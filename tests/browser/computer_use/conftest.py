"""Shared set-up for the tests that need a real browser.

One Chromium serves all the tests of a module. Every test gets web order desks
of its own, each on its own local port, and environments over them.

On a machine with no Chromium that Playwright can start, these tests are
skipped and say why. CI sets ``CUGA_REQUIRE_BROWSER`` so that a missing browser
fails there instead.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import pytest
import pytest_asyncio

from cuga.backend.computer_use import Observation
from cuga.backend.computer_use.testing.web_desk import WebOrderDesk
from cuga.backend.computer_use.web import Chromium, SignIn, WebEnvironment

CREDENTIALS = {
    "user": "clerk",
    "password": "open-sesame",  # pragma: allowlist secret
    "note": "a-reason-nobody-may-log",
}
SIGN_IN = SignIn(sign_out="Sign off")


def _other_installed_browsers() -> List[str]:
    """Headless Chromium builds that another version of Playwright left on this machine, newest first."""
    named = os.environ.get("CUGA_TEST_CHROMIUM")
    if named:
        return [named]
    homes = [
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        "~/Library/Caches/ms-playwright",
        "~/.cache/ms-playwright",
    ]
    found: List[Path] = []
    for home in homes:
        if not home:
            continue
        for build in Path(home).expanduser().glob("chromium_headless_shell-*"):
            found.extend(p for p in build.rglob("*") if p.name in ("chrome-headless-shell", "headless_shell"))
    return [str(p) for p in sorted(found, key=lambda p: p.parts[-3], reverse=True) if os.access(p, os.X_OK)]


async def _start(executable: Optional[str]) -> Chromium:
    chromium = Chromium(executable_path=executable)
    try:
        await (await chromium.new_context()).close()
    except BaseException:
        await chromium.aclose()
        raise
    return chromium


# The browser the module's fixture could start: a test that needs a browser of its own starts the same one.
_STARTED: List[Optional[str]] = []


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def browser() -> AsyncIterator[Chromium]:
    chromium, problem = None, ""
    for executable in (None, *_other_installed_browsers()):
        try:
            chromium = await _start(executable)
            _STARTED[:] = [executable]
            break
        except Exception as exc:  # noqa: BLE001 - the next candidate is tried, and the last reason is reported
            problem = str(exc).splitlines()[0]
    if chromium is None:
        reason = f"no Chromium that Playwright can start ({problem}). Run: uv run playwright install chromium"
        if os.environ.get("CUGA_REQUIRE_BROWSER"):
            pytest.fail(reason)
        pytest.skip(reason)
    yield chromium
    await chromium.aclose()


@pytest_asyncio.fixture(loop_scope="module")
async def own_browser(browser: Chromium) -> AsyncIterator[Chromium]:
    """A browser for one test alone, started as the module's was. The test may end it."""
    chromium = await _start(_STARTED[0] if _STARTED else None)
    yield chromium
    await chromium.aclose()


class Web:
    """Makes web order desks and environments over them, and closes what it made."""

    def __init__(self, browser: Chromium) -> None:
        self.browser = browser
        self.apps: List[WebOrderDesk] = []
        self.environments: List[WebEnvironment] = []

    def app(self, **options: Any) -> WebOrderDesk:
        made = WebOrderDesk(**options)
        made.start()
        self.apps.append(made)
        return made

    def environment(
        self, app: Optional[WebOrderDesk] = None, *, path: str = "/", **options: Any
    ) -> WebEnvironment:
        app = app if app is not None else (self.apps[-1] if self.apps else self.app())
        settings: Dict[str, Any] = {"credentials": CREDENTIALS.__getitem__, "sign_in": SIGN_IN, **options}
        made = WebEnvironment(self.browser, app.address + path, **settings)
        self.environments.append(made)
        return made

    def factory(self, app: Optional[WebOrderDesk] = None, **options: Any) -> Callable[[], WebEnvironment]:
        """What the runtime is given: makes an environment whenever a session is needed."""
        return lambda: self.environment(app, **options)

    async def close(self) -> None:
        for environment in self.environments:
            await environment.close()
        for app in self.apps:
            app.stop()


@pytest_asyncio.fixture(loop_scope="module")
async def web(browser: Chromium) -> AsyncIterator[Web]:
    made = Web(browser)
    yield made
    await made.close()


def element(observation: Observation, role: str, name: str) -> str:
    """The id of the one element with this role and name on the page as it was read."""
    found = [e.id for e in observation.elements if e.role == role and e.name == name]
    assert len(found) == 1, (
        f"{role} {name!r} is on the page {len(found)} times: {[e.name for e in observation.elements]}"
    )
    return found[0]
