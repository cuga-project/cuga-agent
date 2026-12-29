"""How many sessions of one application may be open at once.

A session is a browser page or a program: each takes memory until it is closed. Without a limit a server
opened one for every conversation that came, and closed it only after nobody had used it for a while.
Where no place is left, the session that nobody has used for the longest time is closed for the
conversation that comes, and only when every session is in use is that conversation turned away.
First the registry by itself, then an adapter over the order desk.
"""

from __future__ import annotations

import asyncio

import pytest

from cuga.backend.computer_use import SessionRegistry
from cuga.backend.computer_use.sessions import NotTriedAgain

from .test_adapter import Bench, a_few_turns
from .test_spare_session import DESK, _Makes, conversation, soon

pytestmark = pytest.mark.unit

NO_ROOM = "2 sessions with order-desk are open and in use, and no more may be open at once."
NO_ROOM_FOR_A_SECOND = "1 session with order-desk is open and in use, and no more may be open at once."


# ── The registry ─────────────────────────────────────────────────────────────


async def test_no_more_sessions_of_an_application_are_open_at_once_than_it_allows():
    registry, made = SessionRegistry(), _Makes()
    registry.at_most(DESK, 2)
    first = await registry.open(conversation("one"), made)
    await registry.open(conversation("two"), made)

    with pytest.raises(NotTriedAgain) as refused:
        await registry.open(conversation("three"), made)

    assert str(refused.value) == NO_ROOM == registry.not_tried(conversation("three"))
    assert len(made.all) == 2, "nothing was made for it, and the application was not reached"

    await registry.close(first.key)

    assert registry.not_tried(conversation("three")) == ""
    assert (await registry.open(conversation("three"), made)).environment is made.all[2]
    await registry.close_all()


async def test_a_conversation_that_has_a_session_is_not_told_that_there_is_no_room():
    registry, made = SessionRegistry(), _Makes()
    registry.at_most(DESK, 1)
    session = await registry.open(conversation("one"), made)

    assert registry.not_tried(conversation("one")) == ""
    assert await registry.open(conversation("one"), made) is session
    await registry.close_all()


async def test_a_session_that_is_being_opened_has_its_place_already():
    """Thirty conversations that come at the same moment would else each find no session open, and open one."""
    let = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let=let)
    registry.at_most(DESK, 1)
    opening = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()

    with pytest.raises(NotTriedAgain):
        await soon(registry.open(conversation("two"), made))
    assert len(made.all) == 1

    let.set()
    assert (await soon(opening)).environment is made.all[0]
    await registry.close_all()


async def test_a_place_is_free_again_when_a_session_could_not_be_opened_or_its_call_was_cancelled():
    registry = SessionRegistry()
    registry.at_most(DESK, 1)
    with pytest.raises(ConnectionRefusedError):
        await registry.open(conversation("one"), _Makes(fails=ConnectionRefusedError("nobody answers")))

    let = asyncio.Event()
    slow = asyncio.ensure_future(registry.open(conversation("two"), _Makes(let=let)))
    await a_few_turns()
    slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow

    made = _Makes()
    assert registry.not_tried(conversation("three")) == ""
    assert (await registry.open(conversation("three"), made)).environment is made.all[0]
    await registry.close_all()


async def test_another_application_and_another_tenant_have_places_of_their_own():
    registry, made = SessionRegistry(), _Makes()
    registry.at_most(DESK, 1)
    await registry.open(conversation("one"), made)

    for of in (("tenant", "returns"), ("other", "order-desk")):
        assert registry.not_tried(conversation("one", of)) == ""
        await registry.open(conversation("one", of), made)
        await registry.open(conversation("two", of), made)

    assert len(made.all) == 5
    await registry.close_all()


async def test_where_no_number_was_given_as_many_are_opened_as_are_asked_for():
    registry, made = SessionRegistry(), _Makes()

    for number in range(30):
        await registry.open(conversation(f"c{number}"), made)

    assert len(registry) == 30
    await registry.close_all()


def test_a_number_of_sessions_below_one_is_refused():
    registry = SessionRegistry()

    for wrong in (0, -3):
        with pytest.raises(ValueError, match="at least 1"):
            registry.at_most(DESK, wrong)
    registry.at_most(DESK, None)  # as many as are asked for


# ── Making room ──────────────────────────────────────────────────────────────


class _Closed:
    """What the registry tells of the sessions that it closed to make room."""

    def __init__(self) -> None:
        self.told: list = []

    def __call__(self, key, why: str) -> None:
        self.told.append((key.conversation, why))


async def test_where_no_place_is_left_the_session_unused_for_the_longest_time_is_closed_for_the_next():
    """Turned away at the limit, a conversation waited while sessions of conversations that had long ended
    stood open: each is kept for a quarter of an hour in case its conversation comes back."""
    now, closed = [0.0], _Closed()
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.at_most(DESK, 2, closed=closed)
    await registry.open(conversation("one"), made)
    now[0] = 10.0
    await registry.open(conversation("two"), made)
    now[0] = 100.0
    registry.touch(conversation("one"))  # the older session is the one that was used last
    now[0] = 140.0

    assert registry.not_tried(conversation("three")) == "", "a place can be made"
    third = await registry.open(conversation("three"), made)

    assert third.environment is made.all[2] and made.all[1].closed == 1 and made.all[0].closed == 0
    assert registry.get(conversation("two")) is None and len(registry) == 2
    assert closed.told == [
        ("two", "it was closed to make room for another conversation: nobody had used it for 130 seconds")
    ]
    await registry.close_all()


async def test_a_session_that_was_used_in_the_last_half_minute_is_not_closed_to_make_room():
    """A request may be between two of its steps: the model is asked, and its session is not in use."""
    now = [0.0]
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.at_most(DESK, 2)
    await registry.open(conversation("one"), made)
    await registry.open(conversation("two"), made)
    now[0] = 29.0

    with pytest.raises(NotTriedAgain) as refused:
        await registry.open(conversation("three"), made)
    assert str(refused.value) == NO_ROOM and len(made.all) == 2

    now[0] = 30.0
    assert (await registry.open(conversation("three"), made)).environment is made.all[2]
    await registry.close_all()


async def test_a_session_in_the_middle_of_an_action_is_not_closed_to_make_room():
    now = [0.0]
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.at_most(DESK, 2)
    await registry.open(conversation("one"), made)
    now[0] = 50.0
    await registry.open(conversation("two"), made)
    now[0] = 200.0
    assert registry.enter(conversation("one"))

    await registry.open(conversation("three"), made)

    assert made.all[0].closed == 0 and made.all[1].closed == 1, "the next one in line was closed"
    registry.leave(conversation("one"))
    await registry.close_all()


async def test_a_session_that_may_not_be_closed_is_left_and_where_none_may_the_conversation_is_turned_away():
    """A conversation that waits for its user to approve does not use its session meanwhile."""
    now, waits = [0.0], {"one"}
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.at_most(DESK, 2, may_close=lambda key: key.conversation not in waits)
    await registry.open(conversation("one"), made)
    await registry.open(conversation("two"), made)
    now[0] = 200.0

    await registry.open(conversation("three"), made)
    assert made.all[0].closed == 0 and made.all[1].closed == 1

    now[0] = 400.0
    waits.add("three")
    assert registry.not_tried(conversation("four")) == NO_ROOM
    with pytest.raises(NotTriedAgain):
        await registry.open(conversation("four"), made)
    assert len(made.all) == 3
    await registry.close_all()


async def test_room_is_made_among_the_sessions_of_the_same_application_only():
    now = [0.0]
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.at_most(DESK, 1)
    other = await registry.open(conversation("old", ("tenant", "returns")), made)
    now[0] = 10.0
    await registry.open(conversation("one"), made)
    now[0] = 500.0

    await registry.open(conversation("two"), made)

    assert registry.get(other.key) is other and made.all[0].closed == 0
    assert made.all[1].closed == 1
    await registry.close_all()


# ── With a spare session ─────────────────────────────────────────────────────


async def test_the_spare_session_has_a_place_and_no_other_is_opened_where_none_is_left():
    registry, made = SessionRegistry(), _Makes()
    registry.at_most(DESK, 2)
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)

    one = await registry.open(conversation("one"), made)
    assert await registry.spare_ready(DESK) is True and len(made.all) == 2, (
        "the second place: the next spare one"
    )
    two = await registry.open(conversation("two"), made)
    await a_few_turns()

    assert (one.environment, two.environment) == (made.all[0], made.all[1]), "both were given a spare session"
    assert await registry.spare_ready(DESK) is False and len(made.all) == 2, "there is no place for a third"
    with pytest.raises(NotTriedAgain) as refused:
        await registry.open(conversation("three"), made)
    assert str(refused.value) == NO_ROOM
    await registry.close_all()


async def test_no_session_is_closed_to_make_room_for_a_spare_session():
    now = [0.0]
    registry, made = SessionRegistry(clock=lambda: now[0]), _Makes()
    registry.at_most(DESK, 1)
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    await registry.open(conversation("one"), made)
    now[0] = 500.0

    registry.keep_spare(DESK, made)  # asked again, long after the one session was last used
    await a_few_turns()

    assert len(made.all) == 1 and made.all[0].closed == 0 and await registry.spare_ready(DESK) is False
    await registry.close_all()


async def test_a_conversation_is_given_the_spare_session_on_its_way_where_no_other_may_be_opened():
    let = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let=let)
    registry.at_most(DESK, 1)
    registry.keep_spare(DESK, made)
    await a_few_turns()

    assert registry.not_tried(conversation("one")) == "", "the one that is being opened will be its own"
    waiting = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()
    assert registry.not_tried(conversation("two")) != "", "and it is spoken for: a second finds no place"
    let.set()

    assert (await soon(waiting)).environment is made.all[0] and len(made.all) == 1
    await registry.close_all()


async def test_a_conversation_that_waited_for_a_spare_session_that_never_came_may_find_its_place_taken():
    """The spare session had a place while it was being opened. When it could not be opened the place was
    free, and another conversation took it before the one that had waited went on."""
    let = asyncio.Event()
    registry, own = SessionRegistry(), _Makes()
    registry.at_most(DESK, 2)
    await registry.open(conversation("one"), own)
    registry.keep_spare(DESK, _Makes(let=let, fails=ConnectionRefusedError("nobody answers")))
    await a_few_turns()
    waiting = asyncio.ensure_future(registry.open(conversation("two"), own))
    await a_few_turns()

    let.set()
    taking = asyncio.ensure_future(registry.open(conversation("three"), own))

    assert (await soon(taking)).environment is own.all[1]
    with pytest.raises(NotTriedAgain) as refused:
        await soon(waiting)
    assert str(refused.value) == NO_ROOM and len(registry) == 2 and len(own.all) == 2
    await registry.close_all()


async def test_the_place_of_a_spare_session_that_is_gone_is_the_conversations():
    registry, made = SessionRegistry(), _Makes()
    registry.at_most(DESK, 1)
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    made.all[0].gone = True

    session = await registry.open(conversation("one"), made)

    assert session.environment is made.all[1] and made.all[0].closed == 1
    await registry.close_all()


async def test_the_spare_session_keeps_its_place_while_a_conversation_is_given_it():
    """Its screen is read again for the conversation, and that takes a moment. In that moment it was nobody's:
    a second conversation found a place free and opened a session, and two were open where one may be."""
    let_read = asyncio.Event()
    registry, made = SessionRegistry(), _Makes(let_read=let_read)
    registry.at_most(DESK, 1)
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    taking = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()
    assert not taking.done() and registry.get(conversation("one")) is None, "its screen is being read"

    assert registry.not_tried(conversation("two")) == NO_ROOM_FOR_A_SECOND
    with pytest.raises(NotTriedAgain):
        await soon(registry.open(conversation("two"), made))
    let_read.set()

    assert (await soon(taking)).environment is made.all[0]
    assert len(made.all) == 1 and len(registry) == 1, "one session, as many as may be open"
    await registry.close_all()


async def test_the_place_is_free_again_when_the_call_that_was_given_the_spare_session_was_cancelled():
    registry, made = SessionRegistry(), _Makes(let_read=asyncio.Event())
    registry.at_most(DESK, 1)
    registry.keep_spare(DESK, made)
    await registry.spare_ready(DESK)
    taking = asyncio.ensure_future(registry.open(conversation("one"), made))
    await a_few_turns()

    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking

    assert made.all[0].closed == 1 and registry.not_tried(conversation("two")) == ""
    assert (await soon(registry.open(conversation("two"), made))).environment is made.all[1]
    await registry.close_all()


# ── The adapter ──────────────────────────────────────────────────────────────


async def look_as(bench: Bench, thread: str) -> str:
    bench.agent.hooks.thread_id = thread
    return await bench.call("screen_look")


async def test_a_conversation_that_finds_no_place_is_told_so_and_the_application_is_not_reached():
    """Told only that there is no session, a real model looked again and again until its steps ran out."""
    bench = Bench(most_sessions=2)
    await bench.use.attach(bench.agent)
    for thread in ("conversation-1", "conversation-2"):
        assert (await look_as(bench, thread)).startswith("Shown. State: menu.")
    made = len(bench.environments)

    told = await look_as(bench, "conversation-3")

    assert told == (
        f"There is no session with the application: NotTriedAgain. {NO_ROOM} "
        "Tell the user that the application cannot be used now."
    )
    assert len(bench.environments) == made and len(bench.use.sessions) == 2
    await bench.use.aclose()


async def test_where_the_loop_opens_the_session_the_model_reads_in_place_of_the_screen_that_there_is_no_place():
    bench = Bench(most_sessions=1, open_early=True)
    await bench.use.attach(bench.agent)
    await bench.use.ready("conversation-1")

    await bench.use.ready("conversation-2")

    bench.agent.hooks.thread_id = "conversation-2"
    assert bench.screen() == (
        "## The application (order-desk)\nThere is no session with the application: NotTriedAgain. "
        f"{NO_ROOM_FOR_A_SECOND} Tell the user that the application cannot be used now."
    )
    await bench.use.aclose()


async def test_a_procedure_that_finds_no_place_is_not_started_and_the_model_is_told_to_tell_the_user():
    """Told to go on, a real model did, until its steps ran out."""
    from .test_adapter_procedures import procedures

    bench = Bench(most_sessions=1, procedures=procedures())
    await bench.use.attach(bench.agent)
    await look_as(bench, "conversation-1")

    bench.agent.hooks.thread_id = "conversation-2"
    told = await bench.call("screen_run_order_status", order="1183")

    assert told == (
        "Not started: order-status: the session could not be opened: NotTriedAgain. "
        f"{NO_ROOM_FOR_A_SECOND} Nothing was sent. Tell the user that the application cannot be used now. "
        "screen_continue goes on with the procedure when it can."
    )
    assert len(bench.use.sessions) == 1
    await bench.use.aclose()


async def test_a_place_is_free_for_the_next_conversation_when_an_idle_session_was_closed():
    now = [0.0]
    bench = Bench(most_sessions=1, sessions=SessionRegistry(clock=lambda: now[0]), idle_seconds=300.0)
    await bench.use.attach(bench.agent)
    await look_as(bench, "conversation-1")
    assert (await look_as(bench, "conversation-2")).startswith("There is no session with the application")
    now[0] = 301.0

    assert await bench.use.reap() == ["conversation-1"]

    assert (await look_as(bench, "conversation-2")).startswith("Shown. State: menu.")
    await bench.use.aclose()


async def test_a_conversation_whose_session_was_closed_to_make_room_begins_anew_and_its_record_says_why():
    from cuga.backend.computer_use import MemoryJournal

    now, journal = [0.0], MemoryJournal()
    bench = Bench(most_sessions=1, sessions=SessionRegistry(clock=lambda: now[0]), journal=journal)
    await bench.use.attach(bench.agent)
    await look_as(bench, "conversation-1")
    await bench.type("Option", "1")
    await bench.press("enter")
    assert "## Earlier screens" in bench.screen()
    now[0] = 120.0

    assert (await look_as(bench, "conversation-2")).startswith("Shown. State: menu.")

    bench.agent.hooks.thread_id = "conversation-1"
    assert bench.screen() == (
        "## The application (order-desk)\nNo session is open yet. Call screen_look to open it and see the screen."
    ), "nothing of the closed session is shown, and nothing of what its screens held"
    run = bench.use.stepper.record(bench.use.key("conversation-1")).run
    assert [(e.kind, e.data) for e in journal.entries(run)][-1] == (
        "closed",
        {"why": "it was closed to make room for another conversation: nobody had used it for 120 seconds"},
    )
    now[0] = 200.0
    assert (await look_as(bench, "conversation-1")).startswith("Shown. State: menu."), "it begins anew"
    assert "## Earlier screens" not in bench.screen(), (
        "what the closed session's screens held is not shown beside the screen of another session"
    )
    await bench.use.aclose()


async def test_the_session_of_a_conversation_that_waits_for_an_approval_is_not_closed_to_make_room():
    """The user would approve, and the action that was kept aside could no longer be taken."""
    now = [0.0]
    bench = Bench(most_sessions=1, sessions=SessionRegistry(clock=lambda: now[0]))
    await bench.use.attach(bench.agent)
    asked = await bench.reach_confirm()
    assert "needs the user's approval" in asked
    now[0] = 500.0

    told = await look_as(bench, "conversation-2")

    assert told.startswith(f"There is no session with the application: NotTriedAgain. {NO_ROOM_FOR_A_SECOND}")
    assert bench.use.pending("conversation-1") is not None and len(bench.use.sessions) == 1
    await bench.use.aclose()


async def test_an_adapter_opens_twenty_sessions_at_once_where_nothing_else_was_said():
    bench = Bench()
    await bench.use.attach(bench.agent)
    for number in range(20):
        assert (await look_as(bench, f"conversation-{number}")).startswith("Shown.")

    told = await look_as(bench, "conversation-20")

    assert told.startswith(
        "There is no session with the application: NotTriedAgain. 20 sessions with order-desk"
    )
    await bench.use.aclose()


async def test_an_adapter_that_is_given_no_number_opens_as_many_as_are_asked_for():
    bench = Bench(most_sessions=None)
    await bench.use.attach(bench.agent)

    for number in range(25):
        assert (await look_as(bench, f"conversation-{number}")).startswith("Shown.")

    await bench.use.aclose()


async def test_two_environments_that_share_a_registry_each_have_their_own_number():
    shared = SessionRegistry()
    desk = Bench(sessions=shared, most_sessions=1)
    other = Bench(sessions=shared, most_sessions=2, name="returns")
    for bench in (desk, other):
        await bench.use.attach(bench.agent)
        assert (await look_as(bench, "conversation-1")).startswith("Shown.")

    assert (await look_as(desk, "conversation-2")).startswith("There is no session with the application")
    assert (await look_as(other, "conversation-2")).startswith("Shown.")
    await desk.use.aclose()
    await other.use.aclose()
