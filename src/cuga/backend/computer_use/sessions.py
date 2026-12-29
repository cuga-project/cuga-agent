"""Open sessions, kept outside any saved state.

A session is a live connection to an application: it cannot be serialized, and
it does not survive the process. The registry is the one place that holds
sessions. It also knows which keys are in use, so that one conversation takes
one action at a time, and it closes what was abandoned.

The registry can keep a spare session of an application: one that is open
before any conversation has asked for it. The conversation that needs a
session next is given it at once, and another is opened for the conversation
after that one.

It can also be told how many sessions of an application may be open at once.
A session is a browser page or a program, and each takes memory until it is
closed. Where no place is left, the session that nobody has used for the
longest time is closed for the conversation that comes. Only when every
session is in use is that conversation told that there is no place, and the
application is not reached.

When all sessions are closed at once, they are closed side by side. To close a
session is to sign off from its application, and whoever stops a server gives
it seconds for everything.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from .environment import Environment, EnvironmentFailure, SignOnRefused
from .journal import told
from .model import Observation


_LOG = logging.getLogger("cuga.computer_use")

# How long a close that was cut off is given to let its session go: to close a page, or to end a program.
_LET_GO = 1.0


class SessionKey(NamedTuple):
    tenant: str
    conversation: str
    environment: str


@dataclass(slots=True)
class Session:
    key: SessionKey
    environment: Environment
    opened_at: float
    last_used: float
    observation: Optional[Observation] = None
    # Who sent the last action: the id of a procedure's run, or CHOOSER for an action that
    # somebody chose one at a time. A run reads it to learn that it was not alone.
    acted_by: Optional[str] = None
    # The last action that somebody chose and that was taken, in the words its reply used: the screen the
    # session shows was read after it. None when the last try was not taken, and when a procedure acted last.
    done: Optional[str] = None
    # Which session this is. A session that is opened again for the same conversation is another one: it
    # holds nothing of what was done in the one before, whatever screen it shows.
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # For how many seconds the session had been open when its conversation was given it: it was a spare
    # session, opened for whichever conversation came next. None for one that was opened for its conversation.
    spare_for: Optional[float] = None


CHOOSER = "chooser"


def as_opened(session: Session) -> Dict[str, Any]:
    """What the record of a conversation keeps about how its session was opened, beside its first screen.
    The application was reached, and signed on to, that much earlier than the conversation asked."""
    return {} if session.spare_for is None else {"spare_for": round(session.spare_for, 1)}


class NotTriedAgain(EnvironmentFailure):
    """No session was opened and the application was not reached: opening one failed a while ago and the
    time to try again has not come, or as many sessions are open as may be at once. Its text says which,
    in words for whoever asked for the session."""


class SessionRegistry:
    """``retry_after`` is how long a conversation is not given another try after a session failed to open.
    ``sign_on_retry_after`` is how long nobody is signed on to an application that refused the stored
    sign-on. Whoever is told "no session" tries again at once, and each try reaches the application.
    ``room_after`` is how long a session has to be unused before it may be closed to make room for
    another conversation: a request may be between two of its steps, with the model being asked."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        retry_after: float = 30.0,
        sign_on_retry_after: float = 600.0,
        room_after: float = 30.0,
    ) -> None:
        self._clock = clock
        self._sessions: Dict[SessionKey, Session] = {}
        self._busy: Set[SessionKey] = set()
        self._retry_after, self._sign_on_retry_after = retry_after, sign_on_retry_after
        # When opening failed, and when it may be tried again: for a conversation, and after a refused
        # sign-on for every conversation of that application, since they sign on with the same stored one.
        self._failed: Dict[SessionKey, Tuple[float, float]] = {}
        self._refused: Dict[Tuple[str, str], Tuple[float, float]] = {}
        # The spare sessions, each for an application as a tenant and an environment: what makes the
        # application's sessions where one is kept, the one that is open, the opening of one that is under
        # way, and the applications whose opening a conversation waits for.
        self._makes: Dict[Tuple[str, str], Callable[[], Environment]] = {}
        self._spares: Dict[Tuple[str, str], Session] = {}
        self._sparing: Dict[Tuple[str, str], "asyncio.Task[None]"] = {}
        self._awaited: Set[Tuple[str, str]] = set()
        # For an application: how many of its sessions may be open at once, and how many are being opened
        # for a conversation right now. Those have their place before they are open.
        self._most: Dict[Tuple[str, str], int] = {}
        self._opening: Dict[Tuple[str, str], int] = {}
        # And for making room: after how long a session may be closed for it, who says whether one may be,
        # and who is told that one was.
        self._room_after = room_after
        self._may_close: Dict[Tuple[str, str], Callable[[SessionKey], bool]] = {}
        self._closed: Dict[Tuple[str, str], Callable[[SessionKey, str], None]] = {}
        # Held while every session is being closed: whoever asks for the same meanwhile waits until they are.
        self._closing_all = asyncio.Lock()

    def enter(self, key: SessionKey) -> bool:
        """Mark ``key`` as in use. Returns False, and changes nothing, when it already is."""
        if key in self._busy:
            return False
        self._busy.add(key)
        return True

    def leave(self, key: SessionKey) -> None:
        self._busy.discard(key)

    def in_use(self, key: SessionKey) -> bool:
        return key in self._busy

    def get(self, key: SessionKey) -> Optional[Session]:
        return self._sessions.get(key)

    async def open(self, key: SessionKey, make: Callable[[], Environment]) -> Session:
        """Open a session for ``key`` and keep it. A session that is already open is returned as it is.
        Where a spare session of the application is kept, the conversation is given that one."""
        existing = self._sessions.get(key)
        if existing is not None:
            return existing
        not_yet = self.not_tried(key)
        if not_yet:
            raise NotTriedAgain(not_yet)
        of = (key.tenant, key.environment)
        session = await self._given_the_spare(key)
        if session is None:
            # The conversation may have waited for a spare session whose sign-on was then refused. Its own
            # session would sign on with the same stored sign-on, so what holds an opening back is asked again.
            not_yet = self.not_tried(key)
            if not_yet:
                raise NotTriedAgain(not_yet)
            await self._make_room(key)
            environment = make()
            now = self._clock()
            session = Session(key=key, environment=environment, opened_at=now, last_used=now)
            self._opening[of] = self._opening.get(of, 0) + 1
            try:
                session.observation = await environment.open()
            except BaseException as failure:
                await _close_quietly(environment)
                if isinstance(failure, Exception):  # a call that was cancelled did not fail
                    self._note_failure(key, failure)
                raise
            finally:
                self._opening[of] -= 1
                if not self._opening[of]:
                    del self._opening[of]
        self._sessions[key] = session
        self._open_spare(of)  # for the conversation that comes after this one
        return session

    # ── How many at once ─────────────────────────────────────────────────────

    def at_most(
        self,
        of: Tuple[str, str],
        most: Optional[int],
        *,
        may_close: Optional[Callable[[SessionKey], bool]] = None,
        closed: Optional[Callable[[SessionKey, str], None]] = None,
    ) -> None:
        """How many sessions of the application that ``of`` names, as a tenant and an environment, may be
        open at once. The spare session and a session that is being opened each have a place. With None,
        as many are opened as are asked for.

        Where no place is left, the session of the application that nobody has used for the longest time
        is closed for the conversation that comes. Never one in the middle of an action, never one that
        was used in the last ``room_after`` seconds, and never one that ``may_close`` says no to, such as
        the session of a conversation whose user is being asked. ``closed`` is told which session was
        closed and why. No session is closed for a spare one. A conversation that finds every session in
        use is not given one, and the application is not reached: ``not_tried`` says so, and ``open``
        raises it.
        """
        for kept, given in ((self._may_close, may_close), (self._closed, closed)):
            kept.pop(of, None)
            if given is not None:
                kept[of] = given
        if most is None:
            self._most.pop(of, None)
        elif most < 1:
            raise ValueError(f"the number of sessions that may be open at once is at least 1, not {most}")
        else:
            self._most[of] = most

    def _open_now(self, of: Tuple[str, str]) -> int:
        """How many places of the application are taken: by a conversation's session, by the spare one, and
        by one that is being opened."""
        held = sum(1 for key in self._sessions if (key.tenant, key.environment) == of)
        return held + (of in self._spares) + self._spare_on_its_way(of) + self._opening.get(of, 0)

    def _spare_on_its_way(self, of: Tuple[str, str]) -> bool:
        coming = self._sparing.get(of)
        return coming is not None and not coming.done()

    def _full(self, of: Tuple[str, str]) -> bool:
        return of in self._most and self._open_now(of) >= self._most[of]

    def _unused_longest(self, of: Tuple[str, str]) -> Optional[SessionKey]:
        """The session of the application that may be closed to make room: the one that nobody has used for
        the longest time, among those that are not in the middle of an action, were not used in the last
        ``room_after`` seconds, and may be closed as far as whoever holds them says."""
        now, may_close = self._clock(), self._may_close.get(of)
        unused = [
            (session.last_used, key)
            for key, session in self._sessions.items()
            if (key.tenant, key.environment) == of
            and key not in self._busy
            and now - session.last_used >= self._room_after
            and (may_close is None or may_close(key))
        ]
        return min(unused)[1] if unused else None

    def _all_in_use(self, key: SessionKey) -> str:
        most = self._most[(key.tenant, key.environment)]
        if most == 1:
            return f"1 session with {key.environment} is open and in use, and no more may be open at once."
        return f"{most} sessions with {key.environment} are open and in use, and no more may be open at once."

    def _no_room(self, key: SessionKey) -> str:
        """Why no session is opened for ``key`` although nothing failed: as many of its application are open
        as may be, and each is in use. Empty when one may be opened, when the conversation has one, when
        the spare session can be its own, and when one that nobody uses can be closed for it."""
        of = (key.tenant, key.environment)
        if key in self._sessions or not self._full(of):
            return ""
        if of in self._spares or (self._spare_on_its_way(of) and of not in self._awaited):
            return ""
        return "" if self._unused_longest(of) is not None else self._all_in_use(key)

    async def _make_room(self, key: SessionKey) -> None:
        """See that there is a place for one more session of the conversation's application: where none is
        left, close the session that nobody has used for the longest time. Raises when every one is in use."""
        of = (key.tenant, key.environment)
        while self._full(of):  # closing takes a moment, in which another conversation may take the place
            unused = self._unused_longest(of)
            if unused is None:
                raise NotTriedAgain(self._all_in_use(key))
            for_seconds = self._clock() - self._sessions[unused].last_used
            await self.close(unused)
            closed = self._closed.get(of)
            if closed is not None:
                closed(
                    unused,
                    "it was closed to make room for another conversation: "
                    f"nobody had used it for {for_seconds:.0f} seconds",
                )

    # ── A spare session ──────────────────────────────────────────────────────

    def keep_spare(self, of: Tuple[str, str], make: Callable[[], Environment]) -> None:
        """From now on keep one session of the application that ``of`` names, as a tenant and an
        environment, open before any conversation has asked for it: a spare session, made by ``make``.

        The conversation that needs a session next is given the spare one at once and does not wait for
        the application to open, and another is opened for the conversation after it. So the application
        is reached, and signed on to with the stored sign-on, before anybody has asked for anything: once
        now, and once more each time a conversation is given a session. A spare session that waited for as
        long as ``close_idle`` allows is closed as an idle session is, and no other is opened by the
        clock: the next one is opened when a conversation next opens a session. Call this in the loop
        that the sessions are used in.
        """
        self._makes[of] = make
        self._open_spare(of)

    async def spare_ready(self, of: Tuple[str, str]) -> bool:
        """Whether a spare session of the application that ``of`` names is open, once the opening of one
        that is under way has ended."""
        coming = self._sparing.get(of)
        if coming is not None and not coming.done():
            await asyncio.wait({coming})
        return of in self._spares

    def _open_spare(self, of: Tuple[str, str]) -> None:
        """Start to open the spare session of ``of``, where one is kept and none is there or on its way.
        Not while nobody is signed on after a refused sign-on: every try counts against the account."""
        make = self._makes.get(of)
        if make is None or of in self._spares or self._spare_on_its_way(of):
            return
        if self._full(of):
            return  # there is no place for it, and no session is closed for a spare one
        refused = self._refused.get(of)
        if refused is not None and self._clock() < refused[1]:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # nothing runs that could open it: it is started when a conversation next opens a session
        opening = loop.create_task(
            self._spare_opened(of, make), name=f"computer_use: spare session of {of[1]}"
        )
        self._sparing[of] = opening
        opening.add_done_callback(lambda done: self._spare_came(of, done))

    def _spare_came(self, of: Tuple[str, str], done: "asyncio.Task[None]") -> None:
        if self._sparing.get(of) is done:
            del self._sparing[of]

    async def _spare_opened(self, of: Tuple[str, str], make: Callable[[], Environment]) -> None:
        environment: Optional[Environment] = None
        try:
            environment = make()
            now = self._clock()
            observation = await environment.open()
            self._spares[of] = Session(
                key=SessionKey(of[0], "", of[1]),
                environment=environment,
                opened_at=now,
                last_used=now,
                observation=observation,
            )
            environment = None  # it is held now
        except Exception as failure:  # noqa: BLE001 - nobody waits for this opening: the log is told
            if isinstance(failure, SignOnRefused):
                # The conversations sign on with the same stored sign-on: none of them is signed on either.
                at = self._clock()
                self._refused[of] = (at, at + self._sign_on_retry_after)
            told(of[1], "the spare session could not be opened", failure)
        finally:
            if environment is not None:
                await _close_quietly(environment)

    async def _given_the_spare(self, key: SessionKey) -> Optional[Session]:
        """The spare session of the conversation's application, as the conversation's own from now on. None
        when there is none to give: the conversation's session is then opened in the ordinary way."""
        of = (key.tenant, key.environment)
        if of in self._awaited:
            return None  # another conversation waits for the one that is being opened: it is that one's
        coming = self._sparing.get(of)
        if self._spare_on_its_way(of):
            # It is there sooner than a session that is opened from now.
            self._awaited.add(of)
            try:
                await asyncio.wait({coming})
            finally:
                self._awaited.discard(of)
        spare = self._spares.pop(of, None)
        if spare is None:
            return None
        # It is no spare session any more and not yet the conversation's. Reading its screen takes a moment,
        # and it keeps its place meanwhile, as a session that is being opened for a conversation does.
        self._opening[of] = self._opening.get(of, 0) + 1
        try:
            # The application may have gone on since the session was opened, or have ended it: the screen
            # is the one of now, as the first screen of a session that is opened now is.
            observation = await spare.environment.observe()
        except BaseException as failure:
            await _close_quietly(spare.environment)
            if not isinstance(failure, Exception):
                raise  # a call that was cancelled: no session is left open that nobody holds
            told(key.environment, "the spare session was no longer there", failure)
            return None
        finally:
            self._opening[of] -= 1
            if not self._opening[of]:
                del self._opening[of]
        now = self._clock()
        return Session(
            key=key,
            environment=spare.environment,
            opened_at=spare.opened_at,
            last_used=now,
            observation=observation,
            id=spare.id,
            spare_for=now - spare.opened_at,
        )

    def not_tried(self, key: SessionKey) -> str:
        """Why no session is opened for ``key`` now, in a sentence for whoever asked for one: opening one
        failed a while ago, and for how much longer none is tried, or as many are open as may be. Empty
        when opening would be tried."""
        now = self._clock()
        for held, what, why in (
            (
                self._refused.get((key.tenant, key.environment)),
                "The sign-on was refused",
                ": every try counts against the account.",
            ),
            (self._failed.get(key), "Opening one failed", "."),
        ):
            if held is not None and now < held[1]:
                ago, more = now - held[0], held[1] - now
                if ago < 1:
                    return f"{what} just now and is not tried again for {more:.0f} seconds{why}"
                return (
                    f"{what} {ago:.0f} seconds ago and is not tried again for another {more:.0f} seconds{why}"
                )
        return self._no_room(key)

    def allow(self, key: Optional[SessionKey] = None, *, of: Optional[Tuple[str, str]] = None) -> None:
        """Let a session be opened at once: for the one who put right what stopped it. With no key, for
        every conversation of the application that ``of`` names, as a tenant and an environment, or of
        every application when it names none."""
        if key is not None:
            self._failed.pop(key, None)
            self._refused.pop((key.tenant, key.environment), None)
        elif of is None:
            self._failed.clear()
            self._refused.clear()
        else:
            for failed in [one for one in self._failed if (one.tenant, one.environment) == of]:
                del self._failed[failed]
            self._refused.pop(of, None)

    def _note_failure(self, key: SessionKey, failure: Exception) -> None:
        now = self._clock()
        for kept in (self._failed, self._refused):  # what has run out is not kept for ever
            for old in [what for what, (_, until) in kept.items() if until <= now]:
                del kept[old]
        if isinstance(failure, SignOnRefused):
            self._refused[(key.tenant, key.environment)] = (now, now + self._sign_on_retry_after)
        else:
            self._failed[key] = (now, now + self._retry_after)

    def acted(self, key: SessionKey, by: str) -> None:
        """Note who is about to send an action on the session of ``key``."""
        session = self._sessions.get(key)
        if session is not None:
            session.acted_by = by
            session.done = None

    def touch(self, key: SessionKey, observation: Optional[Observation] = None) -> None:
        session = self._sessions.get(key)
        if session is not None:
            session.last_used = self._clock()
            if observation is not None:
                session.observation = observation

    async def close(self, key: SessionKey) -> bool:
        """Close and forget the session of ``key``. Returns False when there was none."""
        session = self._sessions.pop(key, None)
        if session is None:
            return False
        await _close_quietly(session.environment)
        return True

    def forget(self, key: SessionKey) -> None:
        """Drop a session that is already known to be gone, without calling it."""
        self._sessions.pop(key, None)

    async def close_idle(
        self, max_idle: float, *, of: Optional[Callable[[SessionKey], bool]] = None
    ) -> List[SessionKey]:
        """Close every session that nobody used for ``max_idle`` seconds and that is not in use right now.

        With ``of``, only the sessions it says yes to: a registry may hold the sessions of more than
        one environment. Returns the keys of the sessions that were closed.
        """
        now = self._clock()
        idle = [
            key
            for key, session in self._sessions.items()
            if now - session.last_used >= max_idle and (of is None or of(key))
        ]
        closed = []
        for key in idle:
            # Closing one takes a moment, and in that moment a conversation may take another up again. One in
            # the middle of an action is left alone, and so is one that was used since the list was made: its
            # conversation is between two of its steps.
            session = self._sessions.get(key)
            if session is None or key in self._busy or now - session.last_used < max_idle:
                continue
            if await self.close(key):
                closed.append(key)
        # A spare session that waited this long is closed as well: the application may have ended it since.
        # It was no conversation's, so it is not among the keys that are returned.
        for named, spare in list(self._spares.items()):
            waited = now - spare.last_used >= max_idle and (of is None or of(spare.key))
            if waited and self._spares.get(named) is spare:  # else a conversation was given it meanwhile
                del self._spares[named]
                await _close_quietly(spare.environment)
        return closed

    async def close_all(
        self,
        *,
        within: Optional[float] = None,
        under_way: Optional[Dict["asyncio.Task[Any]", str]] = None,
    ) -> int:
        """Close every session, the spare ones too, and keep no spare session from now on.

        They are closed side by side: to close a session is to sign off from its application, and one
        after another that adds up. With ``within``, a close that has not ended after that many seconds
        is cut off. Its session is dropped as it is, and the application may still count it as signed
        on: that is said in the log. A server that is told to stop has seconds, and what it does after
        its sign-offs has to be done as well. Returns how many closes were cut off.

        ``under_way`` are closes that somebody began before this call, each with the application it
        signs off from. The registry holds their sessions no longer. They are waited for and cut off
        with the others, in the same time.

        Whoever calls this while it is under way waits until every session is closed: what the sessions
        share, such as a browser, may be ended only then.
        """
        until = None if within is None else time.monotonic() + within

        def left() -> Optional[float]:
            return None if until is None else max(0.0, until - time.monotonic())

        async with self._closing_all:
            self._makes.clear()
            openings = dict(self._sparing)
            for opening in openings.values():
                opening.cancel()
            if openings:
                # Each gives back what it held: a session that was half open is closed, in the same time.
                await asyncio.wait(openings.values(), timeout=left())
            self._sparing.clear()
            # The registry holds none of them from here on: nobody is given a session that is being closed.
            leaving = [*self._spares.values(), *self._sessions.values()]
            self._spares.clear()
            self._sessions.clear()
            # Each close, and the application it signs off from.
            closing = {
                asyncio.ensure_future(_close_quietly(session.environment)): session.key.environment
                for session in leaving
            }
            closing.update({opening: of[1] for of, opening in openings.items() if not opening.done()})
            closing.update({close: named for close, named in (under_way or {}).items() if not close.done()})
            if not closing:
                return 0
            try:
                _, late = await asyncio.wait(closing, timeout=left())
            except asyncio.CancelledError:
                for cut_off in closing:  # whoever closes them waits no longer: none goes on behind their back
                    cut_off.cancel()
                raise
            if late:
                for cut_off in late:
                    cut_off.cancel()
                await asyncio.wait(late, timeout=_LET_GO)
                _LOG.warning(
                    "%d of %d sessions (%s) took longer than %g seconds to close and were dropped as they "
                    "were: the application may still count them as signed on.",
                    len(late),
                    len(closing),
                    ", ".join(sorted({closing[cut_off] for cut_off in late})),
                    within,
                )
            return len(late)

    def __len__(self) -> int:
        """How many conversations have a session. A spare session is no conversation's."""
        return len(self._sessions)


async def _close_quietly(environment: Environment) -> None:
    """Closing must not hide the reason a session is being closed."""
    try:
        await environment.close()
    except Exception:  # noqa: BLE001 - a session that fails to close is still gone for us
        pass
