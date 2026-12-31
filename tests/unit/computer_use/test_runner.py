"""A procedure that somebody else chose to start, and both ways of taking a step in one conversation.

These tests play the part of the model: they start a procedure by its name,
put the screen right with single actions when the procedure stops, and tell it
to go on. No model and no CUGA are involved.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Dict

import pytest

from cuga.backend.computer_use import Effect, FileJournal, GateRules, Profile, Status
from cuga.backend.computer_use.runner import (
    BUSY,
    CONFIRM,
    GO_ON,
    LATER,
    NOTHING,
    PUT_RIGHT,
    REFUSED,
    WAIT,
    _values,
)
from cuga.backend.computer_use.stepper import ACTED, APPROVAL_NEEDED, OUTCOME_UNKNOWN
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk

pytestmark = pytest.mark.unit

CANCEL = {"order": "1182", "reason": "the customer asked"}
# The cancel procedure sends ten actions. These are the positions of the ones the tests aim at.
TYPE_NUMBER, TYPE_COMMAND, CONFIRM_KEY = 3, 5, 9
CHECK_FIRST = "Check the application before you approve this: approving says that you have checked."
OF_THE_CANCELLATION = (
    "it is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of its "
    "step confirm was never seen"
)
OF_THE_NEW_ORDER = 'it is not known whether press with key=enter on "Order desk: new order" took effect'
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


def the_line_drops(environment) -> None:
    environment.fail_after_send = ConnectionResetError("the line dropped")


# A deployment that has described the notice: it is a state like any other, and enter only leaves it.
KNOWS_NOTICES: Dict[str, Any] = {
    **desk_data.PROFILE,
    "signatures": [*desk_data.PROFILE["signatures"], {"state": "notice", "address": "NOTICE"}],
    "effects": [
        *desk_data.PROFILE["effects"],
        {"state": "notice", "action": "press", "where": {"key": "enter"}, "effect": "navigate"},
    ],
}


class Model:
    """Does what a model would between two calls of a procedure: looks at the newest screen and takes one action."""

    def __init__(self, desk) -> None:
        self.desk, self.steps, self.key = desk, desk.stepper, desk.key

    def screen(self):
        observation, _state = self.steps.view(self.key)
        return observation

    async def type(self, name, text):
        element = next(e.id for e in self.screen().elements if e.role == "field" and e.name == name)
        return await self.steps.act(self.key, "type", {"element": element, "text": text})

    async def press(self, key):
        self.screen()
        return await self.steps.act(self.key, "press", {"key": key})


def notice_before(desk, act: int, text: str = "Maintenance tonight at 22:00.") -> None:
    """A notice covers the screen just before the ``act``-th action of the conversation arrives."""
    desk.before_act[act] = lambda environment: desk.app.interrupt(text)


def steps_sent(desk, run: str) -> list:
    return [entry.step for entry in desk.entries(run, "intent")]


class _ProcessDied(BaseException):
    """Stands for the process being killed: nothing gets to handle it."""


# ── Starting a procedure ─────────────────────────────────────────────────────


async def test_a_procedure_that_only_reads_runs_at_once_and_gives_its_values(desk):
    report = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    assert report.done and report.next == NOTHING
    assert report.text == (
        "Done: order-status, 5 actions by code. Values: status=open, total=129.00. State: menu."
    )
    assert desk.runner.values(desk.key) == {"status": "open", "total": "129.00"}
    assert len(desk.sent) == 5 and desk.runner.waiting(desk.key) is None


async def test_a_procedure_that_changes_data_asks_once_and_then_runs_to_its_end(desk):
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    assert asked.outcome == "approval_needed" and asked.next == CONFIRM
    assert asked.request.scope == "procedure" and asked.request.effects == ("destructive",)
    assert asked.text == (
        f"Not done: this needs the user's approval. Request {asked.request.id}: "
        "Run cancel-order (order=1182, reason=the customer asked) on order-desk. "
        "It may change data in a way that is hard to undo."
    )
    assert desk.opened == [] and desk.sent == [], "nothing is opened before the person agreed"
    assert desk.runner.pending(desk.key).id == asked.request.id

    done = await desk.runner.confirm(desk.key, asked.request.id, by="dana")

    assert done.done and done.text == (
        "Done: cancel-order, 10 actions by code. Values: refund=147.00, status=cancelled. State: menu."
    )
    assert desk.app.cancellations == [("1182", "the customer asked")], "cancelled once"
    assert desk.runner.pending(desk.key) is None and desk.runner.waiting(desk.key) is None
    assert [e.kind for e in desk.entries(done.result.run, "approved")] == ["approved"], (
        "one approval, ten steps"
    )
    assert desk.entries(done.result.run, "approved")[0].data["by"] == "dana"


async def test_a_procedure_that_was_not_approved_sends_nothing(desk):
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    denied = await desk.runner.confirm(desk.key, asked.request.id, by="dana", approved=False)

    assert denied.outcome == "denied" and denied.text == "Not done: dana did not approve."
    assert desk.opened == [] and desk.app.cancellations == [] and desk.runner.waiting(desk.key) is None


async def test_an_answer_to_a_request_that_is_not_waiting_approves_nothing(desk):
    nothing_waits = await desk.runner.confirm(desk.key, "some-request", by="dana")
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    another = await desk.runner.confirm(desk.key, "another-request", by="dana")

    for refused in (nothing_waits, another):
        assert refused.outcome == REFUSED and "is waiting for approval" in refused.text
    assert desk.opened == [] and desk.runner.pending(desk.key).id == asked.request.id


async def test_parameters_that_do_not_fit_are_said_and_nothing_starts(desk):
    report = await desk.runner.start(desk.key, "cancel-order", {"order": "118", "reason": "a typo"})

    assert report.outcome == "invalid" and report.text == "Not done: order does not have the required form."
    assert desk.opened == [] and desk.runner.waiting(desk.key) is None


async def test_a_start_that_would_not_start_leaves_the_run_that_waits_for_the_user(desk):
    """Starting another procedure ends a run that waits. A start whose parameters do not fit starts nothing,
    so it ends nothing either: the user's approval still finds its request."""
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    refused = await desk.runner.start(desk.key, "order-status", {"order": "11820"})

    assert refused.outcome == "invalid" and refused.text == "Not done: order does not have the required form."
    assert desk.runner.waiting(desk.key).run == asked.result.run
    done = await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    assert done.done and desk.app.cancellations == [("1182", "the customer asked")]


async def test_a_run_whose_call_was_cancelled_is_named_where_the_audit_finds_the_runs(desk):
    """The audit of a conversation finds the runs of procedures in it through the conversation's own record. A
    call that was cancelled in the middle of a run is to be found there too: it took actions."""

    def cancelled(environment):
        raise asyncio.CancelledError

    desk.before_act[TYPE_NUMBER] = cancelled

    with pytest.raises(asyncio.CancelledError):
        await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    run = desk.executor.record(desk.key).run
    own = desk.stepper.record(desk.key)
    named = (
        [entry.data for entry in desk.journal.entries(own.run) if entry.kind == "procedure"] if own else []
    )
    assert named == [{"procedure": "order-status", "its_run": run}]


async def test_a_procedure_that_is_not_offered_is_refused(desk):
    report = await desk.runner.start(desk.key, "delete-everything", {})

    assert report.outcome == REFUSED and report.text == "Not done: there is no procedure 'delete-everything'."
    assert desk.opened == []


async def test_a_procedure_the_rules_block_is_not_offered_for_approval(desk_factory):
    desk = desk_factory(rules=GateRules(read_only=True))

    report = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    assert report.outcome == "blocked" and report.request is None
    assert report.text == (
        "Not done and not allowed: the procedure may cause effects that are blocked here: destructive. "
        "Do not try it again."
    )
    assert desk.opened == []
    assert (await desk.runner.start(desk.key, "order-status", {"order": "1183"})).done, "reading goes on"


def test_procedures_that_cannot_run_on_this_application_are_refused_when_the_runner_is_built(desk_factory):
    without_find = {
        **desk_data.PROFILE,
        "signatures": [s for s in desk_data.PROFILE["signatures"] if s["state"] != "find"],
        "effects": [e for e in desk_data.PROFILE["effects"] if e["state"] != "find"],
    }

    with pytest.raises(ValueError, match="order-status: step open-find: the profile has no state 'find'"):
        desk_factory(profile=Profile.model_validate(without_find))


def test_two_procedures_with_one_name_are_refused(desk_factory):
    with pytest.raises(ValueError, match="procedures with the same name: order-status"):
        desk_factory(procedures=[desk_data.ORDER_STATUS, desk_data.ORDER_STATUS])


# ── A run that stops, and the model that puts it right ───────────────────────


async def test_a_run_that_meets_a_screen_nobody_described_stops_and_says_where(desk):
    notice_before(desk, TYPE_NUMBER)

    stopped = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    assert stopped.outcome == "unexpected_state" and stopped.next == PUT_RIGHT
    assert stopped.text == (
        "Stopped at step type-number of order-status, after 2 actions by code: step type-number expects the "
        'state find; the application shows no known state. State: not recognised, at "Order desk: notice".'
    )
    assert len(desk.sent) == 2, "the step that did not find its state sent nothing"
    assert desk.runner.waiting(desk.key).at_step == "type-number"
    observation, state = desk.stepper.view(desk.key)
    assert state is None and observation.body.startswith("Maintenance tonight at 22:00."), (
        "the model is shown the screen the run stopped at"
    )


async def test_the_model_puts_the_screen_right_and_the_run_goes_on_from_where_it_stood(desk_factory):
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES))
    notice_before(desk, TYPE_NUMBER)
    stopped = await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    assert stopped.text.endswith("the application shows notice. State: notice.")

    pressed = await Model(desk).press("enter")
    done = await desk.runner.go_on(desk.key)

    assert pressed.outcome == ACTED and pressed.text == "Done: press. State: find."
    assert done.done and done.text == (
        "Done: order-status, 5 actions by code. Values: status=open, total=129.00. State: menu."
    )
    assert steps_sent(desk, done.result.run) == [
        "choose-find",
        "open-find",
        "type-number",  # refused by a screen that had changed: nothing was sent
        "type-number",
        "open-order",
        "back-to-menu",
    ]
    assert len(desk.sent) == 6, "five actions by code and the one the model took"


async def test_in_a_state_nobody_recognises_the_models_key_needs_its_own_approval(desk):
    notice_before(desk, TYPE_NUMBER)
    await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    model = Model(desk)

    asked = await model.press("enter")

    # Enter is the key that cancels on the confirmation: on a screen nobody recognises it counts as that.
    assert asked.outcome == APPROVAL_NEEDED and asked.effect is Effect.DESTRUCTIVE
    assert asked.request.summary == (
        'On "Order desk: notice" (a state that is not recognised): press with key=enter. '
        "The screen says: Maintenance tonight at 22:00. It may change data in a way that is hard to undo."
    )
    assert len(desk.sent) == 2, "the key was not pressed"

    assert (await desk.stepper.confirm(desk.key, asked.request.id, by="dana")).acted
    assert (await desk.runner.go_on(desk.key)).done


async def test_the_approval_of_a_procedure_does_not_cover_an_action_the_model_takes(desk_factory):
    """The run stops just before its one destructive step. The model then tries that very key itself."""
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES))
    notice_before(desk, CONFIRM_KEY)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    stopped = await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    assert stopped.outcome == "unexpected_state" and stopped.result.step == "confirm"
    model = Model(desk)
    assert (await model.press("enter")).acted, "leaving the notice changes nothing and is free"

    by_hand = await model.press("enter")

    assert by_hand.outcome == APPROVAL_NEEDED and by_hand.effect is Effect.DESTRUCTIVE
    assert desk.app.cancellations == [], "the person agreed to the procedure, not to what a model chooses"


async def walk_to_the_confirmation_of_another_order(model: Model, order: str) -> None:
    """Every action here needs no approval: keys that only move between screens, and typing."""
    assert (await model.press("enter")).acted, "the notice is left"
    for kind, argument in (
        ("press", "escape"),
        ("press", "escape"),
        ("type", ("Option", "2")),
        ("press", "enter"),
        ("type", ("Order number", order)),
        ("press", "enter"),
        ("type", ("Command", "C")),
        ("press", "enter"),
    ):
        result = await (model.press(argument) if kind == "press" else model.type(*argument))
        assert result.acted, (kind, argument, result.text)
    assert model.screen().body.startswith(f"Cancel order {order} ")


@pytest.mark.parametrize("mode", ["at_start", "at_first_change", "never"])
async def test_a_model_cannot_point_an_approved_procedure_at_another_record(desk_factory, mode):
    """The procedure cancels order 1182. It stops at a notice, and the model, which a text on a screen may
    have misled, walks to the confirmation of order 1180 with actions that need no approval. Going on
    must not cancel that order on the strength of what was agreed for the other one."""
    desk = desk_factory(
        profile=Profile.model_validate(KNOWS_NOTICES), rules=GateRules(procedure_approval=mode)
    )
    notice_before(desk, 7)  # just before the reason is typed on the confirmation of order 1182
    stopped = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    if mode == "at_start":
        stopped = await desk.runner.confirm(desk.key, stopped.request.id, by="dana")
    assert stopped.outcome == "unexpected_state" and stopped.result.step == "type-reason"
    await walk_to_the_confirmation_of_another_order(Model(desk), "1180")

    asked = await desk.runner.go_on(desk.key)

    assert desk.app.cancellations == [], "nothing was cancelled"
    assert asked.next == CONFIRM and asked.request.step == "confirm"
    assert asked.request.summary == (
        "The application was acted on in the middle of this procedure, so it asks again before it changes "
        "anything. Run cancel-order (order=1182, reason=the customer asked) on order-desk. Its step confirm "
        "comes next: press, in state confirm. The screen says: Cancel order 1180 for Noa Peretz? "
        "Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is hard to undo."
    ), "the person is shown the record that the step would act on"

    denied = await desk.runner.confirm(desk.key, asked.request.id, by="dana", approved=False)

    assert denied.outcome == "denied" and desk.app.cancellations == []
    assert desk.app.orders["1180"].status == "open" and desk.app.orders["1182"].status == "open"


async def test_after_the_model_put_the_screen_right_the_next_change_asks_again_and_then_goes_on(desk_factory):
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES))
    notice_before(desk, CONFIRM_KEY)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    assert (await Model(desk).press("enter")).acted

    asked_again = await desk.runner.go_on(desk.key)

    assert asked_again.next == CONFIRM and asked_again.request.id != asked.request.id
    assert asked_again.request.summary.startswith(
        "The application was acted on in the middle of this procedure"
    )
    assert "Cancel order 1182 for Dana Levi?" in asked_again.request.summary and desk.app.cancellations == []

    done = await desk.runner.confirm(desk.key, asked_again.request.id, by="dana")

    assert done.done and desk.app.cancellations == [("1182", "the customer asked")]
    assert desk.entries(done.result.run, "intent")[-2].data["rule"] == "action_grant"


async def test_going_on_without_putting_the_screen_right_stops_at_the_same_place(desk):
    notice_before(desk, TYPE_NUMBER)
    first = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    again = await desk.runner.go_on(desk.key)

    assert again.outcome == "unexpected_state" and again.text == first.text
    assert len(desk.sent) == 2


async def test_a_notice_that_comes_as_the_result_of_a_step_is_checked_again_when_the_run_goes_on(
    desk_factory,
):
    # The second key is the menu's enter, after the enter of the sign-on.
    app = OrderDesk(notice_after_keys=2, notice="The printer on floor 2 is out of paper.")
    desk = desk_factory(app=app, profile=Profile.model_validate(KNOWS_NOTICES))

    stopped = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    assert stopped.outcome == "unexpected_state" and stopped.text == (
        "Stopped at step open-find of order-status, after 2 actions by code: after step open-find the state "
        "find was expected; the application shows notice. State: notice."
    )
    assert (await Model(desk).press("enter")).acted
    done = await desk.runner.go_on(desk.key)

    assert done.done and steps_sent(desk, done.result.run).count("open-find") == 1, (
        "the step was not taken twice"
    )


async def test_starting_the_same_procedure_again_goes_on_with_the_run_that_stopped(desk_factory):
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES))
    notice_before(desk, TYPE_NUMBER)
    stopped = await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    await Model(desk).press("enter")

    done = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    assert done.done and done.result.run == stopped.result.run, "the same run, not a second one"
    assert done.result.actions == 5


async def test_starting_another_procedure_ends_the_run_that_stopped_and_says_so(desk_factory):
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES))
    notice_before(desk, TYPE_NUMBER)
    stopped = await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    await Model(desk).press("enter")
    await Model(desk).press("escape")

    other = await desk.runner.start(desk.key, "order-status", {"order": "1185"})

    assert other.done and other.result.run != stopped.result.run
    assert other.text == (
        "The run of order-status that had stopped at step type-number was ended. "
        "Done: order-status, 5 actions by code. Values: status=open, total=189.00. State: menu."
    )
    assert desk.entries(stopped.result.run, "stopped")[-1].data == {
        "status": "abandoned",
        "reason": "order-status was started in its place",
    }


async def test_a_request_that_waits_is_repeated_when_the_procedure_is_started_again(desk):
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    again = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    by_going_on = await desk.runner.go_on(desk.key)

    assert again.request.id == asked.request.id == by_going_on.request.id
    assert again.next == CONFIRM and desk.opened == []


async def test_with_nothing_waiting_there_is_nothing_to_go_on_with(desk):
    await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    report = await desk.runner.go_on(desk.key)

    assert report.outcome == REFUSED and report.text == "Not done: no procedure is waiting to go on."
    assert len(desk.sent) == 5


async def test_an_application_that_is_still_working_is_given_time_and_nothing_is_sent_twice(desk_factory):
    desk = desk_factory(
        app=OrderDesk(busy_ticks=40),
        procedures=[desk_data.NEW_ORDER],
        rules=GateRules(free=frozenset(Effect)),
    )
    order = {"customer": "Ada Stone", "item": "dock", "quantity": 2}

    stopped = await desk.runner.start(desk.key, "new-order", order)
    still = await desk.runner.go_on(desk.key)

    assert stopped.outcome == "not_stable" and stopped.next == WAIT
    assert (
        stopped.text
        == still.text
        == (
            "Stopped at step submit of new-order, after 6 actions by code: the application has not settled. "
            "State: new_order. Messages: Working. Not settled yet: look again in a moment."
        )
    )
    assert len(desk.sent) == 6, "going on while it works sends nothing"
    for _ in range(40):
        desk.app.tick()
    done = await desk.runner.go_on(desk.key)

    assert done.done and done.text == "Done: new-order, 7 actions by code. Values: order=1189. State: menu."
    assert len(desk.app.orders) == 10, "the order was entered once"


# ── The time one call may take ───────────────────────────────────────────────


async def test_a_long_run_gives_control_back_between_two_steps_and_goes_on(desk_factory):
    desk = desk_factory(runner={"seconds_per_call": 2.0})
    for act in range(1, 12):
        desk.before_act[act] = lambda environment: desk.clock.advance(1.0)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    reports = [await desk.runner.confirm(desk.key, asked.request.id, by="dana")]
    while reports[-1].next == GO_ON and len(reports) < 20:
        assert not desk.sessions.in_use(desk.key)
        entries = desk.journal.entries(asked.result.run)
        assert entries[-1].kind == "stopped" and entries[-2].kind != "intent", "never in the middle of a step"
        reports.append(await desk.runner.go_on(desk.key))

    assert [r.outcome for r in reports] == ["time_up"] * 4 + ["done"]
    assert reports[0].text == (
        "Paused before step type-number of cancel-order, after 2 actions by code: the time for one call was "
        "used up. Nothing is wrong."
    )
    assert steps_sent(desk, asked.result.run) == [s["id"] for s in desk_data.CANCEL_ORDER["steps"]]
    assert desk.app.cancellations == [("1182", "the customer asked")]


async def test_a_call_always_takes_at_least_one_step(desk_factory):
    desk = desk_factory(runner={"seconds_per_call": 0.0})

    reports = [await desk.runner.start(desk.key, "order-status", {"order": "1183"})]
    while reports[-1].next == GO_ON and len(reports) < 20:
        reports.append(await desk.runner.go_on(desk.key))

    assert [r.result.actions for r in reports] == [1, 2, 3, 4, 5]
    assert reports[-1].done


# ── When it is not known whether a change took effect ────────────────────────


async def fill_in_a_new_order(model: Model) -> Any:
    """Go to the form for a new order and press the key that would enter it: a change, taken by the model."""
    await model.type("Option", "3")
    await model.press("enter")
    for name, text in (("Customer", "Ada Stone"), ("Item", "dock"), ("Quantity", "1")):
        await model.type(name, text)
    return await model.press("enter")


async def test_after_an_unknown_outcome_in_a_procedure_a_change_by_either_way_asks_first(desk):
    desk.before_act[CONFIRM_KEY] = the_line_drops
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    unknown = await desk.runner.confirm(desk.key, asked.request.id, by="dana")

    assert unknown.outcome == "outcome_unknown" and unknown.next == NOTHING
    assert unknown.text == (
        "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of "
        f"its step confirm was never seen. It was not repeated. {NOT_SETTLED}"
    )
    assert desk.stepper.unknown(desk.key) and desk.runner.waiting(desk.key) is None

    # Neither way changes anything before a person who was told agrees. Reading goes on, by the model
    # and by a procedure.
    by_code = await desk.runner.start(desk.key, "cancel-order", {"order": "1183", "reason": "another one"})
    model = Model(desk)
    assert (await model.press("escape")).acted
    by_hand = await fill_in_a_new_order(model)
    assert by_code.next == CONFIRM and by_code.request.summary == (
        told_first(OF_THE_CANCELLATION) + "Run cancel-order (order=1183, reason=another one) on order-desk. "
        "It may change data in a way that is hard to undo."
    )
    assert by_hand.outcome == APPROVAL_NEEDED
    assert by_hand.request.summary.startswith(told_first(OF_THE_CANCELLATION))
    assert len(desk.app.orders) == 9 and len(desk.app.cancellations) == 1
    assert desk.stepper.unknown(desk.key), "asking settles nothing"
    assert (await model.press("escape")).acted
    assert (await desk.runner.start(desk.key, "order-status", {"order": "1182"})).done

    # A host can still settle it itself, for a person who checked. Then a change asks as before.
    assert desk.runner.settle(desk.key, by="dana", note="order 1182 is cancelled, seen on the screen") is True
    asked_again = await desk.runner.start(
        desk.key, "cancel-order", {"order": "1183", "reason": "another one"}
    )
    assert asked_again.next == CONFIRM and not asked_again.request.summary.startswith("It is not known")
    assert desk.runner.settle(desk.key, by="dana") is False


async def test_a_session_lost_while_a_change_settled_is_told_as_not_known_and_the_next_change_asks_first(
    desk_factory,
):
    """The procedure stopped because the application was still working on the cancellation, and the
    session ended before the model went on. The model is told that it is not known, not that the run was
    ended with nothing sent twice: the cancellation may well have been made."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    working = await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    assert working.outcome == "not_stable" and len(desk.sent) == CONFIRM_KEY
    desk.opened[-1].drop()

    lost = await desk.runner.go_on(desk.key)

    assert lost.outcome == "outcome_unknown" and lost.next == NOTHING
    assert lost.text.startswith(
        "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of "
        "its step confirm was never seen. It was not repeated."
    )
    assert desk.stepper.unknown(desk.key)
    for _ in range(30):
        desk.app.tick()
    assert desk.app.cancellations == [("1182", "the customer asked")], "it was made"

    again = await desk.runner.start(desk.key, "cancel-order", {"order": "1183", "reason": "another one"})

    assert again.next == CONFIRM and again.request.summary.startswith(told_first(OF_THE_CANCELLATION))
    assert again.request.settles == OF_THE_CANCELLATION


async def test_a_change_left_to_settle_whose_session_a_look_found_gone_is_not_known(desk_factory):
    """As told, the model looks before it goes on, and the look finds the session gone. Going on opens a
    new session, which holds none of what the run did: the change's outcome is not known."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    assert (await desk.runner.confirm(desk.key, asked.request.id, by="dana")).outcome == "not_stable"
    desk.opened[-1].drop()
    assert (await desk.stepper.look(desk.key, wait=1.0)).outcome == "session_lost"

    lost = await desk.runner.go_on(desk.key)

    assert lost.outcome == "outcome_unknown" and len(desk.opened) == 2
    assert desk.stepper.unknown(desk.key) and len(desk.sent) == CONFIRM_KEY


async def test_approving_a_procedure_that_said_what_is_not_known_settles_it_and_runs_it(desk):
    desk.before_act[CONFIRM_KEY] = the_line_drops
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    assert (await Model(desk).press("escape")).acted, "back to the menu, where the procedure starts"
    again = await desk.runner.start(desk.key, "cancel-order", {"order": "1183", "reason": "another one"})
    assert again.request.settles == OF_THE_CANCELLATION

    done = await desk.runner.confirm(desk.key, again.request.id, by="dana")

    assert done.done and desk.app.cancellations == [
        ("1182", "the customer asked"),
        ("1183", "another one"),
    ]
    assert not desk.stepper.unknown(desk.key)
    settled = [e for e in desk.journal.entries(desk.stepper.record(desk.key).run) if e.kind == "settled"]
    assert [e.data["by"] for e in settled] == ["dana"] and again.request.id in settled[0].data["note"]


async def test_saying_no_to_a_procedure_that_said_what_is_not_known_settles_nothing(desk):
    desk.before_act[CONFIRM_KEY] = the_line_drops
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    again = await desk.runner.start(desk.key, "cancel-order", {"order": "1183", "reason": "another one"})

    denied = await desk.runner.confirm(desk.key, again.request.id, by="dana", approved=False)

    assert denied.outcome == "denied" and desk.stepper.unknown(desk.key)
    assert desk.app.cancellations == [("1182", "the customer asked")]


async def test_after_an_unknown_outcome_of_a_models_action_a_procedure_that_changes_data_asks_first(desk):
    model = Model(desk)
    await desk.stepper.look(desk.key)
    asked = await fill_in_a_new_order(model)
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    assert (await desk.stepper.confirm(desk.key, asked.request.id, by="dana")).outcome == OUTCOME_UNKNOWN

    held = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    assert held.next == CONFIRM and held.request.summary.startswith(told_first(OF_THE_NEW_ORDER))
    assert desk.app.cancellations == [] and desk.stepper.unknown(desk.key)


async def test_a_run_that_waits_goes_on_into_a_change_only_once_a_person_who_was_told_agrees(desk_factory):
    """The model's own change fails while a procedure waits. Going on asks first, though the procedure
    was approved: that approval was given without knowing what is not known now."""
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES))
    notice_before(desk, CONFIRM_KEY)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    model = Model(desk)
    await model.press("enter")
    by_hand = await model.press("enter")
    desk.opened[0].fail_before_send = ConnectionResetError("the line dropped")
    assert (await desk.stepper.confirm(desk.key, by_hand.request.id, by="dana")).outcome == OUTCOME_UNKNOWN

    held = await desk.runner.go_on(desk.key)

    pressed = 'it is not known whether press with key=enter on "Order desk: confirm" took effect'
    assert held.next == CONFIRM and held.request.summary.startswith(told_first(pressed))
    assert desk.app.cancellations == []

    done = await desk.runner.confirm(desk.key, held.request.id, by="dana")

    assert done.done and desk.app.cancellations == [("1182", "the customer asked")], "once"
    assert not desk.stepper.unknown(desk.key)


async def test_an_approval_given_before_an_outcome_became_unknown_starts_no_change_and_asks_again(desk):
    """The procedure waits for its approval. Meanwhile a change that the model made ends unknown."""
    model = Model(desk)
    await desk.stepper.look(desk.key)
    by_hand = await fill_in_a_new_order(model)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")
    assert (await desk.stepper.confirm(desk.key, by_hand.request.id, by="dana")).outcome == OUTCOME_UNKNOWN
    assert (await model.press("escape")).acted, "back to the menu, where the procedure starts"

    again = await desk.runner.confirm(desk.key, asked.request.id, by="dana")

    assert again.next == CONFIRM and again.request.id != asked.request.id
    assert again.request.summary.startswith(told_first(OF_THE_NEW_ORDER))
    assert desk.app.cancellations == [] and desk.stepper.unknown(desk.key), (
        "the person who agreed was not told"
    )
    assert (
        await desk.runner.confirm(desk.key, again.request.id, by="dana", approved=False)
    ).outcome == "denied", "saying no is still possible"
    assert desk.stepper.unknown(desk.key)


async def test_a_call_that_is_cancelled_during_a_change_leaves_the_conversation_knowing_it(desk):
    def cancelled(environment):
        environment.fail_after_send = asyncio.CancelledError()

    desk.before_act[CONFIRM_KEY] = cancelled
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    with pytest.raises(asyncio.CancelledError):
        await desk.runner.confirm(desk.key, asked.request.id, by="dana")

    assert desk.stepper.unknown(desk.key)
    assert desk.stepper.record(desk.key).reason == OF_THE_CANCELLATION
    held = await desk.runner.start(desk.key, "new-order", {"customer": "A", "item": "dock", "quantity": 1})
    assert held.next == CONFIRM and held.request.summary.startswith(told_first(OF_THE_CANCELLATION))


async def died_during_the_cancellation(desk_factory, tmp_path):
    """A process that was killed between sending the one destructive action and hearing back. Returns the
    desk of the process that comes after it, on the same journal and the same application."""

    def killed(environment):
        environment.fail_after_send = _ProcessDied()

    first = desk_factory(journal=FileJournal(tmp_path))
    first.before_act[CONFIRM_KEY] = killed
    asked = await first.runner.start(first.key, "cancel-order", CANCEL)
    with pytest.raises(_ProcessDied):
        await first.runner.confirm(first.key, asked.request.id, by="dana")
    assert first.kinds(asked.result.run)[-1] == "intent", "the intent was written and nothing after it"
    return desk_factory(journal=FileJournal(tmp_path), app=first.app, clock=first.clock)


@pytest.mark.parametrize(
    "first_call", ["the same procedure", "another procedure", "go on", "a read", "an approval"]
)
async def test_after_a_restart_a_half_done_change_is_said_whichever_call_comes_first(
    desk_factory, tmp_path, first_call
):
    desk = await died_during_the_cancellation(desk_factory, tmp_path)
    calls = {
        "the same procedure": lambda: desk.runner.start(desk.key, "cancel-order", CANCEL),
        "another procedure": lambda: desk.runner.start(
            desk.key, "new-order", {"customer": "Ada Stone", "item": "dock", "quantity": 1}
        ),
        "go on": lambda: desk.runner.go_on(desk.key),
        "a read": lambda: desk.runner.start(desk.key, "order-status", {"order": "1182"}),
        "an approval": lambda: desk.runner.confirm(desk.key, "a-request", by="dana"),
    }

    report = await calls[first_call]()

    assert report.outcome == "outcome_unknown"
    assert report.text.startswith(
        "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of "
        "its step confirm was never seen. It was not repeated."
    )
    assert desk.opened == [] and desk.sent == [], "the new process sent nothing"
    assert desk.stepper.unknown(desk.key) and desk.runner.waiting(desk.key) is None
    held = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    assert held.next == CONFIRM and held.request.summary.startswith(
        f"{told_first(OF_THE_CANCELLATION)}Run cancel-order (order=1182, reason=the customer asked) on order-desk."
    )
    assert desk.sent == [], "nothing is sent while the person decides"


async def test_after_a_restart_a_models_change_asks_first_and_a_host_can_still_settle_it(
    desk_factory, tmp_path
):
    desk = await died_during_the_cancellation(desk_factory, tmp_path)
    model = Model(desk)
    looked = await desk.stepper.look(desk.key)
    assert looked.state == "order", "the application is where the dead process left it"
    assert (await model.press("escape")).acted, "an action that changes nothing is possible"

    by_hand = await fill_in_a_new_order(model)

    assert by_hand.outcome == APPROVAL_NEEDED and by_hand.request.summary.startswith(
        told_first(OF_THE_CANCELLATION)
    ), "a restart words what is not known as the run that left it does"
    assert len(desk.app.orders) == 9
    assert desk.stepper.record(desk.key).reason == OF_THE_CANCELLATION

    # A person checks the application and the host settles it. The half-done run is closed for good,
    # and what was unknown does not come back when a procedure is started.
    assert desk.runner.settle(desk.key, by="dana", note="order 1182 is cancelled") is True
    assert (
        desk.executor.record(desk.key).status == "outcome_unknown" and desk.runner.waiting(desk.key) is None
    )
    asked = await model.press("enter")
    assert asked.outcome == APPROVAL_NEEDED and not asked.request.summary.startswith("It is not known")
    asked = await desk.runner.start(desk.key, "cancel-order", {"order": "1183", "reason": "another one"})
    assert asked.next == CONFIRM and not desk.stepper.unknown(desk.key)


async def test_after_a_restart_a_models_own_half_done_change_is_found(desk_factory, tmp_path):
    first = desk_factory(journal=FileJournal(tmp_path))
    asked = await fill_in_a_new_order(await _looked(first))
    first.opened[0].fail_after_send = _ProcessDied()
    with pytest.raises(_ProcessDied):
        await first.stepper.confirm(first.key, asked.request.id, by="dana")

    desk = desk_factory(journal=FileJournal(tmp_path), app=first.app, clock=first.clock)
    model = await _looked(desk)
    await model.press("escape")
    by_hand = await fill_in_a_new_order(model)
    by_code = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    found = told_first("it is not known whether an action that changes data took effect")
    assert by_hand.outcome == APPROVAL_NEEDED and by_hand.request.summary.startswith(found)
    assert by_code.next == CONFIRM and by_code.request.summary.startswith(found)
    assert len(desk.app.orders) == 10, "the order of the first process is there once, and no second one"
    entries = desk.journal.entries(desk.stepper.record(desk.key).run)
    closed = next(index for index, entry in enumerate(entries) if entry.kind == "unknown")
    assert entries[closed - 1].kind == "intent" and entries[closed - 1].data["effect"] == "write"
    assert entries[closed].data == {"why": "the process stopped during the action", "changes": True}


async def died_before_the_unknown_outcome_was_saved(desk_factory, tmp_path):
    """A process whose cancellation failed half-way, and that was killed after it wrote down that the
    outcome is not known and before it saved the record that ends the run. Returns the desk of the
    process that comes after it, on the same journal and the same application."""
    journal = FileJournal(tmp_path)
    save = journal.save

    def killed_at_the_save_after_the_entry(record):
        if [entry.kind for entry in journal.entries(record.run)][-1:] == ["unknown"]:
            raise _ProcessDied()
        save(record)

    journal.save = killed_at_the_save_after_the_entry
    first = desk_factory(journal=journal)
    first.before_act[CONFIRM_KEY] = the_line_drops
    asked = await first.runner.start(first.key, "cancel-order", CANCEL)
    with pytest.raises(_ProcessDied):
        await first.runner.confirm(first.key, asked.request.id, by="dana")
    assert first.kinds(asked.result.run)[-2:] == ["intent", "unknown"], "the entry closed the intent"
    assert first.executor.record(first.key).status == "running", "and the record does not say it"
    return desk_factory(journal=FileJournal(tmp_path), app=first.app, clock=first.clock)


@pytest.mark.parametrize("first_call", ["go on", "another procedure", "a change of the model"])
async def test_after_a_restart_an_unknown_outcome_that_was_written_down_and_not_saved_is_said_first(
    desk_factory, tmp_path, first_call
):
    """Nothing in the journal is left open here, and the record still says that the run is under way: the
    run ended as lost with "nothing was sent twice", or as abandoned, and the next change asked with
    no word of the cancellation."""
    desk = await died_before_the_unknown_outcome_was_saved(desk_factory, tmp_path)

    if first_call == "a change of the model":
        model = await _looked(desk)
        assert (await model.press("escape")).acted, "an action that changes nothing is possible"
        by_hand = await fill_in_a_new_order(model)
        assert by_hand.outcome == APPROVAL_NEEDED and by_hand.request.summary.startswith(
            told_first(OF_THE_CANCELLATION)
        )
        assert len(desk.app.orders) == 9 and len(desk.app.cancellations) == 1
    else:
        report = await (
            desk.runner.go_on(desk.key)
            if first_call == "go on"
            else desk.runner.start(desk.key, "new-order", {"customer": "A", "item": "dock", "quantity": 1})
        )
        assert report.outcome == "outcome_unknown" and report.text.startswith(
            "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the "
            "result of its step confirm was never seen. It was not repeated."
        )
        assert desk.opened == [] and desk.sent == [], "the new process sent nothing"
        assert desk.runner.waiting(desk.key) is None, "the run is over, and not as abandoned"
    assert desk.stepper.unknown(desk.key) and desk.stepper.record(desk.key).reason == OF_THE_CANCELLATION


async def _looked(desk) -> Model:
    await desk.stepper.look(desk.key)
    return Model(desk)


async def test_the_first_look_back_does_not_take_an_action_in_progress_for_one_a_dead_process_left(
    desk_factory,
):
    """While a run is in the middle of a change, its journal looks like the one a dead process leaves: an
    intent with nothing after it. This run is started with the executor itself, so nobody has looked
    back for the conversation before."""
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(seconds: float) -> None:
        reached.set()
        await release.wait()

    desk = desk_factory(app=OrderDesk(busy_ticks=1))
    original = desk.make

    def make_slow():
        environment = original()
        environment._sleep = held  # noqa: SLF001 - the test holds the environment inside its wait
        return environment

    desk.make = make_slow
    asked = await desk.start()
    running = asyncio.create_task(desk.approve(asked))
    await reached.wait()
    assert desk.kinds(asked.run)[-1] == "intent", "the cancellation is on its way and has not come back"

    unknown_meanwhile = desk.stepper.unknown(desk.key)
    busy = await asyncio.wait_for(desk.runner.go_on(desk.key), 1.0)

    assert unknown_meanwhile is False
    assert busy.outcome == BUSY and busy.text == (
        "Not done: another action of this conversation is still in progress."
    )
    release.set()
    assert (await running).status is Status.DONE and desk.stepper.unknown(desk.key) is False
    assert desk.app.cancellations == [("1182", "the customer asked")]


# ── A session that is lost ───────────────────────────────────────────────────


async def test_a_session_lost_before_anything_was_done_is_opened_again(desk):
    desk.before_act[1] = lambda environment: environment.drop()

    lost = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    assert lost.outcome == "session_lost" and lost.next == GO_ON
    assert lost.text == (
        "Stopped at step choose-find of order-status, after 0 actions by code: the session with the "
        "application was lost. Nothing was sent twice."
    )
    done = await desk.runner.go_on(desk.key)

    assert done.done and len(desk.opened) == 2


async def test_a_procedure_that_cannot_open_its_session_says_so_and_is_not_told_to_go_on(desk_factory):
    """Told to go on, a real model went on until its steps ran out: 35 calls for nothing."""
    desk = desk_factory(app=OrderDesk(users={"clerk": "changed-yesterday"}))

    stopped = await desk.runner.start(desk.key, "order-status", {"order": "1183"})

    assert stopped.outcome == "session_lost" and stopped.next == LATER
    assert stopped.text == (
        "Not started: order-status: the session could not be opened: SignOnRefused. The sign-on was refused "
        "just now and is not tried again for 600 seconds: every try counts against the account. Nothing was sent."
    )
    again = await desk.runner.go_on(desk.key)
    assert again.next == LATER and "NotTriedAgain" in again.text and len(desk.opened) == 1


async def test_a_procedure_under_way_whose_new_session_cannot_be_opened_says_where_it_stopped(desk_factory):
    """Its third step is one that a new session can take up, so the run is not ended when the session is lost."""
    steps = [{**step, "safe_to_resume": True} for step in desk_data.ORDER_STATUS["steps"]]
    desk = desk_factory(procedures=[{**desk_data.ORDER_STATUS, "steps": steps}])
    desk.before_act[3] = lambda environment: environment.drop()
    lost = await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    assert lost.outcome == "session_lost" and lost.result.actions == 2
    desk.app._users["clerk"] = "changed-meanwhile"  # noqa: SLF001
    desk.app.sign_off()  # the application ended the session that was lost

    stopped = await desk.runner.go_on(desk.key)

    assert stopped.next == LATER and stopped.text == (
        "Stopped at step type-number of order-status, after 2 actions by code: the session could not be "
        "opened: SignOnRefused. The sign-on was refused just now and is not tried again for 600 seconds: every "
        "try counts against the account. Nothing was sent twice."
    )


async def test_a_session_lost_where_no_new_one_can_take_over_ends_the_run(desk):
    desk.before_act[TYPE_COMMAND] = lambda environment: environment.drop()
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    lost = await desk.runner.confirm(desk.key, asked.request.id, by="dana")

    assert lost.outcome == "session_lost" and lost.next == NOTHING
    assert lost.text == (
        "Stopped at step type-command of cancel-order, after 4 actions by code: the session with the "
        "application was lost, and step type-command cannot be taken up in a new session. The run was ended. "
        "Nothing was sent twice. Look at the application to see what was done before you start anything again."
    )
    assert desk.runner.waiting(desk.key) is None and len(desk.opened) == 1
    assert desk.executor.record(desk.key).status == "abandoned"

    again = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    assert again.next == CONFIRM and again.result.run != asked.result.run, (
        "a new run, with an approval of its own"
    )
    assert desk.app.cancellations == []


async def test_a_run_that_paused_does_not_go_on_in_a_session_that_was_opened_since(desk_factory):
    """The run paused before its last change, the line was cut, and the model's look opened a new session.
    The application kept its own session, so the new one shows the very screen the run paused on, but it holds
    none of the run's earlier steps. The run takes that as the loss it is, as it does when it finds no
    session at all: the step is not one that a new session can take up."""
    desk = desk_factory(runner={"seconds_per_call": 2.0})
    for act in range(1, 12):
        desk.before_act[act] = lambda environment: desk.clock.advance(1.0)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    paused = await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    while paused.next == GO_ON and "before step confirm" not in paused.text:
        paused = await desk.runner.go_on(desk.key)
    assert paused.text.startswith("Paused before step confirm of cancel-order, after 8 actions by code")

    desk.sessions.get(desk.key).environment.drop()
    await desk.stepper.look(desk.key)  # says that the session was lost
    looked = await desk.stepper.look(desk.key)  # opens a new one
    assert looked.observation is not None and desk.app.screen().code == "CONFIRM"

    went_on = await desk.runner.go_on(desk.key)

    assert went_on.outcome == "session_lost" and desk.app.cancellations == []
    assert "step confirm cannot be taken up in a new session" in went_on.text


async def test_a_run_that_waits_where_no_new_session_can_take_over_is_replaced_by_the_same_start(desk):
    """The runner ends such a run the moment its session is lost. This one was run by a host with the
    executor itself, so it still waits. Starting the same procedure again must not try to go on with it."""
    desk.before_act[TYPE_COMMAND] = lambda environment: environment.drop()
    asked = await desk.start()
    lost = await desk.approve(asked)
    assert lost.status is Status.SESSION_LOST and desk.runner.waiting(desk.key) is not None

    again = await desk.runner.start(desk.key, "cancel-order", CANCEL)

    assert again.next == CONFIRM and again.result.run != asked.run, "a new run, with an approval of its own"
    assert again.note == "The run of cancel-order that had stopped at step type-command was ended. "
    assert len(desk.opened) == 1, "no session was opened to find that out"


async def test_a_new_session_that_is_not_where_the_step_expects_is_put_right_by_the_model(desk_factory):
    steps = [
        {**step, "safe_to_resume": True} if step["id"] == "type-number" else step
        for step in desk_data.ORDER_STATUS["steps"]
    ]
    desk = desk_factory(procedures=[{**desk_data.ORDER_STATUS, "steps": steps}])

    def the_application_ends_the_session(environment):
        environment.drop()
        desk.app.expire()

    desk.before_act[TYPE_NUMBER] = the_application_ends_the_session
    lost = await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    assert lost.next == GO_ON

    reopened = await desk.runner.go_on(desk.key)

    assert reopened.outcome == "session_lost" and reopened.next == PUT_RIGHT
    assert reopened.text == (
        "Stopped at step type-number of order-status, after 2 actions by code: the session with the "
        "application was lost, and a new one is open. Step type-number goes on from the state find. "
        "State: menu. Messages: Signed on as clerk."
    )
    model = Model(desk)
    await model.type("Option", "2")
    await model.press("enter")
    done = await desk.runner.go_on(desk.key)

    assert done.done and done.result.values == {"status": "open", "total": "129.00"}


# ── How long an approval holds ───────────────────────────────────────────────


async def test_an_approval_that_ran_out_does_not_cover_a_later_step(desk_factory):
    """The application takes the notice away by itself, so the run was alone all the time. Only the time
    that the approval was given for has passed."""
    desk = desk_factory(profile=Profile.model_validate(KNOWS_NOTICES), runner={"grant_seconds": 60.0})
    notice_before(desk, CONFIRM_KEY)
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    await desk.runner.confirm(desk.key, asked.request.id, by="dana")
    desk.clock.advance(61.0)
    desk.app.press("enter")

    asked_again = await desk.runner.go_on(desk.key)

    assert asked_again.next == CONFIRM and asked_again.request.step == "confirm"
    assert asked_again.request.summary == (
        "Run cancel-order (order=1182, reason=the customer asked) on order-desk. Its step confirm comes next: "
        "press, in state confirm. The screen says: Cancel order 1182 for Dana Levi? "
        "Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is hard to undo."
    )
    assert desk.app.cancellations == []

    done = await desk.runner.confirm(desk.key, asked_again.request.id, by="dana")

    assert done.done and desk.app.cancellations == [("1182", "the customer asked")]


# ── The values a run read ────────────────────────────────────────────────────


async def test_the_values_are_those_of_the_newest_run(desk):
    await desk.runner.start(desk.key, "order-status", {"order": "1183"})
    asked = await desk.runner.start(desk.key, "cancel-order", CANCEL)
    assert desk.runner.values(desk.key) == {}, "the run that waits has read nothing yet"

    await desk.runner.confirm(desk.key, asked.request.id, by="dana")

    assert desk.runner.values(desk.key) == {"refund": "147.00", "status": "cancelled"}, (
        "the total of the other order is not mixed in"
    )


def test_a_long_value_is_cut_in_the_reply():
    said = _values({"note": "x" * 200, "status": "open"})

    assert said == f"Values: note={'x' * 117}..., status=open. "
    assert _values({}) == ""


def test_the_core_imports_nothing_of_cuga_and_no_model_library():
    """Everything but the adapter runs without CUGA, so a host application can use the runner directly. Three
    modules are with the adapter: the evaluation measures the agent through it, the hosting puts it into
    the CUGA server, and the translator stands where CUGA's model stands. The dialects of the models
    that the translator speaks to are plain data, and are held to this as the rest is."""
    package = Path(__file__).resolve().parents[3] / "src" / "cuga" / "backend" / "computer_use"
    foreign = {"cuga", "langchain", "langchain_core", "langgraph", "litellm", "openai"}
    outside = []
    for path in sorted(package.rglob("*.py")):
        if path.name in ("adapter.py", "evaluation.py", "hosting.py", "translator.py"):
            continue
        for line in path.read_text().splitlines():
            found = re.match(r"\s*(?:from|import)\s+([A-Za-z_]\w*)", line)
            if found and found.group(1) in foreign:
                outside.append(f"{path.name}: {line.strip()}")

    assert outside == []
    assert (package / "runner.py").exists()
