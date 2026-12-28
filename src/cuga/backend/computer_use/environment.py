"""The contract every environment implements.

An environment owns one session with one application. It offers five things:
its actions, the current state with a version, a signal that the state has
stopped changing, enough structure in the state for known states to be
recognised, and open and close.

The runtime relies on three promises:

- ``act`` and ``wait`` always return within a bounded time. When the
  application has not settled by then, the observation says ``stable=False``.
- An action that names a version other than the current one is refused, and a
  refused action has sent nothing to the application.
- A failure that is not a ``Refused`` leaves it unknown whether the action
  reached the application.

An application may end its session by itself, as a program on a terminal does
when it is left. That is no failure. The ``act`` or ``wait`` during which it
ended returns the last screen with ``ended`` set: settled, and with nothing on
it to type into. The session is closed from then on, and every call after it
raises ``SessionEnded``. An application that ended while nobody was calling is
found so by the next call, and its last screen is not shown.
"""

from __future__ import annotations

from typing import Iterable, Protocol, Sequence, runtime_checkable
from urllib.parse import quote, quote_plus

from .model import Action, ActionSpec, Observation


HIDDEN = "(hidden)"


def hide(text: str, secrets: Iterable[str]) -> str:
    """``text`` with every stored secret that an environment typed taken out of it.

    An application shows what was typed into it, on the same screen and often on the next one. A
    value that was typed by its name must not come back to whoever reads the screen. A form that is
    sent by GET puts it into the next address, encoded for an address, so that form is taken out too.
    A value of fewer than four characters is left as it is: taking it out would take out half the screen.
    """
    forms = {
        form
        for secret in secrets
        if len(secret) >= 4
        for form in (secret, quote_plus(secret), quote(secret, safe=""), quote(secret))
    }
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, HIDDEN)
    return text


class EnvironmentFailure(Exception):
    """Base class of every failure an environment reports."""


class SignOnRefused(EnvironmentFailure):
    """The application did not accept the stored sign-on. A stored sign-on that is wrong stays wrong, and
    every try counts against the account: the next try is not made for a long while."""


class Refused(EnvironmentFailure):
    """The action was not sent. Nothing changed in the application because of it."""


class StaleObservation(Refused):
    """The action was decided on a version that is no longer the current one."""

    def __init__(self, expected: int, current: int) -> None:
        super().__init__(f"the action names version {expected}, the application is at version {current}")
        self.expected = expected
        self.current = current


class InvalidAction(Refused):
    """The action does not exist, an argument is wrong, or its target is not on the screen."""


class SessionClosed(Refused):
    """There is no open session to send the action to."""


class SessionEnded(SessionClosed):
    """There is no open session because the application ended it by itself. Nothing was lost: whoever
    sent the last action may have asked for just that."""


@runtime_checkable
class Environment(Protocol):
    """One session with one application. One call at a time: the runtime never overlaps calls on a session."""

    kind: str

    def actions(self) -> Sequence[ActionSpec]:
        """The kinds of action this environment offers."""

    async def open(self) -> Observation:
        """Start the session, sign in if needed, reach the start state and return it."""

    async def observe(self) -> Observation:
        """The current state. Changes nothing."""

    async def act(self, action: Action, *, expected_version: int) -> Observation:
        """Take one action, wait until the application settles or the limit is reached, return the new state.

        Raises ``Refused`` (and sends nothing) when ``expected_version`` is not
        the current version, when the action is invalid, or when the session is
        closed. When the application ended the session after the action, the
        state says so (``ended``) and is the last one.
        """

    async def wait(self, *, timeout: float) -> Observation:
        """Wait up to ``timeout`` seconds for the application to settle and return the current state: the
        last one, with ``ended`` set, when the application ended the session meanwhile."""

    async def close(self) -> None:
        """Run the deterministic clean-up, sign out and end the session. Safe to call twice."""
