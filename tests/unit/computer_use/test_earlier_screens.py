"""What the earlier screens of a conversation held, as the prompt keeps it.

A real model bought two things in a practice shop and was asked what it was charged. The page before the
purchase says so at its end, after the long words about each thing, and the page after the purchase does
not say it at all. The record kept the beginning of each screen and the same number of characters of every
one, so the total was not in it: the model answered with the sum of the prices, or went back and began the
purchase again to read it.
"""

from __future__ import annotations

import dataclasses
from typing import Tuple

import pytest

from cuga.backend.computer_use import Profile
from cuga.backend.computer_use.model import make_observation
from cuga.backend.computer_use.render import shared_out, shortened, what_it_held
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen, Screen, ScreenField

from .test_adapter import Bench

pytestmark = pytest.mark.unit

FOOTER = "A practice shop. Nothing is sent and nobody is charged. Terms of the shop | Privacy"
BOUGHT = (
    "QTY Description",
    "1",
    "A lamp for a desk, of brushed steel, with an arm that bends in three places and a switch in its foot. "
    "It takes one bulb of up to forty watts, which is not in the box.",
    "$15.99",
    "1",
    "A notebook of ninety-six pages, ruled, bound in cloth, with a ribbon and a pocket inside the back "
    "cover. The paper takes ink without showing it on the other side.",
    "$7.99",
)
CART = ("Your cart", *BOUGHT, FOOTER)
DETAILS = ("Checkout: who it is for", FOOTER)
OVERVIEW = (
    "Checkout: overview",
    *BOUGHT,
    "Paid with:",
    "Card ending 0000",
    "Sent by:",
    "The slow post, free of charge",
    "What it comes to",
    "Item total: $23.98",
    "Tax: $1.92",
    "Total: $25.90",
    FOOTER,
)
DONE = ("Thank you for your order!", "It is on its way.", FOOTER)
PAGES = (("CART", CART), ("DETAILS", DETAILS), ("OVERVIEW", OVERVIEW), ("DONE", DONE))
# A key only turns the page in this shop: nothing asks before it.
PROFILE = {
    "name": "shop",
    "kind": "text_screen",
    "signatures": [{"state": code.lower(), "address": code} for code, _lines in PAGES],
    "effects": [{"state": code.lower(), "action": "press", "effect": "navigate"} for code, _lines in PAGES],
}


class Shop:
    """The four pages of a purchase, one after the other at every Enter."""

    def __init__(self) -> None:
        self.pages: Tuple[Tuple[str, Tuple[str, ...]], ...] = PAGES
        self.at = 0

    def screen(self) -> Screen:
        code, lines = self.pages[self.at]
        return Screen(code=code, title="A practice shop", lines=lines)

    def type(self, field: str, text: str) -> None:
        raise KeyError(field)

    def press(self, key: str) -> None:
        self.at = min(self.at + 1, len(self.pages) - 1)

    def tick(self) -> None:
        pass

    def sign_off(self) -> None:
        pass


async def after_the_purchase(**options) -> str:
    """The record of earlier screens as the prompt has it on the page after the purchase."""
    bench = Bench(app=Shop(), profile=Profile.model_validate(PROFILE), **options)
    await bench.use.attach(bench.agent)
    await bench.use.open("conversation-1")
    for _ in range(3):
        bench.screen()
        assert "approval" not in await bench.call("screen_press", key="enter")
    earlier, _, now = bench.screen().partition("\n\n## The application now")
    assert "Thank you for your order!" in now and "$25.90" not in now, "the page now does not say the total"
    return earlier


async def test_what_a_screen_said_at_its_end_is_in_the_record():
    earlier = await after_the_purchase()

    assert "Item total: $23.98 | Tax: $1.92 | Total: $25.90" in earlier
    assert len(earlier) <= 1500 + 200, "and the record is no longer than it was"


async def test_a_screen_that_has_little_to_say_leaves_its_room_to_the_others():
    """Three screens were given a third of the room each, and the one in the middle used a fifth of its own."""
    earlier = await after_the_purchase()

    lines = earlier.splitlines()[2:]
    assert [line.split(":")[0] for line in lines] == [
        '- "A practice shop" (cart)',
        '- "A practice shop" (details)',
        '- "A practice shop" (overview)',
    ]
    assert all("more characters" not in line for line in lines), "all three are there whole"
    assert lines[2].endswith(f"Total: $25.90 | {FOOTER}")


async def test_with_less_room_a_screen_keeps_its_beginning_and_its_end_and_says_what_is_gone():
    earlier = await after_the_purchase(remember=700)

    lines = earlier.splitlines()[2:]
    assert len(lines) == 2, "the oldest screen went, as it did before"
    overview = lines[-1]
    assert overview.startswith(
        '- "A practice shop" (overview): Checkout: overview | QTY Description | 1 | A lamp'
    )
    assert overview.endswith(f"Item total: $23.98 | Tax: $1.92 | Total: $25.90 | {FOOTER}")
    assert " more characters ...] " in overview, "and the model is told that something stood between them"
    assert sum(len(line) + 1 for line in lines) <= 700


class Counter:
    """One page with a clock on it, which goes on at every key, and a second page behind it."""

    def __init__(self) -> None:
        self.keys = 0
        self.note = ""
        self.left = False

    def screen(self) -> Screen:
        if self.left:
            return Screen(code="DONE", title="A practice shop", lines=DONE)
        return Screen(
            code="CART",
            title="A practice shop",
            fields=(ScreenField("Note", self.note, editable=True),),
            lines=("Your cart", f"Time: 10:00:{self.keys:02d}", "Total: $25.90"),
        )

    def type(self, field: str, text: str) -> None:
        self.keys += 1
        self.note = text

    def press(self, key: str) -> None:
        self.left = True

    def tick(self) -> None:
        pass

    def sign_off(self) -> None:
        pass


class TellsItsClock(InMemoryTextScreen):
    """Says which of its lines the application writes anew by itself, as the environments of real
    applications do."""

    def _snapshot(self):
        seen = super()._snapshot()
        clock = tuple(line for line in seen.body.splitlines() if line.startswith("Time: "))
        return dataclasses.replace(seen, changing=clock)


class WithAClock(Bench):
    def make(self) -> InMemoryTextScreen:
        return TellsItsClock(self.app, credentials={}.__getitem__, settle_timeout=0.2, poll=0.05)


async def test_a_screen_with_a_clock_on_it_is_not_an_earlier_screen_of_itself():
    """It was: every reading of it said another time, and each of them was kept as one more screen. The
    record filled with the same page, and the pages before it went out of it."""
    bench = WithAClock(app=Counter(), profile=Profile.model_validate(PROFILE))
    await bench.use.attach(bench.agent)
    await bench.use.open("conversation-1")

    for text in ("a", "b", "c"):
        await bench.type("Note", text)
        assert "Time: 10:00:" in bench.screen()
        assert "## Earlier screens" not in bench.screen(), "the page with the clock is the screen now"

    await bench.press("enter")

    earlier = bench.screen().partition("\n\n## The application now")[0].splitlines()[2:]
    assert earlier == ['- "A practice shop" (cart): Your cart | Time: 10:00:03 | Total: $25.90'], (
        "it is there once, as it was read last"
    )


async def test_a_screen_that_was_left_twice_is_in_the_record_once():
    bench = Bench()
    await bench.use.attach(bench.agent)
    await bench.use.open("conversation-1")
    for _ in range(3):
        await bench.type("Option", "1")
        await bench.press("enter")
        assert "Page 1 of 3" in bench.screen()
        await bench.press("escape")

    await bench.type("Option", "1")
    await bench.press("enter")

    earlier = bench.screen().partition("\n\n## The application now")[0].splitlines()[2:]
    assert earlier == [
        '- "Order desk: main menu" (menu): Signed on as clerk',
        '- "Order desk: main menu" (menu): ',  # the menu as it is come back to, three times: it says no more
    ], "and the list, which was left three times too, is the screen now"


def test_a_long_text_is_kept_by_its_beginning_and_its_end():
    text = "The first words. " + "x" * 900 + " The last words."

    short = shortened(text, 200)

    assert len(short) <= 200
    assert short.startswith("The first words. xxx") and short.endswith("xxx The last words.")
    assert "[... " in short and " more characters ...]" in short
    gone = int(short.split("[... ")[1].split(" ")[0])
    assert gone == len(text) - len(short.split(" [... ")[0]) - len(short.split(" ...] ")[1])
    beginning, end = short.split(" [... ")[0], short.split(" ...] ")[1]
    assert len(end) < len(beginning) <= 2 * len(end) + 2, "the beginning has two thirds of the room"
    assert shortened(text, len(text)) == text, "what fits is not touched"
    assert shortened(text, 60) == text[:60], "in a room for little more than the count there is no count"
    assert shortened("short", 3) == "sho"


def test_the_record_of_one_screen_is_whole():
    """It is cut where it is shown, by the room there is: two screens that differ only far down are two."""
    observation = make_observation(
        version=1,
        stable=True,
        title="A practice shop",
        address="app://overview",
        elements=[],
        body="\n".join(OVERVIEW),
    )

    line = what_it_held(observation, state="overview")

    assert line.startswith('"A practice shop" (overview): Checkout: overview | QTY Description')
    assert line.endswith(f"Item total: $23.98 | Tax: $1.92 | Total: $25.90 | {FOOTER}")


def test_what_fits_into_the_room_is_shown_as_it_is():
    assert shared_out(["a" * 100, "b" * 100], 1500) == ["a" * 100, "b" * 100]
    assert shared_out([], 1500) == []


def test_what_the_short_screens_leave_over_goes_to_the_newest_that_is_longer():
    oldest, short, newest = shared_out(["a" * 900, "b" * 100, "c" * 900], 1500)

    assert short == "b" * 100
    assert 495 <= len(oldest) <= 500 and " more characters ...] " in oldest, (
        "the least that a screen is given"
    )
    assert 885 <= len(newest) <= 891, (
        "and all that was left over: 1,500 less 500, 100 and three for each line"
    )
    assert len(oldest) + len(short) + len(newest) + 9 <= 1500


def test_the_oldest_screens_go_when_not_every_one_can_have_its_least():
    """As before: two long screens were shown of four. Now the room that was left unused is theirs."""
    older, newest = shared_out(["a" * 900, "b" * 900, "c" * 900, "d" * 900], 1500)

    assert newest == "d" * 900, "the screen that was left last is whole"
    assert older.startswith("ccc") and 585 <= len(older) <= 594


@pytest.mark.parametrize("room", [0, 300, 502])
def test_a_room_that_is_smaller_than_the_least_of_one_screen_holds_none(room):
    assert shared_out(["a" * 900], room) == []
    assert shared_out(["a" * 100], room) == (["a" * 100] if room >= 103 else [])
