"""A spare session: one that is open before any conversation has asked for it.

The registry keeps it. The conversation that needs a session next is given it at once, and another is opened
for the conversation after that one. First the registry by itself, over sessions that only count what is asked
of them. Then an adapter over the order desk. The key of ``site.yaml`` is tested with the files, and the
server with its graph.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, List, Optional

import pytest

from cuga.backend.computer_use import (
    MemoryJournal,
    SessionKey,
    SessionRegistry,
    SignOnRefused,
    make_observation,
)
from cuga.backend.computer_use.sessions import NotTriedAgain

from .test_adapter import Bench, HeldBench, a_few_turns

pytestmark = pytest.mark.unit

DESK = ("tenant", "order-desk")
OPENING = "computer_use: spare session of order-desk"


def conversation(name: str, of: Any = DESK) -> SessionKey:
    return SessionKey(of[0], name, of[1])


def openings() -> List[Any]:
    return [task for task in asyncio.all_tasks() if task.get_name() == OPENING]


async def soon(awaited: Any) -> Any:
    """What awaited gives. A test that would wait for ever where a rule is broken fails instead."""
    return await asyncio.wait_for(awaited, timeout=5)


class _Session:
    """A session that counts what is asked of it. Its screen's version says how often it was read again."""

    kind = "fake"

    def __init__(
        self,
        *,
        fails: Optional[Exception] = None,
        let: Optional[asyncio.Event] = None,
        let_read: Optional[asyncio.Event] = None,
    ) -> None:
        self.fails, self.let, self.let_read = fails, let, let_read
        self.opened = self.read = self.closed = 0
        self.gone = False

    def actions(self) -> tuple:
        return ()

    async def open(self) -> Any:
        self.opened += 1
        if self.let is not None:
            await self.let.wait()
        if self.fails is not None:
            raise self.fails
        return self._screen()

    async def observe(self) -> Any:
        if self.let_read is not None:
            await self.let_read.wait()
        if self.gone:
            raise ConnectionResetError("the browser is gone")
        self.read += 1
        return self._screen()

    async def close(self) -> None:
        self.closed += 1

    def _screen(self) -> Any:
        return make_observation(version=1 + self.read, stable=True, title="start", address="a", elements=[])


class _Makes:
    """What makes the sessions of one application, and every session it made, in order."""

    def __init__(self, **how: Any) -> None:
        self.how = how
        self.all: List[_Session] = []

    def __call__(self) -> _Session:
        self.all.append(_Session(**self.how))
        return self.all[-1]


# ── The registry ─────────────────────────────────────────────────────────────


async def test_a_spare_session_is_opened_before_any_conversation_asks():
    registry, made = SessionRegistry(), _Makes()

    registry.keep_spare(DESK, made)

    assert await registry.spare_ready(DESK) is True
    assert [session.opened for session in made.all] == [1], "one, and it is opened"
    assert len(registry) == 0 and registry.get(conversation("")) is None, "it is no conversation's session"
    await registry.close_all()


async def test_no_spare_session_is_kept_where_nobody_asked_for_one():
    registry, made = SessionRegistry(), _Makes()

    session = await registry.open(conversation("one"), made)
    await a_few_turns()

    assert len(made.all) == 1 and session.spare_for is None, "the one session, opened for its conversation"
    assert await registry.spare_ready(DESK) is False and openings() == []
    await registry.close_all()


async def test_the_conversation_that_comes_next_is_given_the_spare_session_and_another_is_opened():
    registry, made = SessionRegistry(), _Makes()
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)

    first = await registry.open(conversation("one"), made)

    assert first.environment is made.all[0] and made.all[0].opened == 1, "nothing was opened for it"
    assert first.key == conversation("one") and registry.get(conversation("one")) is first
    assert await registry.spare_ready(DESK) is True and len(made.all) == 2, (
        "one for the conversation after it"
    )

    assert await registry.open(conversation("one"), made) is first, "a conversation that has one keeps it"
    second = await registry.open(conversation("two"), made)

    assert second.environment is made.all[1] and second.id != first.id
    assert await registry.spare_ready(DESK) is True and len(made.all) == 3 and len(registry) == 2
    assert all(session.opened == 1 for session in made.all)
    await registry.close_all()


async def test_the_screen_of_a_spare_session_is_read_when_the_conversation_is_given_it():
    """The application may have gone on since the session was opened. An action that is chosen on the screen
    of then would be refused as chosen on an old one."""
    now = [100.0]
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    now[0] = 160.0

    session = await registry.open(conversation("one"), made)

    assert made.all[0].read == 1 and session.observation.version == 2, "the screen of now"
    assert session.spare_for == 60.0, "how long it had been open is kept, for the record of what was done"
    assert session.last_used == 160.0, "it was not used before: the time until it counts as idle starts now"
    await registry.close_all()


async def test_a_conversation_waits_for_the_spare_session_that_is_being_opened():
    """It is there sooner than a session that is opened from now."""
    let = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let=let)
    registry.keep_spare(DESK, made)

    opening = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()
    assert not opening.done() and len(made.all) == 1, "no second session is opened for it"
    let.set()

    assert (await soon(opening)).environment is made.all[0]
    await registry.close_all()


async def test_only_one_conversation_waits_for_it_and_another_opens_its_own():
    let = asyncio.Event()
    registry, spare, own = SessionRegistry(), _Makes(let=let), _Makes()
    registry.keep_spare(DESK, spare)

    one = asyncio.ensure_future(registry.open(conversation("one"), own))
    await a_few_turns()
    two = await soon(registry.open(conversation("two"), own))
    await a_few_turns()

    assert two.environment is own.all[0] and two.spare_for is None, "opened at once, in the ordinary way"
    assert len(spare.all) == 1, "and no second spare session is opened beside the one on its way"
    let.set()
    assert (await soon(one)).environment is spare.all[0], "the one that waited is the one that is given it"
    assert len(own.all) == 1
    await registry.close_all()


async def test_a_call_that_is_cancelled_while_it_waits_leaves_the_spare_session_for_the_next():
    let = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let=let)
    registry.keep_spare(DESK, made)
    waiting = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    let.set()

    assert await soon(registry.spare_ready(DESK)) is True and made.all[0].closed == 0
    assert (await soon(registry.open(conversation("two"), made))).environment is made.all[0]
    await registry.close_all()


async def test_a_spare_session_that_is_gone_is_closed_and_the_conversation_opens_its_own(caplog):
    registry, made = SessionRegistry(), _Makes()
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    made.all[0].gone = True

    with caplog.at_level(logging.WARNING, logger="cuga.computer_use"):
        session = await registry.open(conversation("one"), made)

    assert session.environment is made.all[1] and session.spare_for is None
    assert made.all[0].closed == 1, "what is left of it is given back"
    assert "order-desk: the spare session was no longer there: ConnectionResetError" in caplog.text
    await registry.close_all()


async def test_a_call_that_is_cancelled_while_the_spare_session_is_read_leaves_nothing_open():
    let_read = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let_read=let_read)
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)

    taking = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()
    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking

    assert made.all[0].closed == 1 and registry.get(conversation("one")) is None
    assert registry.not_tried(conversation("one")) == "", "nothing failed: the next call tries"
    await registry.close_all()


async def test_a_spare_session_that_cannot_be_opened_holds_no_conversation_back(caplog):
    registry, own = SessionRegistry(), _Makes()
    spare = _Makes(fails=ConnectionRefusedError("nobody answers"))

    with caplog.at_level(logging.WARNING, logger="cuga.computer_use"):
        registry.keep_spare(DESK, spare)
        assert await registry.spare_ready(DESK) is False

    assert spare.all[0].closed == 1 and "order-desk: the spare session could not be opened" in caplog.text
    await a_few_turns()
    assert len(spare.all) == 1 and openings() == [], "it is not tried again by itself"
    assert registry.not_tried(conversation("one")) == "", "no conversation has tried anything"

    session = await registry.open(conversation("one"), own)

    assert session.environment is own.all[0]
    assert await registry.spare_ready(DESK) is False and len(spare.all) == 2, (
        "tried once more, now that the application answered a conversation"
    )
    await registry.close_all()


async def test_after_the_sign_on_of_a_spare_session_was_refused_nobody_is_signed_on_for_a_while():
    """A stored sign-on that is wrong stays wrong, and every try counts against the account."""
    now = [0.0]
    registry, own = SessionRegistry(clock=lambda: now[0], sign_on_retry_after=600.0), _Makes()
    spare = _Makes(fails=SignOnRefused("the sign-on was refused"))
    registry.keep_spare(DESK, spare)
    assert await registry.spare_ready(DESK) is False

    now[0] = 45.0
    with pytest.raises(NotTriedAgain) as refused:
        await registry.open(conversation("one"), own)
    registry.keep_spare(DESK, spare)
    await a_few_turns()

    assert str(refused.value).startswith("The sign-on was refused 45 seconds ago and is not tried again")
    assert len(own.all) == 0 and len(spare.all) == 1, "the application was reached once"

    now[0] = 601.0
    assert (await registry.open(conversation("one"), own)).environment is own.all[0]
    await registry.close_all()


async def test_a_conversation_that_waited_for_a_spare_session_whose_sign_on_was_refused_does_not_sign_on_either():
    """It asked while the spare session was being opened, when nothing was known against the sign-on. Gone on
    as before, it signed on with the same stored sign-on a moment after the refusal: one more try against
    the account."""
    let = asyncio.Event()
    registry, own = SessionRegistry(sign_on_retry_after=600.0), _Makes()
    spare = _Makes(let=let, fails=SignOnRefused("the sign-on was refused"))
    registry.keep_spare(DESK, spare)
    waiting = asyncio.ensure_future(registry.open(conversation("one"), own))
    await a_few_turns()
    assert not waiting.done() and len(own.all) == 0, "it waits for the one on its way"

    let.set()
    with pytest.raises(NotTriedAgain) as refused:
        await soon(waiting)

    assert str(refused.value) == (
        "The sign-on was refused just now and is not tried again for 600 seconds: "
        "every try counts against the account."
    )
    assert len(own.all) == 0 and len(spare.all) == 1, "the application was reached once"
    await registry.close_all()


async def test_a_spare_session_that_nobody_took_for_long_is_closed_and_no_other_is_opened_by_the_clock():
    """The application may have ended it since. It is not visited again and again while nobody asks."""
    now = [0.0]
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    used = await registry.open(conversation("one"), made)
    await registry.spare_ready(DESK)
    now[0] = 299.0
    assert await registry.close_idle(max_idle=300.0) == [] and made.all[1].closed == 0, "not yet"
    now[0] = 500.0
    registry.touch(used.key)
    now[0] = 600.0

    assert await registry.close_idle(max_idle=300.0, of=lambda key: key.environment == "returns") == []
    assert made.all[1].closed == 0, "only the sessions that were asked about"
    closed = await registry.close_idle(max_idle=300.0, of=lambda key: key.environment == "order-desk")

    assert closed == [], "no conversation lost a session"
    assert made.all[1].closed == 1 and made.all[0].closed == 0
    await a_few_turns()
    assert await registry.spare_ready(DESK) is False and len(made.all) == 2

    assert (await registry.open(conversation("two"), made)).environment is made.all[2], "opened for it"
    assert await registry.spare_ready(DESK) is True and len(made.all) == 4, "and one for whoever comes next"
    await registry.close_all()


async def test_closing_the_registry_closes_the_spare_session_and_keeps_none_from_then_on():
    registry, made = SessionRegistry(), _Makes()
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)

    await registry.close_all()

    assert made.all[0].closed == 1
    await registry.open(conversation("one"), made)
    await a_few_turns()
    assert len(made.all) == 2 and await registry.spare_ready(DESK) is False and openings() == []
    await registry.close_all()


async def test_closing_the_registry_ends_a_spare_session_that_is_being_opened():
    registry, made = SessionRegistry(), _Makes(let=asyncio.Event())
    registry.keep_spare(DESK, made)
    await a_few_turns()
    assert len(openings()) == 1 and made.all[0].opened == 1

    await registry.close_all()

    assert openings() == [] and made.all[0].closed == 1, "what it held is given back"
    assert await soon(registry.spare_ready(DESK)) is False


async def test_asking_again_while_a_spare_session_is_open_or_on_its_way_opens_no_other():
    """An adapter that is attached to its agent a second time asks again. A second one would take the place of
    the first, which nobody would close."""
    let = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let=let)
    registry.keep_spare(DESK, made)
    await a_few_turns()

    registry.keep_spare(DESK, made)
    await a_few_turns()
    assert len(made.all) == 1 and len(openings()) == 1, "while the first is being opened"

    let.set()
    assert await soon(registry.spare_ready(DESK)) is True
    registry.keep_spare(DESK, made)
    await a_few_turns()
    assert len(made.all) == 1 and openings() == [], "and while it is open"

    await registry.close_all()
    assert made.all[0].closed == 1


async def test_each_application_and_each_tenant_has_a_spare_session_of_its_own():
    registry, made, others = SessionRegistry(), _Makes(), _Makes()
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)

    for of in (("tenant", "returns"), ("other", "order-desk")):
        session = await registry.open(conversation("one", of), others)
        assert session.environment in others.all and session.spare_for is None
        assert await registry.spare_ready(of) is False, "none is kept for it"

    assert len(made.all) == 1 and made.all[0].read == 0, "the desk's spare session was left alone"
    assert (await registry.open(conversation("one"), made)).environment is made.all[0]
    await registry.close_all()


# ── The adapter ──────────────────────────────────────────────────────────────


@pytest.fixture
async def bench():
    made = Bench()
    await made.use.attach(made.agent)
    yield made
    await made.use.aclose()


def opened(bench: Bench) -> List[Any]:
    return [environment for environment in bench.environments if environment.was_opened]


async def spare_of(bench: Bench) -> bool:
    return await bench.use.sessions.spare_ready(("", bench.use.name))


async def test_an_adapter_that_keeps_a_spare_session_opens_the_application_when_it_is_attached():
    bench = Bench(spare_session=True)
    assert opened(bench) == [], "nothing before there is an agent that conversations can come to"

    await bench.use.attach(bench.agent)

    assert await spare_of(bench) is True and len(opened(bench)) == 1
    assert bench.app.screen().code == "MENU", "signed on, and at the start"
    assert bench.screen().startswith("## The application (order-desk)\nNo session is open yet."), (
        "the conversation has none until it asks"
    )
    await bench.use.aclose()
    assert bench.app.screen().code == "SIGNON", "closing the adapter closes it"


async def test_by_default_an_adapter_opens_nothing_when_it_is_attached(bench):
    await a_few_turns()

    assert opened(bench) == [] and await spare_of(bench) is False


async def test_the_models_look_finds_the_spare_session_and_the_record_says_that_it_was_one():
    now, journal = [0.0], MemoryJournal()
    bench = Bench(spare_session=True, sessions=SessionRegistry(clock=lambda: now[0]), journal=journal)
    await bench.use.attach(bench.agent)
    await spare_of(bench)
    waiting = opened(bench)[0]
    now[0] = 40.0

    looked = await bench.call("screen_look")

    session = bench.use.sessions.get(bench.use.key("conversation-1"))
    assert looked.startswith("Shown. State: menu.") and session.environment is waiting
    run = bench.use.stepper.record(bench.use.key("conversation-1")).run
    first = journal.entries(run)[0]
    assert first.kind == "opened" and first.data["spare_for"] == 40.0, (
        "somebody who reads the record sees that the sign-on was earlier than the conversation"
    )
    assert (await bench.type("Option", "2")).startswith('Done: type on field "Option".')
    await bench.use.aclose()


async def test_a_session_that_was_opened_for_its_conversation_has_no_such_note_in_the_record(bench):
    await bench.call("screen_look")

    run = bench.use.stepper.record(bench.use.key("conversation-1")).run
    first = bench.use._journal.entries(run)[0]  # noqa: SLF001 - the record that the adapter keeps
    assert first.kind == "opened" and "spare_for" not in first.data


async def test_where_the_loop_opens_the_session_a_request_does_not_wait_for_the_application():
    """With a session that is opened when the request begins, every first request of a conversation waited
    for the application: seven to ten seconds on a real site."""
    bench = HeldBench(spare_session=True)
    await bench.use.attach(bench.agent)
    await a_few_turns()
    bench.let.set()
    await spare_of(bench)
    bench.let.clear()  # from here on, a session that is opened waits

    await asyncio.wait_for(bench.use.ready("conversation-1"), timeout=5)

    assert bench.screen().startswith("## The application now (order-desk)\nScreen: Order desk: main menu")
    assert (await bench.type("Option", "2")).startswith('Done: type on field "Option".'), (
        "the model's first call can be an action"
    )
    bench.let.set()
    await bench.use.aclose()


async def test_a_procedure_is_given_the_spare_session_too():
    from .test_adapter_procedures import procedures

    bench = Bench(spare_session=True, procedures=procedures())
    await bench.use.attach(bench.agent)
    await spare_of(bench)
    waiting = opened(bench)[0]

    reply = await bench.call("screen_run_order_status", order="1183")

    session = bench.use.sessions.get(bench.use.key("conversation-1"))
    assert "Values: status=open, total=129.00." in reply and session.environment is waiting
    kept = [entry for entry in bench.use.audit("conversation-1") if entry["kind"] == "opened"]
    assert len(kept) == 1 and kept[0]["chosen_by"] == "procedure order-status" and "spare_for" in kept[0]
    await bench.use.aclose()


async def test_the_adapter_closes_a_spare_session_that_nobody_took_and_names_no_conversation_for_it():
    now = [0.0]
    bench = Bench(spare_session=True, sessions=SessionRegistry(clock=lambda: now[0]), idle_seconds=300.0)
    await bench.use.attach(bench.agent)
    await spare_of(bench)
    now[0] = 299.0
    assert await bench.use.reap() == [] and bench.app.screen().code == "MENU", "it waited less than that"
    now[0] = 301.0

    assert await bench.use.reap() == []

    assert bench.app.screen().code == "SIGNON" and await spare_of(bench) is False
    await bench.use.aclose()


async def test_an_adapter_that_was_closed_and_is_attached_again_keeps_a_spare_session_again():
    bench = Bench(spare_session=True)
    await bench.use.attach(bench.agent)
    await spare_of(bench)
    await bench.use.aclose()
    assert await spare_of(bench) is False

    await bench.use.attach(bench.agent)

    assert await spare_of(bench) is True and len(opened(bench)) == 2
    await bench.use.aclose()


async def test_two_environments_that_share_a_registry_each_keep_their_own_spare_session():
    shared = SessionRegistry()
    desk = Bench(spare_session=True, sessions=shared)
    other = Bench(sessions=shared, name="returns")
    for bench in (desk, other):
        await bench.use.attach(bench.agent)
    await spare_of(desk)

    await other.call("screen_look")

    assert len(opened(other)) == 1 and len(opened(desk)) == 1, "the other environment opened its own"
    assert await spare_of(desk) is True and await spare_of(other) is False
    await desk.use.aclose()
    await other.use.aclose()
