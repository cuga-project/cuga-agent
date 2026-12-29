"""Every session is closed at once: when the server is told to stop, and when a program is done.

To close a session is to sign off from its application, and that takes a moment. A server that is told to
stop is given seconds for all of it. So the sessions are closed side by side, and a close that takes longer
than the time given is cut off: its session is dropped as it is, and that is said.

First the registry by itself, over sessions whose close takes as long as a test says. Then an adapter, the
environments of a server, and the times of the stop held against each other.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, List, Optional

import pytest

from cuga.backend.computer_use import SessionKey, SessionRegistry, hosting, make_observation, sessions

from .test_adapter import Bench, a_few_turns

pytestmark = pytest.mark.unit

DESK = ("tenant", "order-desk")


def conversation(name: str, of: Any = DESK) -> SessionKey:
    return SessionKey(of[0], name, of[1])


async def soon(awaited: Any, within: float = 5.0) -> Any:
    """What awaited gives. A test that would wait for ever where a rule is broken fails instead."""
    return await asyncio.wait_for(awaited, timeout=within)


class _Leaving:
    """A session whose close takes as long as it is told, and that says what became of the close."""

    kind = "fake"

    def __init__(
        self,
        *,
        takes: float = 0.0,
        until: Optional[asyncio.Event] = None,
        fails: Optional[Exception] = None,
        letting_go_takes: float = 0.0,
        beside: Optional["_Beside"] = None,
    ) -> None:
        self.takes, self.until, self.fails, self.letting_go_takes = takes, until, fails, letting_go_takes
        self.beside = beside
        self.state, self.let_go = "open", False

    def actions(self) -> tuple:
        return ()

    async def open(self) -> Any:
        return make_observation(version=1, stable=True, title="start", address="a", elements=[])

    async def close(self) -> None:
        self.state = "signing off"
        try:
            if self.beside is not None:
                await self.beside.every_one_began()
            if self.until is not None:
                await self.until.wait()
            if self.takes:
                await asyncio.sleep(self.takes)
            if self.fails is not None:
                raise self.fails
            self.state = "signed off"
        except asyncio.CancelledError:
            self.state = "cut off"
            raise
        finally:
            if self.letting_go_takes:
                await asyncio.sleep(self.letting_go_takes)
            self.let_go = True


class _Beside:
    """Closes that go on only once every one of them has begun: one after another they would never."""

    def __init__(self, how_many: int) -> None:
        self.how_many, self.began, self.all = how_many, 0, asyncio.Event()
        self.alone = 0

    async def every_one_began(self) -> None:
        self.began += 1
        if self.began == self.how_many:
            self.all.set()
        try:
            await asyncio.wait_for(self.all.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            self.alone += 1


async def a_registry_of(*leaving: _Leaving, spare: Optional[_Leaving] = None) -> SessionRegistry:
    registry = SessionRegistry()
    if spare is not None:
        registry.keep_spare(("tenant", "another-desk"), lambda: spare)
        assert await soon(registry.spare_ready(("tenant", "another-desk"))) is True
    for at, one in enumerate(leaving):
        await registry.open(conversation(f"conversation-{at}"), lambda one=one: one)
    return registry


# ── The registry ─────────────────────────────────────────────────────────────


async def test_the_sessions_are_closed_side_by_side_and_the_spare_one_with_them():
    beside = _Beside(6)
    leaving = [_Leaving(beside=beside) for _ in range(6)]
    registry = await a_registry_of(*leaving[:5], spare=leaving[5])

    cut_off = await soon(registry.close_all())

    assert beside.alone == 0, "a close waited for the one before it"
    assert [one.state for one in leaving] == ["signed off"] * 6 and cut_off == 0
    assert len(registry) == 0 and await registry.spare_ready(("tenant", "another-desk")) is False


async def test_nobody_is_given_a_session_that_is_being_closed():
    let = asyncio.Event()
    registry = await a_registry_of(_Leaving(until=let), _Leaving(until=let))

    closing = asyncio.ensure_future(registry.close_all())
    await a_few_turns()

    assert [registry.get(conversation(f"conversation-{at}")) for at in range(2)] == [None, None]
    let.set()
    assert await soon(closing) == 0


async def test_a_close_that_takes_longer_than_the_time_given_is_cut_off_and_its_session_let_go():
    quick, slow, as_slow = _Leaving(), _Leaving(takes=60), _Leaving(takes=60)
    registry = await a_registry_of(quick, slow, as_slow)

    began = time.monotonic()
    cut_off = await soon(registry.close_all(within=0.2))
    took = time.monotonic() - began

    assert cut_off == 2 and quick.state == "signed off"
    assert [(one.state, one.let_go) for one in (slow, as_slow)] == [("cut off", True)] * 2
    assert 0.2 <= took < 2, f"the time given is for all of them together: {took:.2f} s"


async def test_without_a_time_given_every_close_is_waited_for():
    slow = _Leaving(takes=0.3)
    registry = await a_registry_of(slow)

    assert await soon(registry.close_all()) == 0
    assert slow.state == "signed off"


async def test_a_close_that_fails_does_not_keep_the_others_from_closing():
    broken, whole = _Leaving(fails=ConnectionResetError("the browser is gone")), _Leaving(takes=0.05)
    registry = await a_registry_of(broken, whole)

    assert await soon(registry.close_all(within=2)) == 0
    assert whole.state == "signed off" and broken.let_go


async def test_a_close_that_is_cut_off_is_given_a_moment_to_let_go_and_no_more(monkeypatch):
    monkeypatch.setattr(sessions, "_LET_GO", 0.1)
    stuck = _Leaving(takes=60, letting_go_takes=60)
    registry = await a_registry_of(stuck)

    began = time.monotonic()
    assert await soon(registry.close_all(within=0.1)) == 1
    assert time.monotonic() - began < 2 and stuck.state == "cut off"


async def test_a_spare_session_that_is_still_being_opened_is_closed_within_the_same_time():
    # Its opening is ended, and what was open of it by then is closed: that signs off as well.
    never = asyncio.Event()

    class _HalfOpen(_Leaving):
        async def open(self) -> Any:
            await never.wait()

    half_open, quick, slow = _HalfOpen(takes=60), _Leaving(), _Leaving(takes=60)
    registry = await a_registry_of(quick, slow)
    registry.keep_spare(("tenant", "another-desk"), lambda: half_open)
    await a_few_turns()

    began = time.monotonic()
    cut_off = await soon(registry.close_all(within=1.0))
    took = time.monotonic() - began

    assert cut_off == 2 and (half_open.state, slow.state, quick.state) == ("cut off", "cut off", "signed off")
    assert took < 1.7, f"the time is one, from the beginning, and no step begins it anew: {took:.2f} s"


async def test_where_whoever_closes_them_waits_no_longer_the_closes_are_cut_off():
    let = asyncio.Event()
    slow = _Leaving(until=let)
    registry = await a_registry_of(slow)

    closing = asyncio.ensure_future(registry.close_all())
    await a_few_turns()
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    await a_few_turns()

    assert closing.cancelled() and (slow.state, slow.let_go) == ("cut off", True), (
        "a close went on behind the back of whoever had asked for it"
    )
    assert await soon(registry.close_all()) == 0, "and the registry can be closed again"


async def test_whoever_asks_while_the_sessions_are_being_closed_waits_until_they_are():
    # Two applications may keep their sessions in one registry. The one that is closed second finds no
    # session, and would end what its sessions shared, a browser, while they still sign off through it.
    let = asyncio.Event()
    slow = _Leaving(until=let)
    registry = await a_registry_of(slow)

    first = asyncio.ensure_future(registry.close_all())
    await a_few_turns()
    second = asyncio.ensure_future(registry.close_all())
    await a_few_turns()

    assert not second.done() and slow.state == "signing off"
    let.set()
    assert await soon(first) == 0 and await soon(second) == 0
    assert slow.state == "signed off"


async def test_sessions_that_were_cut_off_are_named_in_the_log(caplog):
    registry = await a_registry_of(_Leaving(), _Leaving(takes=60), _Leaving(takes=60))

    with caplog.at_level(logging.WARNING, logger="cuga.computer_use"):
        await soon(registry.close_all(within=0.1))

    (said,) = [record.getMessage() for record in caplog.records]
    assert "2 of 3 sessions (order-desk)" in said and "0.1 seconds" in said
    assert "may still count them as signed on" in said


async def test_nothing_is_said_where_every_session_closed_in_time(caplog):
    registry = await a_registry_of(_Leaving(), _Leaving(takes=0.05))

    with caplog.at_level(logging.WARNING, logger="cuga.computer_use"):
        await soon(registry.close_all(within=2))

    assert caplog.records == []


# ── An adapter ───────────────────────────────────────────────────────────────


class _Shared:
    """What an adapter's sessions share, such as one browser. It notes how many sessions had not been
    closed yet when it was ended."""

    def __init__(self, leaving: List[_Leaving]) -> None:
        self.leaving, self.ended_under = leaving, None

    async def aclose(self) -> None:
        self.ended_under = sum(one.state in ("open", "signing off") for one in self.leaving)


async def test_an_adapter_gives_its_sessions_the_time_it_is_given_and_ends_what_they_shared_after():
    leaving = [_Leaving(takes=0.1), _Leaving(takes=60)]
    use = Bench().use
    for at, one in enumerate(leaving):
        await use.sessions.open(conversation(f"conversation-{at}"), lambda one=one: one)
    shared = use._source = _Shared(leaving)  # noqa: SLF001 - as an adapter that is made from files has one

    began = time.monotonic()
    await soon(use.aclose(within=0.3))

    assert [one.state for one in leaving] == ["signed off", "cut off"]
    assert shared.ended_under == 0, "the browser was ended under sessions that had not signed off yet"
    assert time.monotonic() - began < 2


async def test_an_adapter_that_is_given_no_time_waits_for_every_close():
    slow = _Leaving(takes=0.3)
    use = Bench().use
    await use.sessions.open(conversation("conversation-0"), lambda: slow)

    await soon(use.aclose())

    assert slow.state == "signed off"


async def test_a_close_that_the_end_of_a_task_began_has_the_time_given_and_takes_none_of_the_others():
    # The registry holds that session no longer: only the adapter knows that it is still signing off.
    slow, quick = _Leaving(takes=60), _Leaving(takes=0.1)
    bench = Bench(close_on_task_end=True)
    use = bench.use
    await use.attach(bench.agent)
    await use.sessions.open(use.key("conversation-1"), lambda: slow)
    await use.sessions.open(use.key("conversation-2"), lambda: quick)
    bench.hook.on_task_end("the answer")
    await a_few_turns()
    assert slow.state == "signing off" and len(use.sessions) == 1

    began = time.monotonic()
    await soon(use.aclose(within=0.3))

    assert (slow.state, slow.let_go) == ("cut off", True)
    assert quick.state == "signed off", "they are closed side by side, and not in the time that is left"
    assert time.monotonic() - began < 2


async def test_what_an_opening_that_the_adapter_ends_held_is_closed_within_the_time_given():
    never = asyncio.Event()

    class _HalfOpen(_Leaving):
        async def open(self) -> Any:
            await never.wait()

    half_open = _HalfOpen(takes=60)

    class _OpenedAhead(Bench):
        def make(self) -> Any:
            return half_open

    bench = _OpenedAhead(open_early=True)
    await bench.use.attach(bench.agent)
    bench.screen()  # no loop made the session ready, so it is opened ahead of the model's next call
    await a_few_turns()

    began = time.monotonic()
    await soon(bench.use.aclose(within=0.3))

    assert (half_open.state, half_open.let_go) == ("cut off", True)
    assert time.monotonic() - began < 2


async def test_an_adapter_that_is_given_no_time_waits_for_a_close_that_the_end_of_a_task_began():
    slow = _Leaving(takes=0.3)
    bench = Bench(close_on_task_end=True)
    await bench.use.attach(bench.agent)
    await bench.use.sessions.open(bench.use.key("conversation-1"), lambda: slow)
    bench.hook.on_task_end("the answer")
    await a_few_turns()

    await soon(bench.use.aclose())

    assert slow.state == "signed off"


# ── The environments of a server ─────────────────────────────────────────────


class _Application:
    """An adapter as the server's environments hold it: it notes how it was closed."""

    def __init__(self, beside: Optional[_Beside] = None, fails: Optional[Exception] = None) -> None:
        self.beside, self.fails, self.closed_within = beside, fails, []

    async def aclose(self, *, within: Optional[float] = None) -> None:
        if self.beside is not None:
            await self.beside.every_one_began()
        if self.fails is not None:
            raise self.fails
        await asyncio.sleep(0.05)  # closing takes a moment
        self.closed_within.append(within)


def _hosted(*applications: _Application) -> hosting.Hosted:
    return hosting.Hosted(list(applications), "", {}, None, [])  # type: ignore[arg-type]


@pytest.fixture
def hosted_by_the_process(monkeypatch):
    held: dict = {}
    monkeypatch.setattr(hosting, "_HOSTED", held)
    return held


async def test_a_server_that_stops_gives_all_its_applications_one_time_side_by_side(hosted_by_the_process):
    beside = _Beside(3)
    first, second, third = (_Application(beside) for _ in range(3))
    hosted_by_the_process.update({"one graph's": _hosted(first, second), "another's": _hosted(third)})

    await soon(hosting.close_all())

    assert beside.alone == 0, "an application waited for the one before it"
    assert [one.closed_within for one in (first, second, third)] == [[hosting.STOP_SECONDS]] * 3
    assert hosted_by_the_process == {}


async def test_an_application_that_fails_to_close_does_not_keep_the_others_from_closing(
    hosted_by_the_process,
):
    broken, whole, other = (
        _Application(fails=RuntimeError("its browser is gone")),
        _Application(),
        _Application(),
    )
    hosted_by_the_process.update({"one graph's": _hosted(broken, whole), "another's": _hosted(other)})

    with pytest.raises(RuntimeError, match="its browser is gone"):  # the server notes it and goes on
        await soon(hosting.close_all())

    assert whole.closed_within == [hosting.STOP_SECONDS] and other.closed_within == [hosting.STOP_SECONDS], (
        "the others were left in the middle of closing"
    )


async def test_the_environments_of_a_program_that_is_done_are_given_no_time_limit():
    one = _Application()

    await soon(_hosted(one).aclose())

    assert one.closed_within == [None]


# ── The times of a stop ──────────────────────────────────────────────────────


def test_the_sign_offs_fit_into_the_time_that_the_server_is_given_to_end():
    # The stop of `cuga start` tells the server to end and waits PROCESS_STOP_TIMEOUT for it. In that time
    # the server gives the replies that are still open their limit, signs off, and closes what else it
    # holds: a second is kept for that.
    from cuga.cli import app_manager
    from cuga.cli import main as cli_main

    needed = app_manager.GRACEFUL_SHUTDOWN_SECONDS + hosting.STOP_SECONDS + sessions._LET_GO + 1  # noqa: SLF001
    assert needed <= cli_main.PROCESS_STOP_TIMEOUT, (
        f"{needed:g} s against {cli_main.PROCESS_STOP_TIMEOUT:g} s"
    )
    assert hosting.STOP_SECONDS >= 3, "a sign-off is a click and a page that comes back"
