"""Profiles and procedures as data: what they accept, what they refuse, and how they read a screen."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

from cuga.backend.computer_use import (
    Action,
    ActionSpec,
    Effect,
    Element,
    LocatorError,
    ParamError,
    Procedure,
    Profile,
    Secret,
    make_observation,
)
from cuga.backend.computer_use.procedure import Capture, Check, build_action
from cuga.backend.computer_use.profile import Locator, Signature, TextMatch
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.text_screen import PRESS, TYPE

pytestmark = pytest.mark.unit


def screen(address="ORDER", title="Order desk: order 1182", messages=(), elements=None):
    if elements is None:
        elements = [
            Element("e1", "field", "Order", "1182"),
            Element("e2", "field", "Status", "open"),
            Element("e3", "field", "Command", "", editable=True),
        ]
    return make_observation(
        version=3, stable=True, title=title, address=address, elements=elements, messages=messages
    )


# ── Text conditions and locators ─────────────────────────────────────────────


def test_a_plain_string_means_equals():
    signature = Signature.model_validate({"state": "order", "title": "Order desk: order 1182"})

    assert signature.title == TextMatch(equals="Order desk: order 1182")
    assert signature.matches(screen()) and not signature.matches(screen(title="Order desk: order 1183"))


def test_a_pattern_has_to_match_the_whole_text():
    match = TextMatch(pattern="Order [0-9]+")

    assert match.matches("Order 1182") and not match.matches("Order 1182 cancelled")
    assert TextMatch(contains="1182").matches("Order 1182 cancelled")


@pytest.mark.parametrize("given", [{}, {"equals": "a", "contains": "a"}, {"pattern": "("}])
def test_a_text_condition_needs_exactly_one_valid_part(given):
    with pytest.raises(ValidationError):
        TextMatch.model_validate(given)


def test_a_locator_picks_exactly_one_element_or_says_how_many_it_found():
    status = Locator.model_validate({"role": "field", "name": "Status"})
    any_field = Locator.model_validate({"role": "field"})
    missing = Locator.model_validate({"name": "Refund"})

    assert status.resolve(screen()).id == "e2"
    with pytest.raises(LocatorError, match="field matches 3 elements"):
        any_field.resolve(screen())
    with pytest.raises(LocatorError, match='"Refund" matches no element'):
        missing.resolve(screen())
    with pytest.raises(ValidationError):
        Locator.model_validate({})


def test_a_locator_picks_an_element_by_what_it_holds_as_well():
    """Two rows of a list are told apart by what stands in them, and so are two prompts of a program on a
    terminal: the place where its cursor stands is called the same at every prompt."""
    open_status = Locator.model_validate({"role": "field", "value": "open"})
    any_order = Locator.model_validate({"value": {"pattern": r"\d{4}"}})
    cancelled = Locator.model_validate({"name": "Status", "value": "cancelled"})

    assert open_status.resolve(screen()).id == "e2" and any_order.resolve(screen()).id == "e1"
    assert cancelled.find(screen()) == []
    with pytest.raises(LocatorError, match='field that holds "open" matches no element'):
        open_status.resolve(screen(elements=[Element("e1", "field", "Status", "shipped")]))
    assert cancelled.describe() == '"Status" that holds "cancelled"'


def test_a_prompt_of_a_program_on_a_terminal_is_a_state_and_an_answer_to_it_has_a_class():
    """A program that nobody described shows one kind of screen. What it asks at its prompt tells its states
    apart, and typing at a prompt that asks before it deletes is another thing than typing a query."""
    from cuga.backend.computer_use.terminal import TYPE as TYPE_ON_A_TERMINAL

    profile = Profile.model_validate(
        {
            "name": "orders",
            "kind": "terminal",
            "signatures": [
                {"state": "prompt", "has": [{"role": "cursor", "value": {"pattern": "orders>.*"}}]},
                {"state": "asks", "has": [{"role": "cursor", "value": {"pattern": r".*\[y/N\]"}}]},
            ],
            "effects": [
                {"state": "asks", "action": "type", "effect": "destructive"},
                {
                    "state": "prompt",
                    "action": "type",
                    "target": {"role": "cursor", "value": "orders>"},
                    "where": {"text": {"pattern": "select .*"}},
                    "effect": "read",
                },
            ],
        }
    )

    def at(before: str):
        cursor = Element("e1", "cursor", "the cursor", before, editable=True)
        return make_observation(version=1, stable=True, title="sqlite3", address="sqlite3", elements=[cursor])

    def typing(text: str, on):
        action = Action("type", {"element": "e1", "text": text})
        state = profile.recognise(on).state
        return state, profile.classify(action, TYPE_ON_A_TERMINAL, on, state)

    assert typing("select 1;", at("orders>")) == ("prompt", Effect.READ)
    assert typing("delete from orders;", at("orders>")) == ("prompt", Effect.WRITE)
    assert typing("select 1;", at("orders> delete from orders; ")) == ("prompt", Effect.WRITE), (
        "the query would be typed after what stands there already"
    )
    assert typing("y", at("Delete order 1182? [y/N]")) == ("asks", Effect.DESTRUCTIVE)
    assert typing("y", at("Password:")) == (None, Effect.DESTRUCTIVE), (
        "a prompt that nobody described: typing counts as the most that typing does anywhere"
    )


# ── Recognising a state ──────────────────────────────────────────────────────


def test_a_state_is_known_only_when_exactly_one_signature_matches():
    profile = Profile.model_validate(
        {
            "name": "p",
            "kind": "text_screen",
            "signatures": [
                {"state": "order", "address": "ORDER"},
                {
                    "state": "open_order",
                    "has": [{"role": "field", "name": "Status"}],
                    "lacks": [{"name": "Refund"}],
                },
                {"state": "failed", "message": {"contains": "failed"}},
            ],
        }
    )

    one = profile.recognise(screen(address="MENU", elements=[]))
    several = profile.recognise(screen())
    after_failure = profile.recognise(screen(address="MENU", elements=[], messages=("Sign-on failed",)))

    assert (one.state, one.candidates) == (None, ())
    assert (several.state, several.candidates) == (None, ("order", "open_order")), "two matches are no match"
    assert (after_failure.state, after_failure.candidates) == ("failed", ("failed",))


def test_every_screen_of_the_order_desk_is_one_known_state():
    from cuga.backend.computer_use.testing.order_desk import OrderDesk
    from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen

    profile = desk_data.profile()
    app = OrderDesk(signed_on=True)
    environment = InMemoryTextScreen(app)
    environment._open = True  # noqa: SLF001 - the application starts signed on
    seen = {}

    def note():
        observation = environment._snapshot()  # noqa: SLF001
        seen[observation.address] = profile.recognise(observation)

    note()
    for option in ("1", "2", "3"):
        app.type("Option", option)
        app.press("enter")
        note()
        app.press("escape")
    app.type("Option", "2")
    app.press("enter")
    app.type("Order number", "1182")
    app.press("enter")
    note()
    app.type("Command", "C")
    app.press("enter")
    note()
    app.sign_off()
    note()

    assert {code: r.state for code, r in seen.items()} == {
        "MENU": "menu",
        "ORDERS": "orders",
        "FIND": "find",
        "NEW": "new_order",
        "ORDER": "order",
        "CONFIRM": "confirm",
        "SIGNON": "sign_on",
    }
    assert all(len(r.candidates) == 1 for r in seen.values())


@pytest.mark.parametrize(
    "definition, problem",
    [
        (
            {"signatures": [{"state": "a", "address": "A"}, {"state": "a", "address": "B"}]},
            "more than one signature",
        ),
        ({"signatures": [{"state": "a"}]}, "has no condition"),
        (
            {
                "signatures": [{"state": "a", "address": "A"}],
                "effects": [{"state": "b", "action": "press", "effect": "read"}],
            },
            "states that have no signature: b",
        ),
        ({"signatures": [{"state": "a", "address": "A", "colour": "red"}]}, "colour"),
    ],
)
def test_a_profile_that_contradicts_itself_is_refused(definition, problem):
    with pytest.raises(ValidationError, match=problem):
        Profile.model_validate({"name": "p", "kind": "text_screen", **definition})


# ── What an action does ──────────────────────────────────────────────────────


def test_the_same_key_has_a_different_effect_in_a_different_state():
    profile = desk_data.profile()
    enter, escape = Action("press", {"key": "enter"}), Action("press", {"key": "escape"})
    here = screen()

    assert profile.classify(enter, PRESS, here, "menu") is Effect.NAVIGATE
    assert profile.classify(enter, PRESS, here, "new_order") is Effect.WRITE
    assert profile.classify(enter, PRESS, here, "confirm") is Effect.DESTRUCTIVE
    assert profile.classify(escape, PRESS, here, "confirm") is Effect.NAVIGATE


def test_in_an_unknown_state_an_action_counts_as_the_most_severe_rule_that_could_apply_and_as_a_write_at_least():
    """No state is known, so no rule is known to apply. Every rule that could is counted, and the most severe
    one decides: the key that cancels on the confirmation is that key on a screen that is not recognised as
    the confirmation, too. A read that no rule makes more stays a read."""
    profile = desk_data.profile()
    navigate = ActionSpec("follow", "Follow a link.", (), Effect.NAVIGATE)
    nowhere = screen(address="NOWHERE", title="Order desk: something new")
    assert profile.recognise(nowhere).candidates == ()

    assert profile.classify(Action("press", {"key": "enter"}), PRESS, nowhere, None) is Effect.DESTRUCTIVE
    assert profile.classify(Action("press", {"key": "escape"}), PRESS, nowhere, None) is Effect.WRITE
    assert profile.classify(Action("follow"), navigate, nowhere, None) is Effect.WRITE
    assert (
        profile.classify(Action("type", {"element": "e3", "text": "C"}), TYPE, nowhere, None) is Effect.READ
    )


def test_in_an_unknown_state_an_action_may_have_the_class_of_every_rule_that_could_apply():
    """An action is given one class, the one that is hardest to undo. A deployment may forbid another of
    the classes that the action could have there, so all of them are told."""
    rules = [
        {"state": "menu", "action": "press", "where": {"key": "enter"}, "effect": "leave"},
        {"state": "confirm", "action": "press", "where": {"key": "enter"}, "effect": "destructive"},
    ]
    profile = Profile.model_validate({**desk_data.PROFILE, "effects": rules})
    enter = Action("press", {"key": "enter"})
    nowhere = screen(address="NOWHERE", title="Order desk: something new")

    assert profile.classify(enter, PRESS, nowhere, None) is Effect.DESTRUCTIVE
    assert profile.may_be(enter, PRESS, nowhere, None) == {Effect.WRITE, Effect.LEAVE, Effect.DESTRUCTIVE}
    assert profile.may_be(enter, PRESS, nowhere, "menu") == {Effect.LEAVE}, "in a known state it has one"
    assert profile.may_be(Action("press", {"key": "escape"}), PRESS, nowhere, "menu") == {Effect.WRITE}


def test_the_value_of_an_argument_can_say_more_than_the_name_of_the_action():
    """Every key of a web page counted as a change, also the one that turns the page: the user was asked
    before the agent could read on."""
    from cuga.backend.computer_use.web import PRESS as press_on_the_web

    keys = ("enter", "escape", "tab", "page_down", "page_up")
    site = {"name": "site", "kind": "web", "signatures": [{"state": "page", "title": "A page"}]}
    profile = Profile.model_validate(site)
    known, unknown = screen(title="A page"), screen(title="Another page")

    def classes(of: Profile, here, state) -> list:
        return [of.classify(Action("press", {"key": key}), press_on_the_web, here, state) for key in keys]

    assert classes(profile, known, "page") == [
        Effect.WRITE,
        Effect.NAVIGATE,
        Effect.READ,
        Effect.READ,
        Effect.READ,
    ]
    # On a screen that nobody recognises, a key that sends nothing still sends nothing. Leaving what is open
    # counts as a change there, as going back does.
    assert classes(profile, unknown, None) == [
        Effect.WRITE,
        Effect.WRITE,
        Effect.READ,
        Effect.READ,
        Effect.READ,
    ]
    # A rule of the profile decides before the action's own classes do.
    rule = {"state": "page", "action": "press", "where": {"key": "page_down"}, "effect": "write"}
    stricter = Profile.model_validate({**site, "effects": [rule]})
    assert classes(stricter, known, "page")[3] is Effect.WRITE
    assert press_on_the_web.effect_of(Action("press", {"key": "a key nobody knows"})) is Effect.WRITE


def test_an_action_gives_the_class_of_one_kind_of_target():
    """What an action is aimed at can say more than the action's name does: a click on the answer that
    declines a question changes nothing. It holds on a screen that nobody recognises, where every other
    click counts as a write at least. A rule of the profile still decides before the action's own classes."""
    click = ActionSpec(
        "click",
        "Click an element.",
        (),
        Effect.WRITE,
        target="element",
        by_target=(("answer", "Cancel", Effect.READ), ("link", "", Effect.NAVIGATE)),
    )
    asked = screen(
        address="about:question",
        title="A question",
        elements=[
            Element("e1", "answer", "OK"),
            Element("e2", "answer", "Cancel"),
            Element("e3", "button", "Cancel"),
            Element("e4", "link", "Help"),
        ],
    )
    site = {"name": "p", "kind": "web", "signatures": [{"state": "question", "address": "about:question"}]}
    profile = Profile.model_validate(site)

    def classes(of: Profile, state) -> list:
        return [of.classify(Action("click", {"element": f"e{n}"}), click, asked, state) for n in (1, 2, 3, 4)]

    # The role and the name both have to fit: a button that is called Cancel is a button like any other.
    # An empty name stands for every element of the role.
    assert classes(profile, "question") == [Effect.WRITE, Effect.READ, Effect.WRITE, Effect.NAVIGATE]
    # On a screen that nobody recognises a read stays a read, and a move counts as a write, as ever.
    assert classes(profile, None) == [Effect.WRITE, Effect.READ, Effect.WRITE, Effect.WRITE]
    assert click.effect_of(Action("click", {"element": "e2"})) is Effect.WRITE, (
        "no target is told: its default"
    )
    rule = {
        "state": "question",
        "action": "click",
        "target": {"role": "answer", "name": "Cancel"},
        "effect": "destructive",
    }
    stricter = Profile.model_validate({**site, "effects": [rule]})
    assert classes(stricter, "question")[1] is Effect.DESTRUCTIVE
    # A value of an argument is asked before the target is.
    both = ActionSpec(
        "click",
        "",
        (),
        Effect.WRITE,
        target="element",
        by_value=(("element", "e2", Effect.NAVIGATE),),
        by_target=(("answer", "Cancel", Effect.READ),),
    )
    assert both.effect_of(Action("click", {"element": "e2"}), asked.element("e2")) is Effect.NAVIGATE


def test_on_the_web_declining_a_question_is_a_read_and_every_other_click_keeps_its_class():
    from cuga.backend.computer_use.web import CLICK, NO, YES

    def aimed(role: str, name: str) -> Effect:
        return CLICK.effect_of(Action("click", {"element": "e1"}), Element("e1", role, name))

    assert aimed("answer", NO) is Effect.READ
    assert aimed("answer", YES) is Effect.WRITE
    assert aimed("button", NO) is Effect.WRITE, "a button of the page that is called the same is a button"
    assert aimed("link", "Help") is Effect.WRITE


def test_a_rule_for_the_element_an_action_is_aimed_at_holds_on_a_screen_nobody_recognises():
    """The confirmation, reached at an address that the profile does not know. A deployment that forbids
    what is destructive must still find the button that cancels destructive, and not a mere write."""
    profile = Profile.model_validate(
        {
            "name": "p",
            "kind": "web",
            "signatures": [{"state": "confirm", "address": "CONFIRM"}],
            "effects": [
                {
                    "state": "confirm",
                    "action": "click",
                    "target": {"name": "Cancel the order"},
                    "effect": "destructive",
                },
                {"state": "confirm", "action": "click", "effect": "navigate"},
            ],
        }
    )
    click = ActionSpec("click", "Click an element.", (), Effect.WRITE, target="element")
    here = screen(
        address="CONFIRM?from=list",
        elements=[Element("e1", "button", "Cancel the order"), Element("e2", "link", "Back")],
    )

    assert profile.recognise(here).state is None
    assert profile.classify(Action("click", {"element": "e1"}), click, here, None) is Effect.DESTRUCTIVE
    assert profile.classify(Action("click", {"element": "e2"}), click, here, None) is Effect.WRITE


def test_a_rule_can_depend_on_the_element_an_action_is_aimed_at():
    profile = Profile.model_validate(
        {
            "name": "p",
            "kind": "web",
            "signatures": [{"state": "order", "address": "ORDER"}],
            "effects": [
                {"state": "order", "action": "click", "target": {"name": "Delete"}, "effect": "destructive"},
                {"state": "order", "action": "click", "effect": "navigate"},
            ],
        }
    )
    click = ActionSpec("click", "Click an element.", (), Effect.WRITE, target="element")
    here = screen(elements=[Element("e1", "button", "Delete"), Element("e2", "link", "Back")])

    assert profile.classify(Action("click", {"element": "e1"}), click, here, "order") is Effect.DESTRUCTIVE
    assert profile.classify(Action("click", {"element": "e2"}), click, here, "order") is Effect.NAVIGATE


# ── Procedures ───────────────────────────────────────────────────────────────


def cancel() -> Procedure:
    return desk_data.procedure(desk_data.CANCEL_ORDER)


def test_binding_fills_in_every_reference():
    bound, texts = cancel().bind({"order": "1182", "reason": "damaged"})

    assert texts == {"order": "1182", "reason": "damaged"}
    by_id = {s.id: s for s in bound.steps}
    assert by_id["type-number"].action.args == {"text": "1182"}
    assert by_id["type-reason"].action.args == {"text": "damaged"}
    assert by_id["open-order"].checks[0].value == TextMatch(equals="1182")
    assert by_id["confirm"].checks[0].message.pattern == "Order 1182 cancelled\\. Refund [0-9]+\\.[0-9]{2}"
    assert "${" not in bound.model_dump_json()


def test_a_value_cannot_change_what_a_pattern_matches():
    """A parameter that holds pattern characters is taken literally inside a pattern."""
    definition = {
        "name": "note",
        "params": {"text": {}},
        "steps": [
            {
                "id": "only",
                "expect": "menu",
                "action": {"name": "press", "args": {"key": "enter"}},
                "checks": [{"message": {"pattern": "Saved ${text}"}}, {"message": {"contains": "${text}"}}],
            }
        ],
    }

    bound, _ = Procedure.model_validate(definition).bind({"text": ".*"})
    pattern, contains = (c.message for c in bound.steps[0].checks)

    assert pattern.pattern == "Saved \\.\\*" and not pattern.matches("Saved anything at all")
    assert pattern.matches("Saved .*")
    assert contains.contains == ".*", "outside a pattern the value is used as it is"


@pytest.mark.parametrize(
    "given, problems",
    [
        ({}, ["order is required", "reason is required"]),
        ({"order": "118", "reason": "x"}, ["order does not have the required form"]),
        ({"order": "1182", "reason": 5}, ["reason must be text"]),
        ({"order": "1182", "reason": "x", "when": "now"}, ["unknown parameter when"]),
    ],
)
def test_parameters_are_checked_before_anything_runs(given, problems):
    with pytest.raises(ParamError) as raised:
        cancel().bind(given)

    assert raised.value.problems == problems


def test_typed_parameters_and_choices():
    new_order = desk_data.procedure(desk_data.NEW_ORDER)

    _, texts = new_order.bind({"customer": "Ada Stone", "item": "dock", "quantity": 2})
    assert texts["quantity"] == "2"

    for wrong, problem in (
        ({"quantity": "2"}, "quantity must be a whole number"),
        ({"quantity": True}, "quantity must be a whole number"),
        ({"item": "sofa"}, "item must be one of: cable, dock, keyboard, monitor, mouse"),
    ):
        with pytest.raises(ParamError, match=problem):
            new_order.bind({"customer": "Ada Stone", "item": "dock", "quantity": 2, **wrong})


def test_a_default_stands_in_for_a_missing_value():
    definition = {
        **desk_data.CANCEL_ORDER,
        "params": {**desk_data.CANCEL_ORDER["params"], "reason": {"default": "no reason given"}},
    }

    _, texts = Procedure.model_validate(definition).bind({"order": "1182"})

    assert texts == {"order": "1182", "reason": "no reason given"}


def test_a_parameter_that_is_not_required_and_has_no_default_can_be_left_out_whatever_its_kind():
    """Left out, it is given as nothing: a pattern, choices or a kind are for a value that was given."""
    optional = {"required": False}
    definition = {
        **desk_data.CANCEL_ORDER,
        "params": {
            **desk_data.CANCEL_ORDER["params"],
            "branch": {**optional, "pattern": "[A-Z]{2}"},
            "count": {**optional, "type": "number"},
            "channel": {**optional, "choices": ["phone", "mail"]},
        },
    }

    _, texts = Procedure.model_validate(definition).bind({"order": "1182", "reason": "a typo"})

    assert (texts["branch"], texts["count"], texts["channel"]) == ("", "", "")


def test_a_whole_number_given_for_a_number_is_given_to_the_application_as_one():
    """A tool's schema says number, and 5 arrives as 5.0: the application is given 5, as the user said."""
    from cuga.backend.computer_use.procedure import Param

    number = Param(type="number")

    assert [number.text_of("quantity", value) for value in (5.0, 5, 2.5)] == ["5", "5", "2.5"]


def test_a_pattern_that_is_not_a_regular_expression_is_refused_when_the_procedure_is_read():
    from cuga.backend.computer_use.procedure import Param

    with pytest.raises(ValidationError, match="pattern is not a valid regular expression"):
        Param(pattern="([0-9]")


def test_a_capture_whose_pattern_is_not_a_regular_expression_is_refused_as_every_other_problem_is():
    """It was refused with the error of the library that reads patterns, which is none that a reader of
    files turns into a problem of the file: the checker ended on it."""
    with pytest.raises(ValidationError, match="pattern is not a valid regular expression"):
        Capture.model_validate({"pattern": "Refund ([0-9.]+"})
    with pytest.raises(ValidationError, match="a capture pattern needs exactly one group"):
        Capture.model_validate({"pattern": "Refund [0-9.]+"})


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"steps": []}, "has no steps"),
        ({"params": {}}, "parameters that are not declared: order, reason"),
        ({"steps": [desk_data.CANCEL_ORDER["steps"][0]] * 2}, "step ids used more than once: choose-find"),
        ({"effects": ["read", "launch"]}, "effects"),
    ],
)
def test_a_procedure_that_contradicts_itself_is_refused(change, problem):
    with pytest.raises(ValidationError, match=problem):
        Procedure.model_validate({**desk_data.CANCEL_ORDER, **change})


def test_a_step_needs_the_state_it_expects():
    step = {k: v for k, v in desk_data.CANCEL_ORDER["steps"][0].items() if k != "expect"}

    with pytest.raises(ValidationError, match="expect"):
        Procedure.model_validate({**desk_data.CANCEL_ORDER, "steps": [step]})


def test_a_procedure_is_checked_against_the_profile_and_the_actions():
    specs = {"type": TYPE, "press": PRESS}
    steps = [
        {"id": "a", "expect": "menu", "action": {"name": "press", "args": {"key": "enter"}}, "then": "lobby"},
        {"id": "b", "expect": "menu", "action": {"name": "swipe"}},
        {"id": "c", "expect": "menu", "action": {"name": "type", "args": {"text": "1"}}},
        {"id": "d", "expect": "menu", "action": {"name": "press", "target": {"name": "Option"}}},
    ]
    procedure = Procedure.model_validate({"name": "p", "steps": steps})

    assert procedure.problems_with(desk_data.profile(), specs) == [
        "step a: the profile has no state 'lobby'",
        "step b: the environment has no action 'swipe'",
        "step c: action 'type' needs target",
        "step d: action 'press' takes no target",
    ]
    assert cancel().problems_with(desk_data.profile(), specs) == []


def test_a_check_that_fails_says_what_the_element_holds():
    observation = make_observation(
        version=1,
        stable=True,
        title="Order",
        address="ORDER",
        elements=[Element("e1", "field", "Status", "cancelled"), Element("e2", "field", "Note", "n" * 90)],
    )
    status = Check.model_validate({"element": {"role": "field", "name": "Status"}, "value": "open"})
    note = Check.model_validate({"element": {"role": "field", "name": "Note"}, "value": "short"})

    assert status.failure(observation) == 'field "Status" holds "cancelled", which is not the expected value'
    assert note.failure(observation) == f'field "Note" holds "{"n" * 57}...", which is not the expected value'
    assert (
        Check.model_validate({"element": {"role": "field", "name": "Status"}, "value": "cancelled"}).failure(
            observation
        )
        is None
    )


def test_a_value_is_kept_from_an_element_from_a_message_or_from_a_line_of_the_text():
    observation = make_observation(
        version=1,
        stable=True,
        title="Checkout",
        address="overview",
        elements=[Element("e1", "field", "Status", "open")],
        messages=("Order 1182 saved. Refund 12.50",),
        body="Item total: $39.98\nTax: $3.20\nTotal: $43.18",
    )

    def kept(**capture):
        return Capture.model_validate(capture).read(observation)

    assert kept(element={"role": "field", "name": "Status"}) == "open"
    assert kept(pattern=r"Refund ([0-9.]+)") == "12.50"
    assert kept(pattern=r"^Total: \$([0-9.]+)") == "43.18", "a line of the text, where no message holds it"
    assert kept(pattern=r"Order ([0-9]+)") == "1182", "a message comes before the text"
    assert (
        kept(pattern=r"Shipping: ([0-9.]+)") is None
        and kept(element={"role": "field", "name": "Total"}) is None
    )


def test_the_digest_of_a_definition_is_the_same_in_every_process():
    here = cancel().digest()
    script = (
        "from cuga.backend.computer_use.testing import order_desk_profile as d;"
        "print(d.procedure(d.CANCEL_ORDER).digest())"
    )
    elsewhere = {
        subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env={"PYTHONHASHSEED": seed, "PATH": ""},
        ).stdout.strip()
        for seed in ("1", "2", "3")
    }

    assert elsewhere == {here}
    edited = Procedure.model_validate({**desk_data.CANCEL_ORDER, "description": "edited"})
    assert edited.digest() != here


def test_the_digest_of_a_definition_stays_what_it_was_when_a_newer_version_can_say_more():
    """A run that paused keeps the digest of its procedure, and goes on only while the procedure still has
    it. This definition was written before a locator could name what its element holds, and its digest
    was taken with the code of that time. A version that gave it another one would leave every paused run
    where it stands: "the procedure changed since this run started". So what a definition does not say is
    not written into it, however much a newer version lets it say."""
    written_before = {
        "name": "open-an-order",
        "description": "Open one order and read its status.",
        "params": {"order": {"pattern": "[0-9]{4}"}},
        "effects": ["read", "navigate"],
        "steps": [
            {
                "id": "type-number",
                "expect": "find",
                "action": {
                    "name": "type",
                    "target": {"role": "field", "name": "Order number"},
                    "args": {"text": "${order}"},
                },
            },
            {
                "id": "open-order",
                "expect": "find",
                "action": {"name": "press", "args": {"key": "enter"}},
                "then": "order",
                "checks": [{"element": {"role": "field", "name": "Order"}, "value": "${order}"}],
                "capture": {"status": {"element": {"name": "Status"}}},
            },
        ],
    }
    says_more = json.loads(json.dumps(written_before))
    says_more["steps"][0]["action"]["target"]["value"] = ""

    as_written = "f9dfa037270d4da8c3aa42b044089295"  # pragma: allowlist secret
    assert Procedure.model_validate(written_before).digest() == as_written
    assert Procedure.model_validate(says_more).digest() != as_written, (
        "what a definition does say is part of it"
    )
    assert Locator(role="field", name="Option").model_dump(mode="json") == {
        "role": "field",
        "name": {"equals": "Option", "contains": None, "pattern": None},
    }
    assert Locator(role="field", value="1").model_dump(mode="json")["value"] == {
        "equals": "1",
        "contains": None,
        "pattern": None,
    }


def test_an_action_is_built_for_the_screen_as_it_is_now():
    bound, _ = cancel().bind({"order": "1182", "reason": "damaged"})
    type_command = next(s for s in bound.steps if s.id == "type-command")

    action = build_action(type_command.action, TYPE, screen())

    assert action == Action("type", {"text": "C", "element": "e3"})
    with pytest.raises(LocatorError):
        build_action(type_command.action, TYPE, screen(elements=[]))


def test_a_secret_is_carried_by_name():
    template = Procedure.model_validate(
        {
            "name": "p",
            "steps": [
                {
                    "id": "s",
                    "expect": "menu",
                    "action": {
                        "name": "type",
                        "target": {"name": "Command"},
                        "args": {"text": {"secret": "pin"}},  # pragma: allowlist secret
                    },
                }
            ],
        }
    ).steps[0]

    action = build_action(template.action, TYPE, screen())

    assert action.args["text"] == Secret("pin")
    assert (
        json.dumps(action.masked())
        == '{"name": "type", "args": {"text": {"secret": "pin"}, "element": "e3"}}'  # pragma: allowlist secret
    )
