"""One action at a time, chosen by somebody else.

These tests play the part of the model: they look, pick an element from what
they were shown, and act. No model and no CUGA are involved.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from cuga.backend.computer_use import (
    Effect,
    Element,
    FileJournal,
    GateRules,
    Profile,
    Secret,
    make_observation,
)
from cuga.backend.computer_use.stepper import (
    ACTED,
    APPROVAL_NEEDED,
    BLOCKED,
    BUSY,
    CUT_SHORT,
    LOOKED,
    OUTCOME_UNKNOWN,
    REFUSED,
    SESSION_LOST,
    STALE,
    Stepper,
    signature,
    steps_id,
    what_changed,
)
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk

pytestmark = pytest.mark.unit


def field(observation, name):
    return next(e.id for e in observation.elements if e.role == "field" and e.name == name)


class Player:
    """Does what a model would: looks at the newest screen, then takes one action on it."""

    def __init__(self, desk) -> None:
        self.desk, self.steps, self.key = desk, desk.stepper, desk.key

    def screen(self):
        observation, _state = self.steps.view(self.key)
        return observation

    async def type(self, name, text):
        return await self.steps.act(self.key, "type", {"element": field(self.screen(), name), "text": text})

    async def press(self, key):
        self.screen()
        return await self.steps.act(self.key, "press", {"key": key})

    async def reach_confirm(self, order="1182", reason="the customer asked"):
        await self.steps.look(self.key)
        for name, text, key in (
            ("Option", "2", "enter"),
            ("Order number", order, "enter"),
            ("Command", "C", "enter"),
        ):
            assert (await self.type(name, text)).acted
            assert (await self.press(key)).acted
        assert (await self.type("Reason", reason)).acted
        assert (await self.type("Confirm", "YES")).acted

    def entries(self, kind):
        run = self.steps.record(self.key).run
        return [e for e in self.desk.journal.entries(run) if e.kind == kind]


@pytest.fixture
def player(desk):
    return Player(desk)


# ── Seeing ───────────────────────────────────────────────────────────────────


async def test_a_session_can_be_opened_before_anything_is_chosen(player, desk):
    """For a host that knows the task needs the application: the first screen is there when the chooser is
    first asked, and the first choice can be an action."""
    await player.steps.open(desk.key)

    observation, state = player.steps.view(desk.key)
    assert state == "menu" and len(desk.opened) == 1
    assert (await player.steps.look(desk.key)).text.startswith("Already shown."), (
        "it was shown when it was opened"
    )
    assert (await player.type("Option", "2")).acted, "an action can be taken with no look before it"

    await player.steps.open(desk.key)
    assert len(desk.opened) == 1 and len(player.entries("opened")) == 1, (
        "a session that is open is not opened again, and is noted as opened once"
    )


async def test_looking_opens_the_session_and_shows_the_screen(player, desk):
    assert player.steps.view(desk.key) is None and len(desk.sessions) == 0

    looked = await player.steps.look(desk.key)

    assert looked.outcome == LOOKED and looked.state == "menu"
    assert looked.text == "Shown. State: menu. Messages: Signed on as clerk."
    assert len(desk.opened) == 1 and looked.observation.address == "MENU"
    observation, state = player.steps.view(desk.key)
    assert (observation.version, state) == (looked.observation.version, "menu")


async def test_looking_again_at_the_same_screen_says_that_nothing_changed(player, desk):
    first = await player.steps.look(desk.key)

    again = await player.steps.look(desk.key)
    desk.app.announce("Maintenance at 18:00")
    after_a_change = await player.steps.look(desk.key)

    assert first.changed and not again.changed and after_a_change.changed
    assert again.text == "Already shown. State: menu. Messages: Signed on as clerk."
    assert after_a_change.text == "Shown. State: menu. Messages: Maintenance at 18:00."


async def test_an_action_before_looking_is_refused(player, desk):
    result = await player.steps.act(desk.key, "press", {"key": "enter"})

    assert result.outcome == REFUSED and result.text == "Not done: look at the screen first."
    assert desk.opened == [] and desk.sent == []


async def test_a_busy_application_can_be_given_time(desk_factory):
    desk = desk_factory(
        app=OrderDesk(busy_ticks=6)
    )  # longer than the environment waits, shorter than two waits
    player = Player(desk)
    await player.steps.look(desk.key)
    for name, text, key in (
        ("Option", "3", "enter"),
        ("Customer", "Ada Stone", None),
        ("Item", "dock", None),
    ):
        await player.type(name, text)
        if key:
            await player.press(key)
    await player.type("Quantity", "2")
    desk.gate.rules = GateRules(free=frozenset(Effect))  # nothing asks in this test

    busy = await player.press("enter")
    assert busy.acted and busy.observation.stable is False
    assert (
        busy.text
        == "Done: press. State: new_order. Messages: Working. Not settled yet: look again in a moment."
    )

    waited = await player.steps.look(desk.key, wait=1.0)
    assert waited.observation.stable and waited.text == "Shown. State: order. Messages: Order 1189 created."


# ── Acting ───────────────────────────────────────────────────────────────────


async def test_typing_and_pressing_move_through_the_application(player, desk):
    await player.steps.look(desk.key)

    typed = await player.type("Option", "2")
    pressed = await player.press("enter")

    assert (typed.outcome, typed.effect) == (ACTED, Effect.READ)
    assert typed.text == 'Done: type on field "Option". State: menu. Messages: Signed on as clerk.'
    assert (pressed.outcome, pressed.effect, pressed.state) == (ACTED, Effect.NAVIGATE, "find")
    assert pressed.text == "Done: press. State: find."
    assert [a.name for a in desk.sent] == ["type", "press"]
    assert [e.data["rule"] for e in player.entries("intent")] == ["free", "free"]
    assert player.steps.record(desk.key).actions == 2


async def test_a_reply_repeats_a_message_that_still_stands_on_the_screen(player, desk):
    """On purpose. Leaving out what the model has already been told makes the line shorter, and a real model
    then looked at the screen again far more often: 18 extra model calls in 11 runs against 4 in 14."""
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    await player.press("enter")
    await player.type("Order number", "9999")

    missing = await player.press("enter")
    typed = await player.type("Order number", "1183")

    assert missing.text == "Done: press. State: find. Messages: No order 9999."
    assert typed.text == 'Done: type on field "Order number". State: find. Messages: No order 9999.'


async def test_an_action_that_leaves_the_screen_as_it_was_says_so(player, desk):
    await player.steps.look(desk.key)

    first = await player.type("Option", "2")
    second = await player.type("Option", "2")

    assert first.text == 'Done: type on field "Option". State: menu. Messages: Signed on as clerk.'
    assert second.acted and second.text == (
        'Done: type on field "Option". The screen did not change. State: menu. Messages: Signed on as clerk.'
    )


async def test_a_key_that_turns_a_page_says_what_the_screen_now_shows(player, desk):
    """Every page of a list is the same state. With nothing in the line about the new page, a real model
    took the key to have done nothing, and turned pages back and forth until its step limit."""
    await player.steps.look(desk.key)
    await player.type("Option", "1")

    arrived = await player.press("enter")
    second = await player.press("page_down")
    third = await player.press("page_down")
    no_further = await player.press("page_down")

    assert arrived.text == "Done: press. State: orders.", "a new state says it by its name"
    assert second.text == 'Done: press. The screen now says: "Page 2 of 3". State: orders.'
    assert third.text == 'Done: press. The screen now says: "Page 3 of 3". State: orders.'
    assert no_further.text == "Done: press. State: orders. Messages: This is the last page.", (
        "a new message says it too"
    )


def test_what_changed_is_said_only_where_the_rest_of_the_line_does_not_say_it():
    def screen(**changes):
        content = {
            "title": "Orders",
            "address": "ORDERS",
            "messages": (),
            "body": "Open orders\nSorted by number",
            "elements": [Element("e1", "row", "1180", "Noa Peretz"), Element("e2", "field", "Filter", "")],
        }
        return make_observation(version=1, stable=True, **{**content, **changes})

    before = screen()
    field = before.elements[1]
    other_rows = screen(
        elements=[Element("e1", "row", "1184", "Sam Rivera"), Element("e2", "field", "Filter", "")]
    )
    typed = screen(
        elements=[Element("e1", "row", "1180", "Noa Peretz"), Element("e2", "field", "Filter", "open")]
    )

    assert what_changed(before, screen(), None, same_state=True) == "The screen did not change. "
    assert (
        what_changed(before, other_rows, None, same_state=True) == 'Changed: [e1] row "1180" is now "1184". '
    )
    assert what_changed(before, other_rows, None, same_state=False) == "", "the new state's name says it"
    assert what_changed(before, typed, field, same_state=True) == "", "only the field that was typed into"
    assert (
        what_changed(before, typed, None, same_state=True) == 'Changed: [e2] field "Filter" is now "open". '
    )
    assert what_changed(before, screen(body="Open orders\nSorted by date"), None, same_state=True) == (
        "The screen changed. "
    ), "only text below the first line changed: nothing short can be said"
    assert what_changed(before, screen(messages=("Saved",)), None, same_state=True) == "", (
        "the message says it"
    )
    assert what_changed(before, screen(body="Closed orders"), None, same_state=True) == (
        'The screen now says: "Closed orders". '
    )
    long = what_changed(before, screen(body="x" * 200), None, same_state=True)
    assert long == f'The screen now says: "{"x" * 77}...". '
    other = what_changed(
        before, screen(title="All search results", body="379 matches"), None, same_state=True
    )
    assert other == 'The screen is now "All search results". ', (
        "a profile may know a whole site as one state: then the name of the state does not say that the page is another"
    )


def test_what_changed_names_a_few_of_the_elements_that_differ():
    """A real model that was told only "the screen changed" looked at the screen again after every action."""

    def screen(*elements):
        numbered = [Element(f"e{i}", *element) for i, element in enumerate(elements, start=1)]
        return make_observation(
            version=1,
            stable=True,
            title="Shop",
            address="shop",
            messages=(),
            body="Products",
            elements=numbered,
        )

    cart, add, more = ("button", "Cart, empty"), ("button", "Add to cart"), ("link", "Backpack")
    before = screen(cart, add, more)
    added = screen(("button", "Cart, 1 item"), ("button", "Remove"), more)
    longer = screen(cart, add, more, ("button", "Checkout"), ("row", "Backpack", "29.99"))
    shorter = screen(cart)
    many = screen(*(("row", f"{n}", "new") for n in range(8)))

    assert what_changed(before, added, before.elements[1], same_state=True) == (
        'Changed: [e1] button "Cart, empty" is now "Cart, 1 item"; [e2] button "Add to cart" is now "Remove". '
    ), (
        "each with the id it has now: a real model that saw the button it had clicked under a new name doubted its screen"
    )
    assert what_changed(before, longer, None, same_state=True) == (
        'Changed: new: [e4] button "Checkout"; new: [e5] row "Backpack". '
    )
    assert what_changed(before, shorter, None, same_state=True) == (
        'Changed: gone: button "Add to cart"; gone: link "Backpack". '
    )
    assert what_changed(before, many, None, same_state=True) == (
        'Changed: new: [e1] row "0"; new: [e2] row "1"; new: [e3] row "2", and 8 more. '
    ), "three are named and the rest are counted"


async def test_a_long_message_is_cut_in_the_reply_and_whole_on_the_screen(player, desk):
    await player.steps.look(desk.key)
    desk.app.announce("The night run failed. " + "Call the operator. " * 30)

    looked = await player.steps.look(desk.key)

    assert looked.text.startswith("Shown. State: menu. Messages: The night run failed. Call the operator.")
    said = looked.text.removeprefix("Shown. State: menu. Messages: ")
    assert said.endswith("...") and 290 <= len(said) <= 300
    assert len(looked.observation.messages[0]) > 500


@pytest.mark.parametrize(
    "name, args, said",
    [
        ("swipe", {}, "Not done: there is no action 'swipe'."),
        ("press", {}, "Not done: press needs key."),
        (
            "type",
            {"element": "e99", "text": "2"},
            "Not done: the screen you were shown has no element 'e99'.",
        ),
        ("press", {"key": "f13"}, "Not done: unknown key 'f13'."),
    ],
)
async def test_an_action_that_does_not_fit_is_refused_and_sends_nothing(player, desk, name, args, said):
    await player.steps.look(desk.key)
    player.screen()

    result = await player.steps.act(desk.key, name, args)

    assert (result.outcome, result.text) == (REFUSED, said)
    assert desk.sent == []


async def test_an_empty_text_is_a_value_and_clears_the_field(player, desk):
    await player.steps.look(desk.key)
    await player.type("Option", "2")

    cleared = await player.type("Option", "")

    assert cleared.acted
    assert next(e.value for e in cleared.observation.elements if e.name == "Option") == ""


async def test_an_action_is_checked_against_the_screen_that_was_shown(player, desk):
    await player.steps.look(desk.key)
    shown = player.screen()
    desk.app.announce("Maintenance at 18:00")

    late = await player.steps.act(desk.key, "type", {"element": field(shown, "Option"), "text": "2"})

    assert late.outcome == STALE and desk.sent == []
    assert late.text == (
        "Not done: the screen changed before the action could be taken. Nothing was sent. "
        "The screen as it is now is shown."
    )
    assert player.screen().messages == ("Maintenance at 18:00",), "the next look at the screen is the new one"
    assert (await player.type("Option", "2")).acted


async def test_a_second_action_without_seeing_the_new_screen_is_refused(player, desk):
    await player.steps.look(desk.key)
    seen = player.screen()
    first = await player.steps.act(desk.key, "type", {"element": field(seen, "Option"), "text": "2"})

    blind = await player.steps.act(desk.key, "press", {"key": "enter"})

    assert first.acted and blind.outcome == STALE
    assert [a.name for a in desk.sent] == ["type"]


# ── An approval is needed ────────────────────────────────────────────────────


async def test_an_action_that_changes_data_is_kept_aside_until_a_person_agrees(player, desk):
    await player.reach_confirm()

    asked = await player.press("enter")

    assert asked.outcome == APPROVAL_NEEDED and asked.effect is Effect.DESTRUCTIVE
    request = asked.request
    assert request.summary == (
        'On "Order desk: confirm" (confirm): press with key=enter. '
        "The screen says: Cancel order 1182 for Dana Levi? "
        "Filled in: Reason=the customer asked, Confirm=YES. "
        "It may change data in a way that is hard to undo."
    )
    assert asked.text == f"Not done: this needs the user's approval. Request {request.id}: {request.summary}"
    assert (request.scope, request.state, request.effects) == ("action", "confirm", ("destructive",))
    assert request.action == {"name": "press", "args": {"key": "enter"}}
    assert player.steps.pending(desk.key) == request
    assert desk.app.cancellations == [] and len(desk.sent) == 8


async def test_confirming_takes_exactly_the_action_that_was_kept_aside(player, desk):
    await player.reach_confirm()
    asked = await player.press("enter")

    done = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert done.acted and done.state == "order"
    assert done.text == "Done: press. State: order. Messages: Order 1182 cancelled. Refund 147.00."
    assert desk.app.cancellations == [("1182", "the customer asked")]
    intent = player.entries("intent")[-1]
    assert (intent.data["rule"], intent.data["changes"], intent.data["effect"]) == (
        "action_grant",
        True,
        "destructive",
    )
    assert [e.data["by"] for e in player.entries("approved")] == ["dana"]
    record = player.steps.record(desk.key)
    assert record.grants == [] and record.pending is None, "the approval is used up"


async def test_an_approval_cannot_be_used_twice(player, desk):
    await player.reach_confirm()
    asked = await player.press("enter")
    await player.steps.confirm(desk.key, asked.request.id, by="dana")

    again = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert (
        again.outcome == REFUSED
        and again.text == f"Not done: no request {asked.request.id} is waiting for approval."
    )
    assert len(desk.app.cancellations) == 1


async def test_confirming_an_unknown_request_does_nothing(player, desk):
    await player.reach_confirm()
    asked = await player.press("enter")

    wrong = await player.steps.confirm(desk.key, "not-the-one", by="dana")

    assert wrong.outcome == REFUSED and desk.app.cancellations == []
    assert player.steps.pending(desk.key) == asked.request, "the real request still waits"


async def test_an_approval_is_void_when_the_screen_changed_since_it_was_asked(player, desk):
    """The chooser has looked again and seen the change. The approval was for the screen before it."""
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.app.announce("Order 1182 was changed by another user")
    await player.steps.look(desk.key)

    again = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert again.outcome == APPROVAL_NEEDED and again.request.id != asked.request.id
    assert again.request.observation_digest != asked.request.observation_digest
    assert desk.app.cancellations == []
    assert player.steps.record(desk.key).grants == [], "the approval for the old screen is dropped"

    assert (await player.steps.confirm(desk.key, again.request.id, by="dana")).acted


async def test_an_approved_action_is_not_sent_to_a_screen_nobody_has_seen(player, desk):
    """The screen changed and the chooser has not seen it yet. The application refuses the old version."""
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.app.announce("Order 1182 was changed by another user")

    late = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert late.outcome == STALE and desk.app.cancellations == []
    assert player.steps.record(desk.key).grants == [], "the approval is used up, not kept for another screen"

    asked_again = await player.press("enter")
    assert asked_again.outcome == APPROVAL_NEEDED and asked_again.request.id != asked.request.id


async def test_a_denied_request_cannot_be_confirmed(player, desk):
    await player.reach_confirm()
    asked = await player.press("enter")

    assert player.steps.deny(desk.key, asked.request.id, by="dana") is True
    assert player.steps.deny(desk.key, asked.request.id, by="dana") is False

    refused = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert refused.outcome == REFUSED and desk.app.cancellations == []
    assert [e.data["by"] for e in player.entries("denied")] == ["dana"]


async def test_a_newer_request_replaces_the_one_before_it(desk_factory):
    desk = desk_factory(rules=GateRules(free=frozenset({Effect.READ})))  # here even moving asks
    player = Player(desk)
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    first = await player.press("enter")
    second = await player.press("escape")

    assert first.request.summary == (
        'On "Order desk: main menu" (menu): press with key=enter. Filled in: Option=2. It may move between screens.'
    )
    old = await player.steps.confirm(desk.key, first.request.id, by="dana")

    assert old.outcome == REFUSED and desk.app.screen().code == "MENU"
    assert player.steps.pending(desk.key) == second.request
    assert list(player.steps._kept_aside) == [second.request.id], "the replaced action is not kept"  # noqa: SLF001


async def test_the_summary_names_the_target_and_the_values(desk_factory):
    profile = {
        **desk_data.PROFILE,
        "effects": [*desk_data.PROFILE["effects"], {"state": "menu", "action": "type", "effect": "write"}],
    }
    desk = desk_factory(profile=Profile.model_validate(profile))
    player = Player(desk)
    await player.steps.look(desk.key)

    asked = await player.type("Option", "2")

    assert asked.request.summary == (
        'On "Order desk: main menu" (menu): type on "Option" with text=2. It may change data.'
    )
    assert asked.request.target == "Option"


async def test_a_restart_forgets_the_action_that_was_kept_aside(desk_factory, tmp_path):
    desk = desk_factory(journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")

    restarted = Stepper(
        sessions=desk.sessions,
        journal=FileJournal(tmp_path),
        gate=desk.gate,
        profile=desk.profile,
        environment=desk.make,
    )
    assert restarted.pending(desk.key).id == asked.request.id, "the request itself is on disk"

    void = await restarted.confirm(desk.key, asked.request.id, by="dana")

    assert void.outcome == REFUSED
    assert void.text == "Not done: the request is no longer valid. Decide again from the screen."
    assert desk.app.cancellations == [] and restarted.pending(desk.key) is None


# ── The gate says no ─────────────────────────────────────────────────────────


async def test_a_blocked_action_is_not_offered_for_approval(desk_factory):
    desk = desk_factory(rules=GateRules(read_only=True))
    player = Player(desk)
    await player.reach_confirm()

    blocked = await player.press("enter")

    assert blocked.outcome == BLOCKED
    assert blocked.text == "Not done and not allowed: this run is read-only. Do not try it again."
    assert player.steps.pending(desk.key) is None and desk.app.cancellations == []


async def test_in_a_state_nobody_recognises_even_a_key_asks(desk_factory):
    known = [s for s in desk_data.PROFILE["signatures"] if s["state"] != "find"]
    rules = [e for e in desk_data.PROFILE["effects"] if e["state"] != "find"]
    desk = desk_factory(
        profile=Profile.model_validate({**desk_data.PROFILE, "signatures": known, "effects": rules}),
        procedures=[],  # the order desk's procedures need the state that this profile leaves out
    )
    player = Player(desk)
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    arrived = await player.press("enter")
    assert arrived.text == 'Done: press. State: not recognised, at "Order desk: find an order".'

    typed = await player.type("Order number", "1182")
    asked = await player.press("enter")

    assert typed.acted, "typing changes nothing, also where the state is unknown"
    # Enter is the key that cancels on the confirmation: on a screen nobody recognises it counts as that.
    assert asked.outcome == APPROVAL_NEEDED and asked.effect is Effect.DESTRUCTIVE
    assert asked.request.summary == (
        'On "Order desk: find an order" (a state that is not recognised): press with key=enter. '
        "Filled in: Order number=1182. It may change data in a way that is hard to undo."
    )


async def test_in_a_state_nobody_recognises_what_may_be_of_a_forbidden_class_is_not_offered_for_approval(
    desk_factory,
):
    """By this profile Enter leaves the application on the list of orders, and destroys on the
    confirmation. On a screen that is not recognised it is given the class that is harder to undo, and
    leaving is what is forbidden here: the person was asked about a change, and could agree to it."""
    known = [s for s in desk_data.PROFILE["signatures"] if s["state"] != "find"]
    rules = [e for e in desk_data.PROFILE["effects"] if e["state"] != "find"]
    leaves = {"state": "orders", "action": "press", "where": {"key": "enter"}, "effect": "leave"}
    desk = desk_factory(
        rules=GateRules(forbidden=frozenset({Effect.LEAVE})),
        profile=Profile.model_validate(
            {**desk_data.PROFILE, "signatures": known, "effects": [leaves, *rules]}
        ),
        procedures=[],  # the order desk's procedures need the state that this profile leaves out
    )
    player = Player(desk)
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    assert (await player.press("enter")).state is None, "the menu is known, and Enter only moves there"
    await player.type("Order number", "1182")
    sent = len(desk.sent)

    blocked = await player.press("enter")

    assert blocked.outcome == BLOCKED and blocked.effect is Effect.DESTRUCTIVE
    assert blocked.text == (
        "Not done and not allowed: actions of class leave are forbidden here. Do not try it again."
    )
    assert player.steps.pending(desk.key) is None and len(desk.sent) == sent


# ── Something went wrong ─────────────────────────────────────────────────────


CHECK_FIRST = "Check the application before you approve this: approving says that you have checked."
CANCELLING = 'it is not known whether press with key=enter on "Order desk: confirm" took effect'
# What the model is told after what is not known: a real model that looked at the application afterwards
# told the user that a change had failed while it was still being made.
NOT_SETTLED = (
    "The application may still be doing it, so what it shows after this does not settle it. Tell the user that "
    "it is not known, and that they should check the application. Do not say that it failed or that it was "
    "done. Before the next action that changes something, the user is asked to check it."
)


def told_first(what: str) -> str:
    """How a request begins while ``what`` is not known."""
    return f"{what[:1].upper()}{what[1:]}. {CHECK_FIRST} "


async def fill_in_a_new_order(player) -> None:
    """From the menu, go to the form for a new order and fill it in. Entering it is left to the test."""
    await player.type("Option", "3")
    await player.press("enter")
    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "1")):
        await player.type(name, text)


async def test_after_an_unknown_outcome_the_next_change_asks_and_says_first_what_is_not_known(player, desk):
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")

    unknown = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert unknown.outcome == OUTCOME_UNKNOWN
    assert (
        unknown.text == f"It is not known whether the action took effect. It was not repeated. {NOT_SETTLED}"
    )
    assert player.steps.record(desk.key).status == "outcome_unknown"
    assert player.steps.record(desk.key).reason == CANCELLING
    assert [e.kind for e in desk.journal.entries(player.steps.record(desk.key).run)][-2:] == [
        "intent",
        "unknown",
    ]

    # Reading on is possible: the application shows what happened.
    assert player.screen().messages == ("Order 1182 cancelled. Refund 147.00",)
    assert (await player.press("escape")).acted

    # The next change is not refused: it waits for a person, who is told first what is not known.
    await fill_in_a_new_order(player)
    held = await player.press("enter")

    assert held.outcome == APPROVAL_NEEDED and len(desk.app.orders) == 9
    assert held.request.summary.startswith(told_first(CANCELLING) + 'On "Order desk: new order"')
    assert held.request.settles == CANCELLING
    assert player.steps.record(desk.key).status == "outcome_unknown", "asking settles nothing"

    entered = await player.steps.confirm(desk.key, held.request.id, by="dana")

    assert entered.acted and len(desk.app.orders) == 10
    assert player.steps.record(desk.key).status == "running"
    settled = player.entries("settled")[-1].data
    assert settled["by"] == "dana" and held.request.id in settled["note"]
    assert player.steps.settle(desk.key, by="dana") is False, "nothing is left to settle"


async def test_while_an_outcome_is_not_known_saying_no_changes_nothing_and_settles_nothing(player, desk):
    await player.steps.look(desk.key)
    player.steps.mark_unknown(desk.key, "it is not known whether step confirm of cancel-order took effect")
    await fill_in_a_new_order(player)
    held = await player.press("enter")
    assert held.outcome == APPROVAL_NEEDED

    assert player.steps.deny(desk.key, held.request.id, by="dana") is True

    assert player.steps.record(desk.key).status == "outcome_unknown" and len(desk.app.orders) == 9
    again = await player.press("enter")
    assert again.outcome == APPROVAL_NEEDED and again.request.summary.startswith(
        told_first("it is not known whether step confirm of cancel-order took effect")
    )


async def test_an_approval_given_before_an_outcome_became_unknown_takes_nothing_and_asks_again(player, desk):
    """The person agreed without knowing what is not known now: that approval is not the one to act on."""
    await player.reach_confirm()
    asked = await player.press("enter")
    player.steps.mark_unknown(desk.key, "it is not known whether step submit of new-order took effect")

    again = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert again.outcome == APPROVAL_NEEDED and desk.app.cancellations == []
    assert again.request.id != asked.request.id
    assert again.request.summary.startswith(
        told_first("it is not known whether step submit of new-order took effect")
    )
    assert player.steps.record(desk.key).status == "outcome_unknown", "the person who agreed was not told"


async def test_a_request_saved_by_an_older_version_loads_and_settles_nothing(player, desk):
    """A request kept in the journal before requests said what is not known has no such key."""
    await player.reach_confirm()
    asked = await player.press("enter")
    record = player.steps.record(desk.key)
    del record.pending["settles"]
    desk.journal.save(record)
    player.steps.mark_unknown(desk.key, "it is not known whether step submit of new-order took effect")

    assert player.steps.pending(desk.key).settles == ""
    again = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert again.outcome == APPROVAL_NEEDED and desk.app.cancellations == []
    assert player.steps.record(desk.key).status == "outcome_unknown"


async def test_while_an_outcome_is_not_known_what_is_forbidden_stays_forbidden(desk_factory):
    desk = desk_factory(rules=GateRules(forbidden=frozenset({Effect.DESTRUCTIVE})))
    player = Player(desk)
    await player.steps.look(desk.key)
    player.steps.mark_unknown(desk.key, "it is not known whether step submit of new-order took effect")
    await player.reach_confirm()

    blocked = await player.press("enter")

    assert blocked.outcome == BLOCKED and player.steps.pending(desk.key) is None
    assert desk.app.cancellations == []


async def test_a_step_that_changes_nothing_and_was_cut_short_says_so(player, desk):
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    desk.opened[0].fail_after_send = TimeoutError("no answer")

    cut = await player.press("enter")

    assert cut.outcome == CUT_SHORT
    assert (
        cut.text
        == "The action was cut short and may not have been taken. Look at the screen before deciding."
    )
    assert player.entries("unknown")[-1].data["said"] == "TimeoutError: no answer"
    assert player.steps.record(desk.key).status == "running"
    assert player.screen().address == "FIND", "the screen shows that it did happen"


async def test_a_session_lost_before_a_change_settled_leaves_its_outcome_unknown(desk_factory):
    """The model's cancellation reached the application, which was still working on it when the session
    ended. Nobody saw what became of it, so the next change is asked for as after any unknown outcome."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    working = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert working.acted and working.observation.stable is False
    desk.opened[0].drop()

    lost = await player.steps.look(desk.key, wait=1.0)

    assert lost.outcome == SESSION_LOST
    assert lost.text == (
        "There is no session with the application: SessionClosed. It is not known whether press with "
        f'key=enter on "Order desk: confirm" took effect. It was not repeated. {NOT_SETTLED}'
    )
    assert player.steps.record(desk.key).status == "outcome_unknown"
    assert player.steps.record(desk.key).reason == CANCELLING
    (unknown,) = player.entries("unknown")
    assert unknown.data["why"] == "the session was lost before the screen settled after the action"

    for _ in range(30):
        desk.app.tick()
    assert desk.app.cancellations == [("1182", "the customer asked")], "it was made"
    assert (await player.steps.look(desk.key)).outcome == LOOKED, "a new session is opened"
    assert (await player.press("escape")).acted
    await fill_in_a_new_order(player)
    held = await player.press("enter")
    assert held.outcome == APPROVAL_NEEDED and held.request.settles == CANCELLING


@pytest.mark.parametrize("settled", ["at once", "when looked at again"])
async def test_a_change_seen_to_settle_is_known_whatever_happens_to_the_session_later(desk_factory, settled):
    desk = desk_factory(app=OrderDesk(busy_ticks=6 if settled == "when looked at again" else 0))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    taken = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    if settled == "when looked at again":
        assert taken.observation.stable is False
        assert (await player.steps.look(desk.key, wait=1.0)).observation.stable
    else:
        assert taken.observation.stable
    desk.opened[0].drop()

    lost = await player.steps.look(desk.key)

    assert (
        lost.outcome == SESSION_LOST
        and lost.text == "There is no session with the application: SessionClosed."
    )
    assert player.steps.record(desk.key).status != "outcome_unknown"


async def test_a_session_lost_after_a_step_that_changes_nothing_leaves_nothing_unknown(desk_factory):
    desk = desk_factory()
    player = Player(desk)
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    pressed = desk.app.press

    def press_and_stay_busy(key: str) -> None:
        pressed(key)
        desk.app._busy = 30  # noqa: SLF001 - the application is busy with something of its own

    desk.app.press = press_and_stay_busy
    moved = await player.press("enter")
    assert moved.acted and moved.observation.stable is False
    desk.opened[0].drop()

    lost = await player.steps.look(desk.key, wait=1.0)

    assert lost.text == "There is no session with the application: SessionClosed."
    assert player.steps.record(desk.key).status != "outcome_unknown"


@pytest.mark.parametrize("closed_by", ["the host", "a refused action"])
async def test_a_change_never_seen_to_settle_is_not_known_however_its_session_ends(desk_factory, closed_by):
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    await player.steps.confirm(desk.key, asked.request.id, by="dana")

    if closed_by == "the host":
        player.steps.forget(desk.key)
    else:
        desk.opened[0].drop()
        lost = await player.press("escape")
        assert lost.outcome == SESSION_LOST and "It is not known whether press with key=enter" in lost.text

    assert player.steps.record(desk.key).status == "outcome_unknown"


async def test_a_host_that_opens_a_new_session_leaves_a_change_that_never_settled_unknown(desk_factory):
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    await player.steps.confirm(desk.key, asked.request.id, by="dana")
    desk.sessions.forget(desk.key)

    await player.steps.open(desk.key)

    assert len(desk.opened) == 2 and player.steps.record(desk.key).status == "outcome_unknown"


async def test_a_change_that_never_settled_is_not_known_when_a_new_session_is_opened(desk_factory):
    """The session ended where nobody here saw it end: the next look opens a new one, which holds none of
    what the change did. The look says so."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    await player.steps.confirm(desk.key, asked.request.id, by="dana")
    desk.sessions.forget(desk.key)  # as a procedure's run does when it finds the session gone

    looked = await player.steps.look(desk.key)

    assert looked.outcome == LOOKED and len(desk.opened) == 2
    assert looked.text.endswith(
        'It is not known whether press with key=enter on "Order desk: confirm" took effect. It was not '
        f"repeated. {NOT_SETTLED}"
    )
    assert player.steps.record(desk.key).status == "outcome_unknown"


async def test_a_change_that_never_settled_is_not_known_when_the_screen_cannot_be_read_again(desk_factory):
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    await player.steps.confirm(desk.key, asked.request.id, by="dana")
    player.screen()
    for _ in range(30):
        desk.app.tick()  # the application finishes, and nobody looks
    environment = desk.opened[0]
    environment.observe = environment.wait = None  # the screen can no longer be read

    stale = await player.steps.act(desk.key, "press", {"key": "escape"})

    assert stale.outcome == "stale" and len(desk.sessions) == 0
    assert player.steps.record(desk.key).status == "outcome_unknown"


async def test_a_lost_session_is_said_and_looking_opens_a_new_one(player, desk):
    await player.steps.look(desk.key)
    player.screen()
    desk.opened[0].drop()

    lost = await player.steps.act(desk.key, "press", {"key": "enter"})

    assert lost.outcome == SESSION_LOST and desk.sent == []
    assert lost.text == (
        "Not done: the session with the application was lost. Nothing was sent. Look to open a new one."
    )
    assert len(desk.sessions) == 0 and player.steps.view(desk.key) is None

    assert (await player.steps.look(desk.key)).outcome == LOOKED and len(desk.opened) == 2


def test_the_messages_of_a_screen_end_the_line_with_one_full_stop_whether_or_not_they_have_their_own():
    """A screen's own message seldom ends with a full stop, and one that an environment words is a
    sentence. The line that names them was closed with a full stop either way, and so with two."""
    from cuga.backend.computer_use.stepper import where_it_stands

    def screen(*messages):
        return make_observation(
            version=1, stable=True, title="Desk", address="DESK", elements=[], messages=messages
        )

    assert (
        where_it_stands(screen("Signed on as clerk"), "menu") == "State: menu. Messages: Signed on as clerk."
    )
    assert where_it_stands(screen("The program has ended."), "menu") == (
        "State: menu. Messages: The program has ended."
    )
    assert where_it_stands(screen("Saved", "Go on?"), None) == (
        'State: not recognised, at "Desk". Messages: Saved | Go on?'
    )
    assert where_it_stands(screen(), "menu") == "State: menu."


def ends_with(environment, said: str = "The application has ended."):
    """From now on the application ends its session with the first action it takes, as a program on a
    terminal does when it is left: the action is taken, and the screen after it is the last one."""
    act = environment.act

    async def act_and_end(action, *, expected_version):
        after = await act(action, expected_version=expected_version)
        environment.drop()
        return replace(after, stable=True, ended=True, elements=(), messages=(said,))

    environment.act = act_and_end


async def test_an_application_that_ended_its_session_was_not_lost_and_its_last_screen_stays_shown(
    player, desk
):
    """Leaving a program ends its session, and that is what was asked for. The action is done, nothing of
    it is unknown, and its last screen is what the conversation shows until something is chosen on it."""
    await player.steps.look(desk.key)
    ends_with(desk.opened[0])

    left = await player.type("Option", "2")

    assert left.acted and left.observation.ended and left.observation.stable
    assert left.text == (
        'Done: type on field "Option". State: not recognised, at "Order desk: main menu". '
        "Messages: The application has ended."
    )
    shown, _state = player.steps.view(desk.key)
    assert shown.ended and len(desk.sessions) == 1 and len(desk.opened) == 1, "no new session by itself"
    assert player.steps.record(desk.key).status != "outcome_unknown"
    assert [e.data["stable"] for e in player.entries("observed")] == [True]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("press", {"key": "enter"}),
        ("type", {"element": "e1", "text": "3"}),  # an element of the screen before: the last one has none
        ("type", {"text": "3"}),
    ],
)
async def test_an_action_on_the_last_screen_of_an_ended_session_sends_nothing_and_gets_a_new_session(
    player, desk, name, args
):
    """Whatever is chosen on a screen that nothing can be sent to, the answer is the same one: why, and
    that a new session is to be had. It is not held against the screen first, which has nothing to act on."""
    await player.steps.look(desk.key)
    ends_with(desk.opened[0])
    await player.type("Option", "2")
    player.screen()

    more = await player.steps.act(desk.key, name, args)

    assert more.outcome == SESSION_LOST and len(desk.sent) == 1
    assert more.text == (
        "Not done: the application has ended its session, so nothing was sent. Look to open a new one."
    )
    assert len(desk.sessions) == 0 and player.steps.view(desk.key) is None
    assert player.entries("refused")[-1].data["why"] == "ended"
    assert player.steps.record(desk.key).status != "outcome_unknown"

    assert (await player.steps.look(desk.key)).outcome == LOOKED and len(desk.opened) == 2


async def test_a_session_that_its_application_ended_unseen_is_told_as_ended_by_the_action_that_finds_it(
    player, desk
):
    """Nobody was reading when the application ended the session, so there is no last screen to show. It
    was not lost all the same, and whoever chose the action is told what did happen."""
    from cuga.backend.computer_use import SessionEnded

    await player.steps.look(desk.key)
    player.screen()

    async def ended(action, *, expected_version):
        raise SessionEnded("the program has ended")

    desk.opened[0].act = ended
    found = await player.steps.act(desk.key, "press", {"key": "enter"})

    assert found.outcome == SESSION_LOST and found.text == (
        "Not done: the application has ended its session, so nothing was sent. Look to open a new one."
    )
    assert player.entries("refused")[-1].data["why"] == "ended" and len(desk.sessions) == 0


async def test_a_plan_stops_where_a_step_ended_the_session_and_says_so(player, desk):
    await player.steps.look(desk.key)
    ends_with(desk.opened[0])
    option = {"action": "type", "role": "field", "name": "Option", "text": "2"}
    # The step after it names a field: it is not looked for on a screen that takes nothing.
    number = {"action": "type", "role": "field", "name": "Order number", "text": "1182"}

    planned = await player.steps.plan(desk.key, [option, number])

    assert planned.outcome == SESSION_LOST and len(desk.sent) == 1
    assert planned.text == (
        "Stopped at step 2 of 2: the application has ended its session, so nothing was sent. Look to open "
        'a new one. Step 1 was taken: 1: type on field "Option". State: not recognised, at "Order desk: main '
        'menu". Messages: The application has ended.'
    )
    assert len(desk.sessions) == 0


async def test_a_session_that_cannot_be_opened_is_said(desk_factory, caplog):
    desk = desk_factory(app=OrderDesk(users={"clerk": "changed-yesterday"}))

    with caplog.at_level("WARNING", logger="cuga.computer_use"):
        result = await desk.stepper.look(desk.key)

    assert result.outcome == SESSION_LOST
    assert result.text == (
        "There is no session with the application: SignOnRefused. The sign-on was refused just now and is not "
        "tried again for 600 seconds: every try counts against the account. Tell the user that the "
        "application cannot be used now."
    )
    assert [record.getMessage() for record in caplog.records] == [
        "order-desk: the screen could not be read: SignOnRefused: the sign-on was refused"
    ], "the chooser is told the kind of failure, and the log what the environment said"

    desk.clock.advance(20)
    with caplog.at_level("WARNING", logger="cuga.computer_use"):
        again = await desk.stepper.look(desk.key)

    assert again.text == (
        "There is no session with the application: NotTriedAgain. The sign-on was refused 20 seconds ago and is "
        "not tried again for another 580 seconds: every try counts against the account. Tell the user that "
        "the application cannot be used now."
    )
    assert len(desk.opened) == 1, "the application was reached once, however often it is asked for"
    assert len(caplog.records) == 1, "and the log has the failure once"


async def test_a_screen_that_can_no_longer_be_read_is_on_record_with_what_the_environment_said(player, desk):
    await player.steps.look(desk.key)
    desk.opened[0].drop()

    result = await player.steps.look(desk.key)

    assert result.outcome == SESSION_LOST
    (failed,) = player.entries("failed")
    assert (failed.data["what"], failed.data["said"]) == ("look", "SessionClosed: the session is not open")


async def test_of_what_an_environment_raised_only_the_first_line_is_kept(desk, player, caplog):
    """A library may list below its message what it was doing, what it was typing included."""
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    desk.opened[0].fail_after_send = RuntimeError('the browser stopped\nCall log:\n  - fill("open-sesame")')

    with caplog.at_level("WARNING", logger="cuga.computer_use"):
        cut = await player.press("enter")

    assert player.entries("unknown")[-1].data["said"] == "RuntimeError: the browser stopped"
    assert [record.getMessage() for record in caplog.records] == [
        "order-desk: the action failed: RuntimeError: the browser stopped"
    ]
    assert "browser" not in cut.text, "and the chooser is told the kind of failure only"


async def test_what_an_environment_raised_is_kept_no_longer_than_a_line_of_a_log(desk, player):
    await player.steps.look(desk.key)
    await player.type("Option", "2")
    desk.opened[0].fail_after_send = RuntimeError("the browser stopped answering " + "x" * 400)

    await player.press("enter")

    said = player.entries("unknown")[-1].data["said"]
    assert said.startswith("RuntimeError: the browser stopped answering xxx") and said.endswith("x...")
    assert len(said) == 200


async def test_a_cancelled_call_during_a_changing_action_leaves_the_outcome_unknown(player, desk):
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert player.steps.record(desk.key).status == "outcome_unknown"
    assert not desk.sessions.in_use(desk.key), "the conversation is free again"


async def test_one_action_at_a_time_per_conversation(desk_factory):
    desk = desk_factory(app=OrderDesk(busy_ticks=1))
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(seconds: float) -> None:
        reached.set()
        await release.wait()

    original = desk.make

    def make_slow():
        environment = original()
        environment._sleep = held  # noqa: SLF001 - the test holds the environment inside its wait
        return environment

    desk.make = make_slow
    desk.gate.rules = GateRules(free=frozenset(Effect))
    player = Player(desk)
    await player.reach_confirm()
    running = asyncio.create_task(player.press("enter"))
    await reached.wait()

    sent = len(desk.sent)

    refused = [
        await asyncio.wait_for(desk.stepper.look(desk.key), 1.0),
        await asyncio.wait_for(desk.stepper.act(desk.key, "press", {"key": "escape"}), 1.0),
        await asyncio.wait_for(desk.stepper.confirm(desk.key, "any-request", by="dana"), 1.0),
    ]

    for busy in refused:
        assert busy.outcome == BUSY
        assert busy.text == "Not done: another action of this conversation is still in progress."
    release.set()
    assert (await running).acted
    assert len(desk.sent) == sent, "none of the three reached the application"
    assert not desk.sessions.in_use(desk.key), "and the conversation is free again"


async def test_two_conversations_do_not_see_each_other(desk_factory):
    first = desk_factory()
    second = desk_factory(conversation="conversation-2", journal=first.journal, app=OrderDesk())
    second.stepper = first.stepper

    await first.stepper.look(first.key)
    assert first.stepper.view(second.key) is None

    assert steps_id(first.key) != steps_id(second.key)


# ── What is written down ─────────────────────────────────────────────────────


def watching(journal, desk):
    """Records every entry as it is written: its kind, whether it was forced to disk, and how many actions
    had reached the application by then."""
    written = []
    append = journal.append

    def watched(run, kind, *, at, step=None, durable=False, **data):
        written.append((kind, durable, len(desk.sent)))
        return append(run, kind, at=at, step=step, durable=durable, **data)

    journal.append = watched
    return written


async def test_a_changing_action_is_stored_safely_before_it_is_sent_and_after(desk_factory, tmp_path):
    journal = FileJournal(tmp_path)
    desk = desk_factory(journal=journal)
    player = Player(desk)
    written = watching(journal, desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    sent = len(desk.sent)

    assert (await player.steps.confirm(desk.key, asked.request.id, by="dana")).acted

    intents = [w for w in written if w[0] == "intent"]
    observed = [w for w in written if w[0] == "observed"]
    assert intents[-1] == ("intent", True, sent), "forced to disk while the action was still unsent"
    assert observed[-1] == ("observed", True, sent + 1), "and so is its outcome"
    assert [w[1] for w in intents].count(True) == 1, "actions that change no data do not pay for it"
    assert [w[1] for w in observed].count(True) == 1


async def test_an_unknown_outcome_is_stored_safely_and_outlives_a_restart(desk_factory, tmp_path):
    journal = FileJournal(tmp_path)
    desk = desk_factory(journal=journal)
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    written = watching(journal, desk)

    unknown = await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert unknown.outcome == OUTCOME_UNKNOWN
    assert ("unknown", True) in [w[:2] for w in written]
    restarted = Stepper(
        sessions=desk.sessions,
        journal=FileJournal(tmp_path),
        gate=desk.gate,
        profile=desk.profile,
        environment=desk.make,
    )
    assert restarted.record(desk.key).status == "outcome_unknown"


class _ProcessDied(BaseException):
    """Stands for the process being killed: nothing gets to handle it."""


def losing_the_save_after_an_unknown_outcome(journal, failure: BaseException) -> None:
    """The save that follows the entry of an unknown outcome raises ``failure``, once: the entry is
    written, and the record that every later call reads is not."""
    append, save = journal.append, journal.save
    last = []

    def appended(run, kind, *, at, step=None, durable=False, **data):
        last[:] = [kind]
        return append(run, kind, at=at, step=step, durable=durable, **data)

    def saved(record):
        if last == ["unknown"]:
            last.clear()
            raise failure
        save(record)

    journal.append, journal.save = appended, saved


NOT_KNOWN_OF_SOME_CHANGE = "it is not known whether an action that changes data took effect"


async def test_an_unknown_outcome_whose_record_could_not_be_saved_is_still_said_before_the_next_change(
    player, desk
):
    """The save fails as a full disk makes it fail, and the process lives on. The conversation's record
    said that nothing is unknown, and the next change asked with no word of the cancellation."""
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    losing_the_save_after_an_unknown_outcome(desk.journal, OSError("no space left on device"))

    with pytest.raises(OSError):
        await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert player.steps.unknown(desk.key) and desk.app.cancellations == [("1182", "the customer asked")]
    await player.steps.look(desk.key)  # the screen was not read again: the failure came before that
    assert (await player.press("escape")).acted
    await fill_in_a_new_order(player)
    held = await player.press("enter")
    assert held.outcome == APPROVAL_NEEDED and len(desk.app.orders) == 9
    assert held.request.summary.startswith(
        told_first(NOT_KNOWN_OF_SOME_CHANGE) + 'On "Order desk: new order"'
    )
    assert held.request.settles == NOT_KNOWN_OF_SOME_CHANGE


async def test_an_unknown_outcome_that_was_written_down_and_not_saved_is_found_after_a_restart(
    desk_factory, tmp_path
):
    """The process was killed between the entry and the save. The entry closed the intent, so nothing
    in the journal was left open for the next process to find, and the record said nothing."""
    journal = FileJournal(tmp_path)
    desk = desk_factory(journal=journal)
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    losing_the_save_after_an_unknown_outcome(journal, _ProcessDied())
    with pytest.raises(_ProcessDied):
        await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert FileJournal(tmp_path).load(steps_id(desk.key)).status == "running"

    def restarted() -> Stepper:
        return Stepper(
            sessions=desk.sessions,
            journal=FileJournal(tmp_path),
            gate=desk.gate,
            profile=desk.profile,
            environment=desk.make,
        )

    after = restarted()
    assert after.unknown(desk.key) and after.unsettled(desk.key) == NOT_KNOWN_OF_SOME_CHANGE
    assert after.settle(desk.key, by="dana", note="order 1182 shows as cancelled") is True
    assert restarted().unknown(desk.key) is False, "what a person settled does not come back"


def failing_once(journal, name: str, failure: BaseException, *, kind: str = "") -> None:
    """The journal's ``name``, ``append`` or ``save``, raises ``failure`` the next time it is called, for
    an entry of ``kind`` when one is named, and works again after that."""
    real, left = getattr(journal, name), [failure]

    def call(*args, **more):
        if left and (not kind or args[1] == kind):
            raise left.pop()
        return real(*args, **more)

    setattr(journal, name, call)


async def test_a_look_back_that_could_not_save_what_it_found_looks_again_at_the_next_call(
    desk_factory, tmp_path
):
    """The next process finds the entry of the unknown outcome and cannot save the record. The note that
    the conversation was looked at stayed, so every later call read a record that said nothing."""
    desk = desk_factory(journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    losing_the_save_after_an_unknown_outcome(desk.journal, _ProcessDied())
    with pytest.raises(_ProcessDied):
        await player.steps.confirm(desk.key, asked.request.id, by="dana")

    after = desk_factory(journal=FileJournal(tmp_path))
    failing_once(after.journal, "save", OSError("no space left on device"))
    with pytest.raises(OSError):
        after.stepper.unknown(after.key)

    assert after.stepper.unknown(after.key)
    assert after.stepper.unsettled(after.key) == NOT_KNOWN_OF_SOME_CHANGE


async def test_an_unknown_outcome_that_could_not_be_written_down_is_found_at_the_next_call(player, desk):
    """The entry itself cannot be written. The intent before it is in the journal and still open, and
    the note that the conversation was looked at kept the next call from finding it."""
    await player.reach_confirm()
    asked = await player.press("enter")
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    failing_once(desk.journal, "append", OSError("no space left on device"), kind="unknown")

    with pytest.raises(OSError):
        await player.steps.confirm(desk.key, asked.request.id, by="dana")

    assert desk.app.cancellations == [("1182", "the customer asked")]
    assert player.steps.unknown(desk.key)
    assert player.steps.unsettled(desk.key) == NOT_KNOWN_OF_SOME_CHANGE


async def test_a_change_that_never_settled_is_not_known_after_a_restart(desk_factory, tmp_path):
    """The process ended while the application was still working on the cancellation. That its screen had
    not settled was kept in memory alone, so the next process knew of nothing that is not known."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30), journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    working = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert working.acted and working.observation.stable is False

    after = desk_factory(journal=FileJournal(tmp_path))

    assert after.stepper.unknown(after.key)
    assert after.stepper.unsettled(after.key) == NOT_KNOWN_OF_SOME_CHANGE
    (unknown,) = [
        e for e in after.journal.entries(after.stepper.record(after.key).run) if e.kind == "unknown"
    ]
    assert unknown.data["why"] == "the process stopped before the screen settled after the action"
    assert after.stepper.settle(after.key, by="dana", note="order 1182 shows as cancelled") is True
    again = desk_factory(journal=FileJournal(tmp_path))
    assert again.stepper.unknown(again.key) is False, "what a person settled does not come back"


async def test_a_change_that_never_settled_is_not_known_when_the_process_ends_in_a_later_action(
    desk_factory, tmp_path
):
    """The process ended in the middle of an action that changes nothing, taken while the cancellation
    before it had not settled. The open intent of that action was all that the next process read."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30), journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    working = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert working.acted and working.observation.stable is False
    # The intent is written before an action is sent, and the process ends before its outcome is.
    run = player.steps.record(desk.key).run
    desk.journal.append(run, "intent", at=desk.clock(), step="a-key-that-moves", changes=False)

    after = desk_factory(journal=FileJournal(tmp_path))

    assert after.stepper.unknown(after.key)
    assert after.stepper.unsettled(after.key) == NOT_KNOWN_OF_SOME_CHANGE
    said = [
        (e.step, e.data["why"], e.data["changes"]) for e in after.journal.entries(run) if e.kind == "unknown"
    ]
    assert [(why, changes) for _, why, changes in said] == [
        ("the process stopped during the action", False),
        ("the process stopped before the screen settled after the action", True),
    ]
    assert said[0][0] == "a-key-that-moves" and said[1][0] != "a-key-that-moves"


async def test_a_change_that_was_seen_to_settle_is_known_after_a_restart(desk_factory, tmp_path):
    """The model looked again and saw the cancellation made. The process that comes after has to know
    that as well, or it would ask a person to check what was seen."""
    desk = desk_factory(app=OrderDesk(busy_ticks=6), journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    taken = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert taken.observation.stable is False
    assert (await player.steps.look(desk.key, wait=1.0)).observation.stable

    after = desk_factory(journal=FileJournal(tmp_path))

    assert after.stepper.unknown(after.key) is False


async def test_a_change_that_has_not_settled_yet_is_not_called_unknown_while_its_session_lives(
    desk_factory, tmp_path
):
    """A look back that is made again in the same process, after a save that failed, reads the journal
    while the session is open and the screen may still settle. Nothing is unknown then."""
    desk = desk_factory(app=OrderDesk(busy_ticks=6), journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm()
    asked = await player.press("enter")
    taken = await player.steps.confirm(desk.key, asked.request.id, by="dana")
    assert taken.observation.stable is False
    player.steps._looked_back.discard(desk.key)  # noqa: SLF001 - as a save that failed leaves it

    assert player.steps.unknown(desk.key) is False
    assert (await player.steps.look(desk.key, wait=1.0)).observation.stable
    assert player.steps.unknown(desk.key) is False


async def test_a_secret_is_typed_by_name_and_written_down_by_name(desk_factory, tmp_path):
    desk = desk_factory(journal=FileJournal(tmp_path))
    player = Player(desk)
    await player.reach_confirm(reason="to be replaced")
    shown = player.screen()

    typed = await desk.stepper.act(
        desk.key, "type", {"element": field(shown, "Reason"), "text": Secret("note")}
    )

    assert typed.acted
    assert desk.app._input["Reason"] == "a-reason-nobody-may-log"  # noqa: SLF001 - the application got the value
    written = "".join(path.read_text() for path in tmp_path.iterdir())
    by_name = json.dumps({"secret": "note"})  # pragma: allowlist secret
    assert "a-reason-nobody-may-log" not in written and by_name in written


def test_the_signature_of_an_action_depends_on_its_arguments():
    from cuga.backend.computer_use import Action

    enter, escape = Action("press", {"key": "enter"}), Action("press", {"key": "escape"})

    assert signature(enter) == signature(Action("press", {"key": "enter"})) != signature(escape)
    assert signature(Action("type", {"text": Secret("pin")})) != signature(
        Action("type", {"text": Secret("pan")})
    )
