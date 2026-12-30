"""What the terminal environment knows of a row that the program writes anew by itself, as a clock does.

The rule is tried by itself first, with no terminal: which rewritings make a row such a row. Then with a
program on a real terminal: what follows for the screen, for its version and for the wait for it.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any, Callable, List, Sequence

import pytest

from cuga.backend.computer_use import Action, StaleObservation
from cuga.backend.computer_use.terminal import Grid, Layout, SignIn, TerminalEnvironment, WrittenAnew
from cuga.backend.computer_use.testing.contract import check_environment
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.order_desk_terminal import CLOCK_ROW, LAYOUT, Program, clock, draw

pytestmark = pytest.mark.unit
needs_a_terminal = pytest.mark.skipif(
    sys.platform == "win32", reason="there are no pseudo-terminals on this system"
)

ENTER = Action("press", {"key": "enter"})


# ── The rule ─────────────────────────────────────────────────────────────────


def written(rows: WrittenAnew, texts: Sequence[str], *, row: int = 5, answering: bool = False) -> List[bool]:
    """Let a row read each of ``texts`` after the other, and tell after each whether the row is known."""
    return [rows.rewritten(row, was, said, answering=answering) for was, said in zip(texts, texts[1:])]


def test_a_row_whose_numbers_keep_changing_is_known_from_the_second_time():
    times = ["Time: 12:00:05", "Time: 12:00:06", "Time: 12:00:07", "Time: 12:00:08"]

    assert written(WrittenAnew(), times) == [False, True, True]


def test_words_that_keep_changing_are_known_from_the_third_time():
    assert written(WrittenAnew(), ["Working |", "Working /", "Working -", "Working |"]) == [
        False,
        False,
        True,
    ]
    # A row that was empty is written for the first time when the words appear.
    assert written(WrittenAnew(), ["", "Working |", "Working /", "Working -"]) == [False, False, True]


def test_a_number_that_gets_shorter_is_still_only_its_numbers():
    assert written(WrittenAnew(), ["Left: 1001", "Left: 1000", "Left: 999"]) == [False, True]
    assert written(WrittenAnew(), ["Queue: 1000", "Queue: 1", "Queue: 0"]) == [False, True]


def test_a_row_that_reads_as_it_did_was_not_written_anew():
    rows = WrittenAnew()

    assert written(rows, ["Time: 3", "Time: 3", "Time: 3", "Time: 3"]) == [False, False, False]
    assert written(rows, ["Time: 3", "Time: 4", "Time: 4", "Time: 5"]) == [False, False, True]


def test_about_its_length_is_two_characters_more_or_fewer():
    assert written(WrittenAnew(), ["Working", "Working..", "Working", "Working.."]) == [False, False, True]
    assert not any(written(WrittenAnew(), ["Working", "Working...", "Working", "Working...", "Working"]))


def test_text_that_only_grows_is_still_being_written():
    assert not any(written(WrittenAnew(), ["Sav", "Savi", "Savin", "Saving", "Saving."]))
    # Digits that are typed one by one read like a number that counts.
    typed = ["Order number: 1", "Order number: 11", "Order number: 118", "Order number: 1182"]
    assert not any(written(WrittenAnew(), typed))


def test_a_number_that_gets_a_digit_more_is_still_the_row_that_is_known():
    assert written(WrittenAnew(), ["Seen: 7", "Seen: 8", "Seen: 9", "Seen: 10", "Seen: 11"]) == [
        False,
        True,
        True,
        True,
    ]


def test_text_of_another_length_is_other_words_and_the_row_is_known_no_more():
    rows = WrittenAnew()
    assert written(rows, ["Time: 1", "Time: 2", "Time: 3"])[-1] is True

    assert rows.rewritten(5, "Time: 3", "Order 1182 was cancelled", answering=False) is False
    assert rows.goes(5) is False
    # The clock that comes back has to be seen going again.
    assert written(rows, ["Order 1182 was cancelled", "Time: 4", "Time: 5", "Time: 6"]) == [
        False,
        False,
        True,
    ]


def test_a_count_that_goes_up_once_with_every_key_is_content():
    rows = WrittenAnew()
    known = []
    for count in range(1, 6):
        rows.sent()
        known.append(
            rows.rewritten(5, f"In the basket: {count}", f"In the basket: {count + 1}", answering=False)
        )

    assert known == [False] * 5


def test_a_row_that_is_known_stays_known_when_a_key_is_sent():
    rows = WrittenAnew()
    assert written(rows, ["Time: 1", "Time: 2", "Time: 3"])[-1] is True

    rows.sent()

    assert rows.goes(5) and rows.rewritten(5, "Time: 3", "Time: 4", answering=False) is True


def test_words_that_an_answer_wrote_have_to_be_written_three_times_more_by_themselves():
    rows = WrittenAnew()
    assert rows.rewritten(5, "Order desk: find", "Working |", answering=True) is False

    assert written(rows, ["Working |", "Working /", "Working -", "Working |"]) == [False, False, True]


def test_what_is_written_while_a_key_is_answered_is_the_answer():
    rows = WrittenAnew()
    totals = ["Total: 129.00", "Total: 258.00", "Total: 147.00", "Total: 378.00"]

    assert written(rows, totals, answering=True) == [False, False, False]
    assert written(rows, ["Total: 378.00", "Total: 379.00", "Total: 380.00"]) == [False, True], (
        "and what it writes by itself afterwards counts from the start"
    )


def test_a_clock_goes_on_while_a_key_is_answered_and_other_words_in_its_place_end_it():
    rows = WrittenAnew()
    assert written(rows, ["Time: 1", "Time: 2", "Time: 3"])[-1] is True

    assert rows.rewritten(5, "Time: 3", "Time: 4", answering=True) is True
    assert rows.rewritten(5, "Time: 4", "Sent: 4", answering=True) is False, "as long as the clock was"
    assert rows.goes(5) is False


def test_each_row_is_known_by_itself():
    rows = WrittenAnew()
    written(rows, ["Time: 1", "Time: 2", "Time: 3"], row=3)

    assert rows.goes(3) and not rows.goes(4)


# ── The practice program with a clock ────────────────────────────────────────


def test_the_practice_program_writes_the_time_where_it_stands_and_leaves_the_cursor_in_the_field():
    program = Program(OrderDesk(signed_on=True))
    plain, timed = Grid(), Grid()
    plain.feed(draw(program.screen(), program.current))

    timed.feed(draw(program.screen(), program.current, 7))

    assert (
        timed.text(CLOCK_ROW - 1).rstrip() == "    Time on the server: 7"
        and not plain.text(CLOCK_ROW - 1).strip()
    )
    assert (timed.row, timed.column) == (plain.row, plain.column) == (6, 10)
    timed.feed(clock(1234))
    assert timed.text(CLOCK_ROW - 1).rstrip() == "    Time on the server: 1234"
    timed.feed(clock(5))
    assert timed.text(CLOCK_ROW - 1).rstrip() == "    Time on the server: 5", (
        "a shorter time leaves nothing behind"
    )
    assert (timed.row, timed.column) == (6, 10)
    assert [timed.text(row) for row in range(8)] == [plain.text(row) for row in range(8)]


PROGRAM = [sys.executable, "-m", "cuga.backend.computer_use.testing.order_desk_terminal"]
# The desk is a module of this project, and a program is not given the variables of the process that
# starts it: where this process finds the project through a variable, the desk is given that one.
FOUND_AS_HERE = ("PYTHONPATH",)
CREDENTIALS = {"user": "clerk", "password": "open-sesame"}  # pragma: allowlist secret


def terminal(*arguments: str, **options: Any) -> TerminalEnvironment:
    settings = {"layout": LAYOUT, "credentials": CREDENTIALS.__getitem__, "sign_in": SignIn(), **options}
    return TerminalEnvironment([*PROGRAM, *arguments], variables=FOUND_AS_HERE, **settings)


def typing(observation: Any, name: str, text: str) -> Action:
    element = next(e for e in observation.elements if e.role == "field" and e.name == name)
    return Action("type", {"element": element.id, "text": text})


async def once(environment: Any, holds: Callable[[Any], Any], within: float = 5.0) -> Any:
    """Read the screen until ``holds`` is true of it, for ``within`` seconds at most."""
    until = time.monotonic() + within
    while True:
        seen = await environment.observe()
        if holds(seen) or time.monotonic() >= until:
            return seen
        await asyncio.sleep(0.02)


async def after_a_while(environment: Any, seconds: float = 0.6) -> Any:
    """The screen once the program has written its row anew many times: what the environment learns of a
    row, it knows by now."""
    await asyncio.sleep(seconds)
    return await environment.observe()


@needs_a_terminal
async def test_a_clock_that_has_gone_on_is_the_same_screen_and_an_action_chosen_before_is_taken():
    environment = terminal("--signed-on", "--clock-ms", "20")
    try:
        await environment.open()
        menu = await once(environment, lambda seen: seen.changing)
        assert menu.changing and menu.changing[0].startswith("Time on the server: ")

        await asyncio.sleep(0.3)  # the clock goes on many times
        later = await environment.observe()

        assert later.changing != menu.changing and later.body != menu.body, "it is read as it is now"
        assert (later.version, later.digest) == (menu.version, menu.digest)
        after = await environment.act(typing(menu, "Option", "2"), expected_version=menu.version)
        assert next(e.value for e in after.elements if e.name == "Option") == "2"
        assert after.version == menu.version + 1, "what was typed is another screen"
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_key_is_answered_by_the_application_and_not_by_its_clock():
    # Before, a screen whose clock never rests was waited for the whole time that a screen has to settle,
    # and was told as one that had not settled.
    environment = terminal("--signed-on", "--clock-ms", "20", settle_timeout=4.0)
    try:
        await environment.open()
        menu = await once(environment, lambda seen: seen.changing)
        typed = await environment.act(typing(menu, "Option", "2"), expected_version=menu.version)

        began = time.monotonic()
        find = await environment.act(ENTER, expected_version=typed.version)
        took = time.monotonic() - began

        assert find.address == "FIND" and find.stable
        assert took < 2.0, f"the screen is as quiet with its clock as without: {took:.2f} s"
        began = time.monotonic()
        waited = await environment.wait(timeout=4.0)
        assert waited.stable and time.monotonic() - began < 2.0
    finally:
        await environment.close()


@needs_a_terminal
async def test_the_first_reading_on_which_the_clock_is_known_is_still_the_screen_that_was_shown():
    environment = terminal("--signed-on", "--clock-ms", "150")
    try:
        shown = await environment.open()
        assert not shown.changing, "nothing was seen going yet"

        await asyncio.sleep(1.0)  # the clock goes on six times, and nobody reads the screen meanwhile
        now = await environment.observe()

        assert now.changing and now.body != shown.body
        assert (now.version, now.digest) == (shown.version, shown.digest)
    finally:
        await environment.close()


@needs_a_terminal
async def test_the_terminal_environment_keeps_the_contract_with_a_clock_on_every_screen():
    passed = await check_environment(
        lambda: terminal("--clock-ms", "20"), change=lambda seen: typing(seen, "Option", "2")
    )

    assert "observing_changes_nothing" in passed and "an_old_version_is_refused" in passed
    assert "a_change_raises_the_version" in passed and len(passed) == 8


# ── Any program ──────────────────────────────────────────────────────────────

# A program that shows the rows it is given, and writes some of them anew: one again and again, one a
# while after every key, one once after a time. In a text, {n} is the number of the time or of the key.
# With ``rest`` the row that is written again and again is left alone for that long after a key.
APPLICATION = r"""
import json, os, select, sys, time, tty

rows, tick, every, on_key, then, rest = json.loads(sys.argv[1])
out = sys.stdout


def put(row, text):
    out.write(f"\x1b7\x1b[{row + 1};1H{text}\x1b[0m\x1b[K\x1b8")
    out.flush()


tty.setraw(sys.stdin.fileno())
out.write("\x1b[2J")
for row, text in rows:
    out.write(f"\x1b[{row + 1};1H{text}\x1b[0m")
out.write("\x1b[1;1H")
out.flush()
began = time.monotonic()
count = keys = 0
due = began + every if tick else None
later = []
while True:
    now = time.monotonic()
    waits = [0.5] + ([max(0.0, due - now)] if tick else []) + [max(0.0, when - now) for when, _, _ in later]
    ready, _, _ = select.select([sys.stdin], [], [], min(waits))
    now = time.monotonic()
    if ready:
        if not os.read(sys.stdin.fileno(), 4096):
            break
        keys += 1
        later += [(now + after, row, text.format(n=keys)) for after, row, text in on_key]
        if tick and rest:
            due = max(due, now + rest)
    for one in [one for one in later if one[0] <= now]:
        later.remove(one)
        put(one[1], one[2])
    if tick and now >= due:
        count, due = count + 1, now + every
        put(tick[0], tick[1].format(n=count))
    if then and now - began >= then[0]:
        put(then[1], then[2])
        then = None
"""
HEAD = [0, "Night desk   MAIN"]


def program(
    rows: Any,
    tick: Any = None,
    every: float = 0.03,
    on_key: Any = (),
    then: Any = None,
    rest: float = 0.0,
    **options: Any,
) -> Any:
    told = json.dumps([rows, tick, every, list(on_key), then, rest])
    settings = {"layout": Layout(), "settle_timeout": 1.0, **options}
    return TerminalEnvironment([sys.executable, "-c", APPLICATION, told], **settings)


def value(observation: Any, name: str) -> str:
    return next(e.value for e in observation.elements if e.name == name)


@needs_a_terminal
async def test_a_field_whose_value_is_a_clock_is_the_same_screen():
    # By the usual layout a line as "Label: value" is a field, and a clock is such a line more often than not.
    environment = program([HEAD, [2, "Server time: 0"], [3, "Orders open: 7"]], tick=[2, "Server time: {n}"])
    try:
        await environment.open()
        seen = await after_a_while(environment)

        await asyncio.sleep(0.2)
        later = await environment.observe()

        assert (
            value(later, "Server time") != value(seen, "Server time") and value(later, "Orders open") == "7"
        )
        assert (later.version, later.digest) == (seen.version, seen.digest)
        assert later.changing == (), "told of the text only: this value stands with its field"
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_clock_in_the_title_or_in_the_message_is_the_same_screen():
    environment = program(
        [[0, "Night desk 0   MAIN"], [22, "Refreshed 0 times"]], tick=[0, "Night desk {n}   MAIN"]
    )
    counted = program([HEAD, [22, "Refreshed 0 times"]], tick=[22, "Refreshed {n} times"])
    try:
        await environment.open()
        await counted.open()
        seen, told = await after_a_while(environment), await counted.observe()

        await asyncio.sleep(0.2)
        later, said = await environment.observe(), await counted.observe()

        assert later.title != seen.title and later.address == "MAIN"
        assert (later.version, later.digest) == (seen.version, seen.digest)
        assert said.messages != told.messages and said.messages[0].startswith("Refreshed ")
        assert (said.version, said.digest) == (told.version, told.digest)
    finally:
        await environment.close()
        await counted.close()


@needs_a_terminal
async def test_a_row_that_names_the_screen_anew_is_another_screen_each_time():
    # The name of the screen is what stands at the end of the title row: an action is refused when it
    # was chosen on a screen of another name, however the name came to change.
    environment = program([[0, "Night desk   M0"], [2, "Orders open: 7"]], tick=[0, "Night desk   M{n}"])
    try:
        await environment.open()
        seen = await after_a_while(environment)

        later = await once(environment, lambda shown: shown.address != seen.address)

        assert later.address != seen.address and later.version > seen.version
        with pytest.raises(StaleObservation):
            await environment.act(ENTER, expected_version=seen.version)
    finally:
        await environment.close()


@needs_a_terminal
async def test_an_element_that_is_named_anew_is_another_screen_each_time():
    # An entry of a list is named by its first cell. An action is aimed at an element by its place and
    # is checked by its name: what stands there under another name is not what was chosen.
    environment = program([HEAD, [3, "  0 | last check"]], tick=[3, "  {n} | last check"])
    try:
        await environment.open()
        seen = await after_a_while(environment)
        name = seen.elements[0].name

        later = await once(environment, lambda shown: shown.elements[0].name != name)

        assert later.elements[0].name != name and later.elements[0].value == "last check"
        assert later.version > seen.version and later.digest != seen.digest
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_clock_in_the_status_row_is_no_part_of_the_screen_and_does_not_hold_it_up():
    environment = program([HEAD, [2, "Orders open: 7"], [23, "T 0"]], tick=[23, "T {n}"], every=0.02)
    try:
        shown = await environment.open()
        await asyncio.sleep(0.3)

        began = time.monotonic()
        waited = await environment.wait(timeout=6.0)

        assert waited.stable and time.monotonic() - began < 3.0
        assert waited.changing == () and (waited.version, waited.digest) == (shown.version, shown.digest)
    finally:
        await environment.close()


# Says how far it has come in the line where its cursor stands, as a program does that copies or loads: the
# line is written anew from its beginning, and the cursor rests at its end. Asked to, it says more in that
# line than a row holds.
COUNTS_AT_ITS_CURSOR = r"""
import os, select, sys, tty
tty.setraw(0)
said = b"\x1b[2;1Hcopied %04d" + b" and it goes on" * int(sys.argv[1])
os.write(1, b"\x1b[2J\x1b[Hcopying" + said % 0)
count = 0
while not select.select([0], [], [], 0.15)[0]:
    count += 1
    os.write(1, said % count)
"""


@needs_a_terminal
@pytest.mark.parametrize(
    "more", [0, 6], ids=["in the row of the clock", "in a row that its line runs on into"]
)
async def test_a_clock_that_the_cursor_stands_after_is_the_same_screen_as_well(more):
    # What the cursor holds is read from the line of the clock there, and goes on with it: from the first
    # reading on which the clock is known, as every row of a clock.
    counts = [sys.executable, "-c", COUNTS_AT_ITS_CURSOR, str(more)]
    environment = TerminalEnvironment(counts, layout=Layout.plain())
    try:
        shown = await environment.open()
        held = shown.elements[-1]
        assert (held.role, held.value[:7]) == ("cursor", "copied ") and not shown.changing

        await asyncio.sleep(1.0)  # the clock goes on six times, and nobody reads the screen meanwhile
        known = await environment.observe()
        later = await once(environment, lambda seen: seen.elements[-1].value != known.elements[-1].value)

        assert known.changing and known.elements[-1].value != held.value
        assert later.elements[-1].value != known.elements[-1].value
        assert (known.version, known.digest) == (shown.version, shown.digest)
        assert (later.version, later.digest) == (shown.version, shown.digest)
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_place_to_type_in_is_never_taken_for_a_clock():
    amount = "Amount: \x1b[4m{n:<6}\x1b[0m"
    # Such a screen never rests, and its first reading is waited for as long as a program has to start.
    environment = program([HEAD, [2, amount.format(n=0)]], tick=[2, amount], start_timeout=3.0)
    try:
        first = await environment.open()
        assert next(e for e in first.elements if e.name == "Amount").editable

        await asyncio.sleep(0.3)
        later = await environment.observe()

        assert value(later, "Amount") != value(first, "Amount") and later.changing == ()
        assert later.version > first.version and later.digest != first.digest
    finally:
        await environment.close()


@needs_a_terminal
async def test_an_action_is_refused_when_more_than_the_clock_changed():
    environment = program(
        [HEAD, [2, "    Now 0"], [4, "    Orders open 7"]],
        tick=[2, "    Now {n}"],
        then=[1.5, 4, "    Orders open 8"],
    )
    try:
        await environment.open()
        seen = await once(environment, lambda shown: shown.changing)
        assert "Orders open 7" in seen.body, "the clock is known before the other line changes"

        later = await once(environment, lambda shown: "Orders open 8" in shown.body)

        assert later.version == seen.version + 1 and later.digest != seen.digest
        assert len(later.changing) == 1 and later.changing[0].startswith("Now "), "the line of the clock only"
        with pytest.raises(StaleObservation):
            await environment.act(ENTER, expected_version=seen.version)
    finally:
        await environment.close()


@needs_a_terminal
async def test_an_answer_that_moves_the_clock_on_with_it_is_an_answer():
    # One piece of output holds the answer and, below it, the row of the clock: all of it is the answer.
    # A key that got no answer would be waited for as long as an application is given to react.
    with_the_clock = "    Orders open {n}\x1b[7;1H    Now 77{n}"
    environment = program(
        [HEAD, [4, "    Orders open 0"], [6, "    Now 0"]],
        tick=[6, "    Now {n}"],
        on_key=[[0.0, 4, with_the_clock]],
        react=2.0,
        settle_timeout=4.0,
    )
    try:
        await environment.open()
        seen = await once(environment, lambda shown: shown.changing)

        began = time.monotonic()
        answered = await environment.act(ENTER, expected_version=seen.version)
        took = time.monotonic() - began

        assert "Orders open 1" in answered.body and answered.version == seen.version + 1
        assert took < 1.5, f"the answer was taken for one: {took:.2f} s"
    finally:
        await environment.close()


@needs_a_terminal
async def test_an_answer_that_changes_no_row_is_an_answer_though_a_clock_goes_on():
    # A key that only moves the cursor, or one that empties an empty field, is answered with a screen that
    # reads as it did. That is an answer: a key that got none would be waited for as long as an application
    # is given to react. The clock rests around the answer here. Read in one piece of output with a tick,
    # such an answer cannot be told from the tick, and this test once measured that by chance: with a
    # clock that never rests it failed whenever the two came together.
    as_it_was = "    Orders open 7"
    environment = program(
        [HEAD, [2, "    Now 0"], [4, as_it_was]],
        tick=[2, "    Now {n}"],
        on_key=[[0.2, 4, as_it_was]],
        rest=0.5,
        react=2.0,
        settle_timeout=4.0,
    )
    try:
        await environment.open()
        seen = await once(environment, lambda shown: shown.changing)

        began = time.monotonic()
        answered = await environment.act(ENTER, expected_version=seen.version)
        took = time.monotonic() - began

        assert as_it_was.strip() in answered.body and answered.stable
        assert (answered.version, answered.digest) == (seen.version, seen.digest), "no row reads otherwise"
        assert took < 1.5, f"the answer was taken for one: {took:.2f} s"
        later = await once(environment, lambda shown: shown.changing != answered.changing)
        assert later.changing != answered.changing, "and the clock goes on after it"
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_line_that_is_written_twice_in_answer_to_a_key_is_not_taken_for_a_clock():
    environment = program(
        [HEAD, [2, "    Seen 00"]], on_key=[[0.0, 2, "    Seen {n}1"], [0.02, 2, "    Seen {n}2"]]
    )
    try:
        shown = await environment.open()
        for number in (1, 2, 3):
            before = shown.version
            shown = await environment.act(ENTER, expected_version=shown.version)
            shown = await once(environment, lambda seen: f"Seen {number}2" in seen.body, within=3.0)

            assert f"Seen {number}2" in shown.body and shown.changing == ()
            assert shown.version > before, "what a key was answered with is another screen"
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_clock_is_learned_again_after_a_key_was_answered_with_other_words_in_its_row():
    environment = program(
        [HEAD, [2, "    Now 0"]], tick=[2, "    Now {n}"], on_key=[[0.0, 2, "    One moment"]]
    )
    try:
        await environment.open()
        seen = await once(environment, lambda shown: shown.changing)

        answered = await environment.act(ENTER, expected_version=seen.version)
        again = await once(environment, lambda shown: shown.changing and shown.version > seen.version)

        assert answered.version > seen.version, "other words in the row of the clock are another screen"
        assert again.changing and again.changing[0].startswith("Now "), "and the clock is seen going again"
    finally:
        await environment.close()


@needs_a_terminal
async def test_a_count_that_moves_late_and_once_for_every_key_is_content():
    # The answer comes after the wait for it is over: it is written while no key is being answered, as
    # what a clock writes is. It comes once for a key, and that is what tells it from a clock.
    environment = program([HEAD, [2, "    Seen 0"]], on_key=[[0.6, 2, "    Seen {n}"]])
    try:
        shown = await environment.open()
        for number in (1, 2, 3):
            shown = await environment.act(ENTER, expected_version=shown.version)
            assert f"Seen {number}" not in shown.body, "the wait for the key is over before the answer"
            before = shown.version
            shown = await once(environment, lambda seen: f"Seen {number}" in seen.body, within=4.0)

            assert f"Seen {number}" in shown.body and shown.changing == ()
            assert shown.version == before + 1
    finally:
        await environment.close()
