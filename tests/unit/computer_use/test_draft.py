"""A procedure drafted from a run that was taken one action at a time.

The run is taken here the way a model takes it: look, pick an element, act, and
have a person approve what changes something. The draft is then run by code on
another order, which is the point of drafting one.
"""

from __future__ import annotations

import re

import pytest

from cuga.backend.computer_use import Entry, Procedure, Profile
from cuga.backend.computer_use.draft import _drafted_state, draft_procedure
from cuga.backend.computer_use.executor import Status
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk

pytestmark = pytest.mark.unit

TYPED = [
    ("Option", "2"),
    "enter",
    ("Order number", "1182"),
    "enter",
    ("Command", "C"),
    "enter",
    ("Reason", "the customer asked"),
    ("Confirm", "YES"),
    "enter",
]
PARAMETERS = {"order": "1182", "reason": "the customer asked"}


async def walk(desk, steps=TYPED):
    """Take these actions one at a time, as a model would, and approve whatever asks. Returns the journal's entries."""
    await desk.stepper.look(desk.key)
    for step in steps:
        screen, _state = desk.stepper.view(desk.key)
        if isinstance(step, str):
            result = await desk.stepper.act(desk.key, "press", {"key": step})
        else:
            name, text = step
            field = next(e.id for e in screen.elements if e.role == "field" and e.name == name)
            result = await desk.stepper.act(desk.key, "type", {"element": field, "text": text})
        if result.request is not None:
            result = await desk.stepper.confirm(desk.key, result.request.id, by="dana")
        assert result.acted, result.text
    return desk.journal.entries(desk.stepper.record(desk.key).run)


def typed(number, state, name, text):
    slug = name.lower().replace(" ", "-")
    target = {"role": "field", "name": name}
    return {
        "id": f"{number}-type-{slug}",
        "expect": state,
        "action": {"name": "type", "target": target, "args": {"text": text}},
    }


def enter(number, state, then):
    return {
        "id": f"{number}-press-enter",
        "expect": state,
        "action": {"name": "press", "args": {"key": "enter"}},
        "then": then,
    }


async def test_a_run_taken_step_by_step_gives_the_steps_of_a_procedure(desk):
    entries = await walk(desk)

    draft = draft_procedure(entries, name="cancel-an-order", parameters=PARAMETERS)

    assert draft.signatures == [], "every state was one the profile knows"
    assert draft.procedure == {
        "name": "cancel-an-order",
        "description": "A draft from a recorded run. Not reviewed yet.",
        "params": {"order": {}, "reason": {}},
        "effects": ["destructive", "navigate", "read"],
        "steps": [
            typed(1, "menu", "Option", "2"),
            enter(2, "menu", "find"),
            typed(3, "find", "Order number", "${order}"),  # what was typed is a parameter of the run
            enter(4, "find", "order"),
            typed(5, "order", "Command", "C"),
            enter(6, "order", "confirm"),
            typed(7, "confirm", "Reason", "${reason}"),
            typed(8, "confirm", "Confirm", "YES"),
            {
                **enter(9, "confirm", "order"),
                # The application said something after the change: that is drafted as what has to hold.
                "checks": [{"message": {"pattern": r"Order\ ${order}\ cancelled\.\ Refund\ [0-9]+\.[0-9]+"}}],
            },
        ],
    }
    assert draft.notes == [
        "Drafted from 9 recorded actions. Read every step before the procedure is used.",
        "Nothing is read from the last screen. Add a capture for what the task has to report.",
    ], "coming back to the order after the change is no detour"


async def test_a_way_that_went_round_in_a_circle_is_pointed_out(desk):
    entries = await walk(desk, [("Option", "2"), "enter", "escape", ("Option", "1"), "enter"])

    draft = draft_procedure(entries, name="list")

    assert [(s["expect"], s.get("then")) for s in draft.procedure["steps"]] == [
        ("menu", None),
        ("menu", "find"),
        ("find", "menu"),
        ("menu", None),
        ("menu", "orders"),
    ]
    assert draft.notes[1] == (
        "Steps 2 to 3 leave state menu and come back to it with nothing changed: they may be a detour."
    )


async def test_the_draft_runs_by_code_for_another_order(desk, desk_factory):
    """Recorded on order 1182, run on order 1183: the number and the reason are what the run was given."""
    draft = draft_procedure(await walk(desk), name="cancel-an-order", parameters=PARAMETERS)
    procedure = Procedure.model_validate(draft.procedure)
    other = desk_factory()
    assert procedure.problems_with(other.profile, other.stepper.specs) == []

    asked = await other.executor.start(
        other.key,
        environment=other.make,
        profile=other.profile,
        procedure=procedure,
        params={"order": "1183", "reason": "ordered twice"},
    )
    done = await other.approve(asked)

    assert done.status == Status.DONE, done.reason
    assert other.app.cancellations == [("1183", "ordered twice")]
    assert desk.app.cancellations == [("1182", "the customer asked")], (
        "the recorded run had cancelled its own"
    )


async def test_a_field_that_was_typed_into_twice_keeps_what_stayed_in_it(desk):
    entries = await walk(desk, [("Option", "1"), ("Option", "2"), "enter"])

    draft = draft_procedure(entries, name="find")

    assert [(s["id"], s["action"].get("args")) for s in draft.procedure["steps"]] == [
        ("1-type-option", {"text": "2"}),
        ("2-press-enter", {"key": "enter"}),
    ]


async def test_an_action_that_was_refused_is_left_out(desk):
    await desk.stepper.look(desk.key)
    desk.stepper.view(desk.key)
    refused = await desk.stepper.act(desk.key, "press", {"key": "tab"})
    assert not refused.acted
    entries = await walk(desk, [("Option", "2"), "enter"])

    draft = draft_procedure(entries, name="find")

    assert [s["id"] for s in draft.procedure["steps"]] == ["1-type-option", "2-press-enter"]
    assert "1 actions that failed or were refused are left out." in draft.notes


async def test_a_parameter_that_the_run_never_used_is_told(desk):
    entries = await walk(desk, [("Option", "2"), "enter"])

    draft = draft_procedure(entries, name="find", parameters={"order": "1182"})

    assert "These parameters were not found in the run: order." in draft.notes


async def test_a_change_that_the_application_says_nothing_about_is_left_for_a_person_to_check(desk_factory):
    """No rule of this profile names the key on the menu, so the key counts as a change, and the screen that
    it leads to says nothing. With the desk's own profile the key is a move, and a move needs no check."""
    effects = [rule for rule in desk_data.PROFILE["effects"] if rule["state"] != "menu"]
    desk = desk_factory(profile=Profile.model_validate({**desk_data.PROFILE, "effects": effects}))
    entries = await walk(desk, [("Option", "2"), "enter"])

    draft = draft_procedure(entries, name="find")

    last = draft.procedure["steps"][-1]
    assert "checks" not in last, "the application said nothing that a check could be drafted from"
    assert "Step 2-press-enter changes something and nothing is checked after it: say what must hold." in (
        draft.notes
    )
    marks = [key for step in draft.procedure["steps"] for key in step if key.startswith("_")]
    assert marks == [], "no mark of the recorder is left in the draft"


def at(seq, kind, step, **data):
    return Entry(seq=seq, run="r", kind=kind, at=0.0, step=step, data=data)


def clicked(seq, step, role, name, before, after, **more):
    """The two entries of one click, as the journal holds them."""
    action = {"name": "click", "args": {"element": "e7"}}
    target = {"arg": "element", "role": role, "name": name}
    return [
        at(
            seq,
            "intent",
            step,
            action=action,
            target=target,
            effect="navigate",
            changes=False,
            **before,
            **more,
        ),
        at(seq + 1, "observed", step, messages=[], **after),
    ]


def page(path, title="Order desk", state=None):
    return {"state": state, "title": title, "address": f"http://127.0.0.1:5000{path}"}


def test_a_value_in_the_name_of_an_element_becomes_a_reference():
    entries = [
        *clicked(
            1, "a", "link", "1182", page("/orders", state="orders"), page("/orders/1182", state="order")
        ),
        *clicked(
            3,
            "b",
            "link",
            "View details for 1182",
            page("/orders/1182", state="order"),
            page("/d", state="d"),
        ),
        *clicked(5, "c", "link", "Page 2", page("/d", state="d"), page("/e", state="e")),
        *clicked(7, "d", "link", "2", page("/e", state="e"), page("/f", state="f")),
    ]

    draft = draft_procedure(
        entries, name="open", parameters={"order": "1182", "page": "2", "customer": "Dana"}
    )

    assert [s["action"]["target"]["name"] for s in draft.procedure["steps"]] == [
        "${order}",
        "View details for ${order}",
        "Page 2",  # a value of one letter is no reference inside a longer name
        "${page}",  # and is one where it is the whole name
    ]
    assert "These parameters were not found in the run: customer." in draft.notes


def test_a_value_that_is_part_of_the_name_of_another_parameter_is_not_put_into_the_reference_to_that_one():
    """ "ord" is part of "order", and "stat" of "status": each was found in the reference that the value of
    that parameter had left, and the draft referred to a parameter that there is not."""
    entries = [
        *clicked(
            1,
            "a",
            "link",
            "Order 1182 is late",
            page("/orders", state="orders"),
            page("/orders/1182", state="order"),
        ),
        *clicked(3, "b", "link", "ord 1182", page("/orders/1182", state="order"), page("/d", state="d")),
    ]

    draft = draft_procedure(
        entries,
        name="open",
        parameters={"order": "1182", "reason": "ord", "status": "late", "kind": "stat"},
    )

    assert [s["action"]["target"]["name"] for s in draft.procedure["steps"]] == [
        "Order ${order} is ${status}",
        "${reason} ${order}",  # where the value stands in what was recorded, it is a reference as before
    ]
    assert "These parameters were not found in the run: kind." in draft.notes


def test_a_screen_that_the_profile_does_not_know_gets_a_name_and_a_signature_from_its_address():
    entries = [
        *clicked(1, "a", "link", "1182", page("/orders"), page("/orders/1182")),
        *clicked(3, "b", "link", "Cancel", page("/orders/1182"), page("/orders/1182/cancel")),
    ]

    draft = draft_procedure(entries, name="ask-to-cancel")

    assert [(s["expect"], s.get("then")) for s in draft.procedure["steps"]] == [
        ("orders", "orders-n"),
        ("orders-n", "orders-n-cancel"),
    ]
    assert draft.signatures == [
        {"state": "orders", "address": {"pattern": r"https?://[^/]+/orders(\?.*)?"}},
        {"state": "orders-n", "address": {"pattern": r"https?://[^/]+/orders/[0-9]+(\?.*)?"}},
        {"state": "orders-n-cancel", "address": {"pattern": r"https?://[^/]+/orders/[0-9]+/cancel(\?.*)?"}},
    ]
    assert draft.notes[1] == (
        "The profile does not know 3 of the states. A signature was drafted for each from its address: orders, "
        "orders-n, orders-n-cancel. Check that each one fits its screen and no other."
    )


QUESTION = {"state": None, "title": "A question from the page", "address": "about:question"}


def asked(seq, step, name, before, said, *, shown, led_to, changes=False):
    """The two entries of a click that led to a question, or that answered one: with the digests of the
    screen it was taken on and of the screen it led to, and what that screen said."""
    intent, observed = clicked(seq, step, "button", name, before, QUESTION if said else page("/asks"))
    intent.data.update(digest=shown, changes=changes)
    observed.data.update(digest=led_to, messages=list(said))
    return [intent, observed]


def test_a_question_that_a_page_asked_is_a_state_known_by_what_it_asked():
    """Every question stands at the same address. A signature from the address alone would fit any
    question, and a procedure drafted on it would say yes to whatever the page asks at that step."""
    asks = 'The page "Customers" asks: "Delete customer 7?"'
    entries = [
        *asked(1, "a", "Delete", page("/asks"), [asks], shown="d1", led_to="d2"),
        *asked(3, "b", "OK", QUESTION, [], shown="d2", led_to="d3", changes=True),
    ]
    entries[2].data["target"]["role"] = "answer"

    draft = draft_procedure(entries, name="delete-a-customer")

    assert draft.signatures == [
        {"state": "asks", "address": {"pattern": r"https?://[^/]+/asks(\?.*)?"}},
        {
            "state": "about-question",
            "address": "about:question",
            "message": {"pattern": r'The\ page\ "Customers"\ asks:\ "Delete\ customer\ [0-9]+\?"'},
        },
    ]
    assert [(s["expect"], s.get("then"), s["action"]["target"]) for s in draft.procedure["steps"]] == [
        ("asks", "about-question", {"role": "button", "name": "Delete"}),
        ("about-question", "asks", {"role": "answer", "name": "OK"}),
    ]
    assert draft.notes[2] == (
        "1 of them is a screen that the application showed in a box of its own, such as a question: "
        "about-question. Each is known by what it said, with every number left open. Check that the pattern "
        "fits that question and no other."
    )


def test_two_questions_are_two_states_and_one_asked_twice_is_one():
    first, second = (
        'The page "Year" asks: "Close the year?"',
        'The page "Year" asks: "Really close the year?"',
    )
    told = 'The page asked: "Close the year?" It was answered yes.'
    entries = [
        *asked(1, "a", "Close the year", page("/asks"), [first], shown="d1", led_to="d2"),
        *asked(3, "b", "OK", QUESTION, [told, second], shown="d2", led_to="d3", changes=True),
        *asked(5, "c", "Cancel", QUESTION, [], shown="d3", led_to="d4"),
        *asked(7, "d", "Close the year", page("/asks"), [first], shown="d4", led_to="d5"),
        *asked(9, "e", "Cancel", QUESTION, [], shown="d5", led_to="d6"),
    ]

    draft = draft_procedure(entries, name="close-the-year")

    assert [s["state"] for s in draft.signatures] == ["asks", "about-question", "about-question-2"]
    assert draft.signatures[2]["message"] == {
        "pattern": r'The\ page\ "Year"\ asks:\ "Really\ close\ the\ year\?"'
    }
    assert [(s["expect"], s.get("then")) for s in draft.procedure["steps"]] == [
        ("asks", "about-question"),
        ("about-question", "about-question-2"),
        ("about-question-2", "asks"),
        ("asks", "about-question"),
        ("about-question", "asks"),
    ]


def test_a_question_whose_record_was_cut_is_known_by_how_it_begins():
    long = 'The page "Terms" asks: "' + "Do you agree? " * 30
    recorded = long[:300]
    entries = asked(1, "a", "Agree", page("/terms"), [recorded], shown="d1", led_to="d2")

    draft = draft_procedure(entries, name="agree")

    pattern = draft.signatures[1]["message"]["pattern"]
    assert pattern.endswith(".*") and re.fullmatch(pattern, long + '"')


@pytest.mark.parametrize(
    "title, address, name, signature",
    [
        (
            "The shop",
            "https://shop.example/checkout-step-one.html?x=1",
            "checkout-step-one",
            {"address": {"pattern": r"https?://[^/]+/checkout\-step\-one\.html(\?.*)?"}},
        ),
        (
            "Order desk: main menu",
            "https://desk.example/",
            "order-desk-main-menu",
            {"address": {"pattern": r"https?://[^/]+/(\?.*)?"}},
        ),
        ("Order desk: main menu", "MENU", "menu", {"address": "MENU"}),
        ("", "", "start", {"address": ""}),
    ],
)
def test_how_a_screen_is_named_from_where_it_is(title, address, name, signature):
    assert _drafted_state(title, address) == (name, signature)


async def test_from_a_run_with_no_profile_at_all_come_a_profile_and_a_procedure_that_run_by_code(
    desk_factory,
):
    """Level 1 to level 3 by recording: a run in which every screen is unknown, then the same task by code."""
    nothing_known = Profile.model_validate({"name": "order-desk", "kind": "text_screen", "signatures": []})
    recorded = desk_factory(profile=nothing_known, procedures=[])
    draft = draft_procedure(await walk(recorded), name="cancel-an-order", parameters=PARAMETERS)

    assert sorted(s["state"] for s in draft.signatures) == ["confirm", "find", "menu", "order"]
    profile = Profile.model_validate(
        {"name": "order-desk", "kind": "text_screen", "signatures": draft.signatures}
    )
    procedure = Procedure.model_validate(draft.procedure)
    again = desk_factory(profile=profile, app=OrderDesk(), procedures=[])
    assert procedure.problems_with(profile, again.stepper.specs) == []

    asked = await again.executor.start(
        again.key,
        environment=again.make,
        profile=profile,
        procedure=procedure,
        params={"order": "1185", "reason": "a duplicate"},
    )
    done = await again.approve(asked)

    assert done.status == Status.DONE, done.reason
    assert again.app.cancellations == [("1185", "a duplicate")]
