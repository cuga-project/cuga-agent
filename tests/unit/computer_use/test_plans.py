"""A few actions in one go: a plan that the chooser wrote a moment ago.

The chooser has seen one screen. Every step after the first acts on a screen it
has not seen, so each step is held against the screen as it is at its turn.
These tests play the part of the model. No model and no CUGA are involved.
"""

from __future__ import annotations

import pytest

from cuga.backend.computer_use import Effect, Element, GateRules, Secret, make_observation
from cuga.backend.computer_use.stepper import (
    ACTED,
    APPROVAL_NEEDED,
    MOST_STEPS,
    OUTCOME_UNKNOWN,
    REFUSED,
    fits,
)
from cuga.backend.computer_use.testing.order_desk import OrderDesk

pytestmark = pytest.mark.unit


def typed(name, text, **more):
    return {"action": "type", "role": "field", "name": name, "text": text, **more}


def pressed(key="enter", **more):
    return {"action": "press", "key": key, **more}


TO_THE_ORDER = [
    typed("Option", "2"),
    pressed(expect="find"),
    typed("Order number", "1182"),
    pressed(expect="order"),
]
TO_THE_CONFIRMATION = [
    *TO_THE_ORDER,
    typed("Command", "C"),
    pressed(expect="confirm"),
    typed("Reason", "the customer asked"),
    typed("Confirm", "YES"),
]


async def shown(desk):
    """The chooser looks, and is shown the screen."""
    await desk.stepper.look(desk.key)
    observation, _state = desk.stepper.view(desk.key)
    return observation


async def test_a_plan_takes_its_steps_in_order_over_screens_that_the_chooser_never_saw(desk):
    await shown(desk)

    done = await desk.stepper.plan(desk.key, TO_THE_ORDER)

    assert done.outcome == ACTED and done.state == "order"
    assert done.text == (
        'Done: 4 steps. 1: type on field "Option". 2: press (find). 3: type on field "Order number". '
        "4: press (order). State: order."
    )
    assert [(a.name, a.args.get("text") or a.args.get("key")) for a in desk.sent] == [
        ("type", "2"),
        ("press", "enter"),
        ("type", "1182"),
        ("press", "enter"),
    ]
    run = desk.stepper.record(desk.key).run
    assert [e.kind for e in desk.journal.entries(run)].count("intent") == 4, "every step is in the journal"


async def test_a_plan_stops_at_a_step_whose_element_is_not_on_its_screen(desk):
    await shown(desk)
    plan = [typed("Option", "2"), pressed(), typed("Reason", "too early"), pressed()]

    stopped = await desk.stepper.plan(desk.key, plan)

    assert stopped.outcome == REFUSED and stopped.state == "find"
    assert stopped.text == (
        'Stopped at step 3 of 4, type on field "Reason": there is no field "Reason" on "Order desk: find an '
        'order". Steps 1 to 2 were taken: 1: type on field "Option". 2: press (find). State: find.'
    )
    assert len(desk.sent) == 2, "the steps after it were not taken"


async def test_a_plan_stops_when_the_screen_does_not_show_what_a_step_was_to_lead_to(desk):
    await shown(desk)
    plan = [
        typed("Option", "2"),
        pressed(),
        typed("Order number", "9999"),
        pressed(expect="order"),
        pressed("escape"),
    ]

    stopped = await desk.stepper.plan(desk.key, plan)

    assert stopped.outcome == REFUSED and stopped.state == "find"
    assert stopped.text.startswith(
        'Stopped at step 5 of 5: step 4 was to lead to "order", and the screen does not show it. Steps 1 to 4 were taken:'
    )
    assert stopped.text.endswith("State: find. Messages: No order 9999.")
    assert len(desk.sent) == 4


async def test_a_step_that_changes_something_asks_as_it_does_on_its_own_and_the_rest_waits(desk):
    await shown(desk)
    plan = [*TO_THE_CONFIRMATION, pressed(), pressed("escape")]

    asked = await desk.stepper.plan(desk.key, plan)

    assert asked.outcome == APPROVAL_NEEDED and asked.request is not None
    assert asked.text.startswith(
        "Stopped at step 9 of 10, press: it needs the user's approval. Steps 1 to 8 were taken:"
    )
    assert "Cancel order 1182 for Dana Levi?" in asked.request.summary
    assert desk.app.cancellations == [] and len(desk.sent) == 8

    taken = await desk.stepper.confirm(desk.key, asked.request.id, by="dana")

    assert taken.acted and desk.app.cancellations == [("1182", "the customer asked")]
    assert taken.state == "order" and len(desk.sent) == 9, "the step after the approved one was not taken"


async def test_an_id_holds_while_its_element_is_still_the_one_that_was_seen(desk):
    menu = await shown(desk)
    option = next(e.id for e in menu.elements if e.name == "Option")

    stopped = await desk.stepper.plan(
        desk.key,
        [
            {"action": "type", "element": option, "text": "2"},  # the screen that was shown
            pressed(),
            {"action": "type", "element": option, "text": "1182"},  # another screen by now
        ],
    )

    assert stopped.outcome == REFUSED and len(desk.sent) == 2
    assert (
        'field "Option" was ' + option + " on the screen you were shown, and this is another screen"
        in stopped.text
    )

    find = desk.stepper.view(desk.key)[0]
    number = next(e.id for e in find.elements if e.name == "Order number")
    twice = await desk.stepper.plan(
        desk.key,
        [
            {"action": "type", "element": number, "text": "1183"},
            {
                "action": "type",
                "element": number,
                "text": "1182",
            },  # the same field, though the screen holds more now
            pressed(expect="order 1182"),
        ],
    )
    assert twice.outcome == ACTED and twice.state == "order"

    order = desk.stepper.view(desk.key)[0]
    command = next(e.id for e in order.elements if e.name == "Command")
    first = order.elements[0]
    assert (first.id, first.name) == ("e1", "Order")
    wrong_place = await desk.stepper.plan(
        desk.key,
        [
            {"action": "type", "element": command, "text": "C"},
            pressed(expect="confirm"),
            {
                "action": "type",
                "element": "e1",
                "text": "at the wrong field",
            },  # e1 is "Reason" on this screen
        ],
    )
    assert (
        wrong_place.outcome == REFUSED
        and 'field "Order" was e1 on the screen you were shown' in wrong_place.text
    )
    assert desk.app.screen().fields[0].value == "", "nothing was typed into the field that stands at e1 now"


def test_an_id_does_not_hold_where_rows_came_or_went_and_others_share_its_role_and_name(desk):
    """Ids are numbered down the screen. A row added above moves every id below it by one, and an id that the
    plan took from the screen it was shown then names the next row's field of the same name, on the same page."""

    def rows(count: int):
        fields = [Element(f"e{i}", "field", "Quantity", editable=True) for i in range(1, count + 1)]
        return make_observation(
            version=count, stable=True, title="Order desk: rows", address="ROWS", elements=fields
        )

    step = {"action": "type", "element": "e1", "text": "5"}

    action, _, why = desk.stepper._planned(step, rows(3), rows(2))  # noqa: SLF001 - one step against two screens

    assert action is None and "name the element by its role and its name" in why
    assert desk.stepper._planned(step, rows(2), rows(2))[0] is not None, "where nothing came or went it holds"  # noqa: SLF001


async def test_an_id_that_the_shown_screen_never_had_is_refused(desk):
    await shown(desk)

    stopped = await desk.stepper.plan(desk.key, [{"action": "type", "element": "e99", "text": "2"}])

    assert stopped.outcome == REFUSED and desk.sent == []
    assert stopped.text.startswith(
        "Stopped at step 1 of 1, type: the screen you were shown has no element 'e99'. No step was taken."
    )


async def test_a_name_that_several_elements_share_is_not_guessed(desk):
    def screen(*elements):
        numbered = [Element(f"e{i}", *element) for i, element in enumerate(elements, start=1)]
        return make_observation(
            version=1, stable=True, title="Shop", address="shop", messages=(), body="", elements=numbered
        )

    shop = screen(("button", "Add to cart"), ("button", "Add to cart"), ("button", "Checkout"))
    click = {"action": "type", "role": "button", "name": "Add to cart", "text": "x"}

    action, words, why = desk.stepper._planned(click, shop, shop)  # noqa: SLF001 - one step against one screen
    one, _words, _why = desk.stepper._planned({**click, "name": "checkout"}, shop, shop)  # noqa: SLF001

    assert action is None and words == 'type on button "Add to cart"'
    assert why == (
        '2 elements are button "Add to cart": take that step by itself, with the id of the one you mean'
    )
    assert one is not None and one.args["element"] == "e3", (
        "a name that differs only in its capitals is found"
    )


async def test_a_step_needs_an_element_where_its_action_is_aimed_at_one(desk):
    await shown(desk)

    stopped = await desk.stepper.plan(desk.key, [{"action": "type", "text": "2"}])
    unknown = await desk.stepper.plan(desk.key, [{"action": "swipe"}])

    assert "type needs an element: its id, or its role and its name" in stopped.text
    assert "there is no action 'swipe'" in unknown.text and desk.sent == []


async def test_a_plan_has_at_least_one_step_and_at_most_ten(desk):
    await shown(desk)

    empty = await desk.stepper.plan(desk.key, [])
    long = await desk.stepper.plan(desk.key, [typed("Option", "2")] * (MOST_STEPS + 1))

    assert (empty.outcome, empty.text) == (REFUSED, "Not done: the plan has no steps.")
    assert long.text == "Not done: a plan has at most 10 steps, and this one has 11."
    assert desk.sent == []


async def test_a_plan_before_the_screen_was_looked_at_is_refused(desk):
    refused = await desk.stepper.plan(desk.key, TO_THE_ORDER)

    assert (refused.outcome, refused.text) == (REFUSED, "Not done: look at the screen first.")
    assert len(desk.sessions) == 0


async def test_a_plan_gives_the_rest_back_when_its_time_is_up(desk):
    await shown(desk)

    stopped = await desk.stepper.plan(desk.key, TO_THE_ORDER, seconds=0.0)

    assert stopped.outcome == REFUSED and len(desk.sent) == 1, "the first step is always taken"
    assert stopped.text == (
        "Stopped at step 2 of 4: there was no time left for it in this call. Plan the rest again. "
        'Step 1 was taken: 1: type on field "Option". State: menu. Messages: Signed on as clerk.'
    )


async def test_a_plan_stops_when_the_screen_has_not_settled_after_a_step(desk_factory):
    """The application is still busy with what a step began. The next step waits for another call."""
    anything_goes = GateRules(free=frozenset(Effect))
    desk = desk_factory(app=OrderDesk(busy_ticks=50), rules=anything_goes)
    await shown(desk)
    plan = [typed("Option", "3"), pressed(), typed("Customer", "Ada Stone"), typed("Item", "dock")]
    plan += [typed("Quantity", "2"), pressed(), pressed("escape")]

    stopped = await desk.stepper.plan(desk.key, plan)

    assert stopped.outcome == REFUSED and len(desk.sent) == 6, (
        "the key after the one that made it busy was not sent"
    )
    assert (
        "Stopped at step 7 of 7: the screen had not settled after the step before. Steps 1 to 6 were taken"
        in (stopped.text)
    )
    assert stopped.text.endswith("Not settled yet: look again in a moment.")


async def test_after_an_outcome_that_is_not_known_a_plan_stops_at_its_first_change_and_asks_first(desk):
    await shown(desk)
    asked = await desk.stepper.plan(desk.key, [*TO_THE_CONFIRMATION, pressed()])
    desk.opened[0].fail_after_send = RuntimeError("the line dropped")
    unknown = await desk.stepper.confirm(desk.key, asked.request.id, by="dana")
    assert unknown.outcome == OUTCOME_UNKNOWN

    await shown(desk)
    to_a_new_order = [pressed("escape"), typed("Option", "3"), pressed(expect="new")]
    filled_in = [typed("Customer", "Ada Stone"), typed("Item", "dock"), typed("Quantity", "2")]
    stopped = await desk.stepper.plan(desk.key, [*to_a_new_order, *filled_in, pressed()])

    assert stopped.outcome == APPROVAL_NEEDED and len(desk.sent) == 9 + 6, (
        "what changes nothing was still taken"
    )
    assert "Stopped at step 7 of 7, press: it needs the user's approval." in stopped.text
    assert stopped.request.summary.startswith(
        'It is not known whether press with key=enter on "Order desk: confirm" took effect. '
        "Check the application before you approve this: approving says that you have checked. "
    )
    assert len(desk.app.cancellations) == 1 and len(desk.app.orders) == 9


async def test_a_stored_secret_is_typed_by_its_name_in_a_plan_too(desk):
    await shown(desk)
    desk.app.sign_off()
    await desk.stepper.look(desk.key)
    desk.stepper.view(desk.key)

    done = await desk.stepper.plan(
        desk.key, [typed("User", "clerk"), typed("Password", Secret("password")), pressed(expect="menu")]
    )

    assert done.outcome == ACTED and done.state == "menu"
    written = str([e.data for e in desk.journal.entries(desk.stepper.record(desk.key).run)])
    assert "open-sesame" not in written and "{'secret': 'password'}" in written


@pytest.mark.parametrize(
    "expected, held",
    [
        ("order", True),  # the name of the state
        ("ORDER", True),
        ("order 1182", True),  # words of the title
        ("Dana  Levi", True),  # the value of a field, whatever its spaces
        ("cancelled", False),
        ("", True),
    ],
)
async def test_what_a_step_was_to_lead_to_is_the_name_of_a_state_or_words_on_the_screen(desk, expected, held):
    await shown(desk)
    done = await desk.stepper.plan(desk.key, TO_THE_ORDER)

    assert fits(expected, done.observation, done.state) is held


async def test_the_name_of_a_known_state_is_met_by_that_state_only(desk):
    """ "order" is a state of this application, and a word in the title of others."""
    find = make_observation(
        version=1, stable=True, title="Order desk: find an order", address="FIND", messages=(), elements=()
    )

    assert fits("order", find, "find") is True, "taken as words, the title holds them"
    assert fits("order", find, "find", desk.profile.states) is False
    assert fits("find", find, "find", desk.profile.states) is True
