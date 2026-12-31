"""A text-screen environment that drives an application held in memory.

A text-screen application shows one screen at a time: a title, some lines of
text, a list of options or rows, and fields with labels. The user types into
fields and presses a key. This module holds the shape of such a screen and an
environment that reads it straight from an application object, with no
terminal in between. It is the test double for the text-screen kind: fast,
deterministic, and able to fail on purpose.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Awaitable, Callable, List, Optional, Protocol, Sequence, Tuple

from ..environment import (
    EnvironmentFailure,
    InvalidAction,
    SessionClosed,
    SignOnRefused,
    StaleObservation,
    hide,
)
from ..model import (
    Action,
    ActionSpec,
    Effect,
    Element,
    Observation,
    ParamSpec,
    Secret,
    content_digest,
    make_observation,
)


@dataclass(frozen=True, slots=True)
class ScreenField:
    name: str
    value: str = ""
    editable: bool = False
    hidden: bool = False  # the value is not shown, as for a password


@dataclass(frozen=True, slots=True)
class Screen:
    """What a text-screen application shows at one moment."""

    code: str
    title: str
    fields: Tuple[ScreenField, ...] = ()
    options: Tuple[Tuple[str, str], ...] = ()
    rows: Tuple[Tuple[str, str], ...] = ()
    lines: Tuple[str, ...] = ()
    message: str = ""
    ready: bool = True


class TextApplication(Protocol):
    """What the environment needs from the application it drives."""

    def screen(self) -> Screen: ...

    def type(self, field: str, text: str) -> None:
        """Replace the content of an editable field. Raises ``KeyError`` when the screen has no such field."""

    def press(self, key: str) -> None: ...

    def tick(self) -> None:
        """Let a little time pass inside the application."""

    def sign_off(self) -> None: ...


TYPE = ActionSpec(
    name="type",
    description="Replace the content of one editable field. Nothing is sent to the application until a key is pressed.",
    params=(
        ParamSpec("element", "The id of the field."),
        ParamSpec("text", "The text to put into the field."),
    ),
    effect=Effect.READ,
    target="element",
)
PRESS = ActionSpec(
    name="press",
    description="Press one key: enter, escape, page_down or page_up.",
    params=(ParamSpec("key", "The name of the key."),),
    effect=Effect.WRITE,
)
KEYS = ("enter", "escape", "page_down", "page_up")


class InMemoryTextScreen:
    """A session with a text-screen application that lives in the same process.

    ``credentials`` gives a secret's value by its name; the environment asks for
    ``user`` and ``password`` when the application starts on a sign-on screen,
    and for any ``Secret`` an action carries.

    For tests, ``fail_before_send`` and ``fail_after_send`` raise once at that
    point of the next action, and ``drop()`` ends the session as a lost
    connection would.
    """

    kind = "text_screen"

    def __init__(
        self,
        application: TextApplication,
        *,
        credentials: Optional[Callable[[str], str]] = None,
        settle_timeout: float = 2.0,
        poll: float = 0.05,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._app = application
        self._credentials = credentials
        self._settle_timeout = settle_timeout
        self._poll = poll
        self._sleep = sleep
        self._open = False
        self.was_opened = False
        self._version = 0
        self._digest = ""
        self.fail_before_send: Optional[BaseException] = None
        self.fail_after_send: Optional[BaseException] = None
        self.sent: List[Action] = []
        self._typed_secrets: set = set()

    def actions(self) -> Sequence[ActionSpec]:
        return (TYPE, PRESS)

    async def open(self) -> Observation:
        self._open = True
        self.was_opened = True
        if self._app.screen().code == "SIGNON":
            if self._credentials is None:
                raise EnvironmentFailure("the application asks for a sign-on and no credentials were given")
            self._app.type("User", self._credentials("user"))
            password = self._credentials("password")
            self._typed_secrets.add(password)  # no screen shows it from here on
            self._app.type("Password", password)
            self._app.press("enter")
            await self._settle(self._settle_timeout)
            if self._app.screen().code == "SIGNON":
                self._open = False
                raise SignOnRefused("the sign-on was refused")
        return self._snapshot()

    async def observe(self) -> Observation:
        self._require_open()
        return self._snapshot()

    async def act(self, action: Action, *, expected_version: int) -> Observation:
        self._require_open()
        current = self._snapshot()
        if expected_version != current.version:
            raise StaleObservation(expected_version, current.version)
        send = self._prepare(action, current)
        if self.fail_before_send is not None:
            failure, self.fail_before_send = self.fail_before_send, None
            raise failure
        send()
        self.sent.append(action)
        if self.fail_after_send is not None:
            failure, self.fail_after_send = self.fail_after_send, None
            raise failure
        await self._settle(self._settle_timeout)
        return self._snapshot()

    async def wait(self, *, timeout: float) -> Observation:
        self._require_open()
        await self._settle(timeout)
        return self._snapshot()

    async def close(self) -> None:
        if self._open:
            self._open = False
            self._app.sign_off()

    def drop(self) -> None:
        """End the session without telling the application, as a lost connection does."""
        self._open = False

    # ── Inside ───────────────────────────────────────────────────────────────

    def _require_open(self) -> None:
        if not self._open:
            raise SessionClosed("the session is not open")

    def _prepare(self, action: Action, current: Observation) -> Callable[[], None]:
        """Check the action against the screen and return what sends it. Nothing is sent here."""
        if not self._app.screen().ready:
            raise InvalidAction("the application is busy")
        if action.name == "type":
            element = current.element(str(action.args.get("element")))
            if element is None or element.role != "field":
                raise InvalidAction(f"no field {action.args.get('element')!r} on this screen")
            if not element.editable:
                raise InvalidAction(f"the field {element.name!r} cannot be changed")
            text = action.args.get("text")
            if isinstance(text, Secret):
                if self._credentials is None:
                    raise InvalidAction("the action carries a secret and no credentials were given")
                text = self._credentials(text.name)
                self._typed_secrets.add(text)
            if not isinstance(text, str):
                raise InvalidAction("text must be a string")
            return lambda: self._app.type(element.name, text)
        if action.name == "press":
            key = action.args.get("key")
            if key not in KEYS:
                raise InvalidAction(f"unknown key {key!r}")
            return lambda: self._app.press(key)
        raise InvalidAction(f"unknown action {action.name!r}")

    async def _settle(self, timeout: float) -> None:
        """Wait until the application is ready, checking every ``poll`` seconds, for at most ``timeout``."""
        for _ in range(max(1, math.ceil(timeout / self._poll))):
            if self._app.screen().ready:
                return
            await self._sleep(self._poll)
            self._app.tick()

    def _snapshot(self) -> Observation:
        screen = self._app.screen()

        def shown(text: str) -> str:
            # What this session typed by the name of a secret does not come back with the screen.
            return hide(text, self._typed_secrets)

        elements: List[Element] = []
        for key, label in screen.options:
            elements.append(Element(id="", role="option", name=key, value=shown(label)))
        for key, text in screen.rows:
            elements.append(Element(id="", role="row", name=key, value=shown(text)))
        for item in screen.fields:
            value = "" if item.hidden else shown(item.value)
            elements.append(Element(id="", role="field", name=item.name, value=value, editable=item.editable))
        numbered = [
            Element(id=f"e{i}", role=e.role, name=e.name, value=e.value, editable=e.editable)
            for i, e in enumerate(elements, start=1)
        ]
        messages = (shown(screen.message),) if screen.message else ()
        body = shown("\n".join(screen.lines))
        digest = content_digest(screen.title, screen.code, numbered, messages, body)
        if digest != self._digest:
            self._version += 1
            self._digest = digest
        return make_observation(
            version=self._version,
            stable=screen.ready,
            title=screen.title,
            address=screen.code,
            elements=numbered,
            messages=messages,
            body=body,
        )
