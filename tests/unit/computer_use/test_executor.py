"""A procedure run by code alone, and every way it can stop.

Each test drives the order desk through the executor with no model anywhere.
The failures are the ones a run has to survive: the application is not where
the step expects it, the screen changed, it has not settled, the gate says no,
an approval is needed, the session is gone, or nobody knows whether an action
took effect.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest

from cuga.backend.computer_use import (
    Approval,
    Effect,
    Executor,
    FileJournal,
    GateRules,
    Grant,
    MemoryJournal,
    Profile,
    RunBusy,
    RunInProgress,
    StaleApproval,
    Status,
)
from cuga.backend.computer_use.executor import lost_for_good
from cuga.backend.computer_use.gate import shows_what_it_was_started_for
from cuga.backend.computer_use.journal import RunRecord, params_digest
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk

pytestmark = pytest.mark.unit

PARAMS = {"order": "1182", "reason": "the customer asked"}
# The cancel procedure sends ten actions. These are the positions of the ones the tests aim at.
OPEN_FIND, TYPE_NUMBER, OPEN_ORDER, CONFIRM = 2, 3, 4, 9


def changed(definition: Dict[str, Any], **changes: Any) -> Dict[str, Any]:
    return {**definition, **changes}


# ── The run that goes well ───────────────────────────────────────────────────


async def test_nothing_is_opened_before_the_procedure_is_approved(desk):
    result = await desk.start()

    assert result.status is Status.APPROVAL_NEEDED and not result.final
    assert result.request.scope == "procedure" and result.request.effects == ("destructive",)
    assert result.request.params == PARAMS
    assert result.reason == (
        "Run cancel-order (order=1182, reason=the customer asked) on order-desk. "
        "It may change data in a way that is hard to undo."
    )
    assert desk.opened == [] and len(desk.sessions) == 0
    assert desk.app.screen().code == "SIGNON", "the application was not touched"
    assert desk.kinds(result.run) == ["started", "approval_requested", "stopped"]


async def test_an_approved_ten_step_procedure_runs_by_code_alone(desk):
    asked = await desk.start()

    done = await desk.approve(asked)

    assert done.status is Status.DONE and done.final
    assert done.actions == 10 and len(desk.sent) == 10
    assert done.values == {"refund": "147.00", "status": "cancelled"}
    assert done.state == "menu"
    assert desk.app.orders["1182"].status == "cancelled"
    assert desk.app.cancellations == [("1182", "the customer asked")], "cancelled once, with the reason given"
    intents = desk.entries(done.run, "intent")
    assert [e.step for e in intents] == [s["id"] for s in desk_data.CANCEL_ORDER["steps"]]
    assert [e.step for e in intents if e.data["changes"]] == ["confirm"], "one step changes data"
    assert len(desk.entries(done.run, "observed")) == 10
    assert desk.kinds(done.run)[-1] == "finished"


async def test_a_procedure_that_only_reads_needs_no_approval(desk):
    done = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert done.status is Status.DONE
    assert done.values == {"status": "open", "total": "129.00"}
    assert "approval_requested" not in desk.kinds(done.run)
    assert not any(e.data["changes"] for e in desk.entries(done.run, "intent"))


async def test_a_grant_given_up_front_lets_the_run_start_at_once(desk):
    grant = Grant(
        id="given-before",
        scope="procedure",
        procedure="cancel-order",
        params_digest=params_digest(PARAMS),
        environment="order-desk",
        effects=frozenset({Effect.DESTRUCTIVE}),
        granted_by="dana",
    )

    done = await desk.start(grants=[grant])

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]
    assert desk.entries(done.run, "intent")[CONFIRM - 1].data["rule"] == "procedure_grant"


async def test_a_grant_for_other_parameters_does_not_cover_the_run(desk):
    grant = Grant(
        id="for-another-order",
        scope="procedure",
        procedure="cancel-order",
        params_digest=params_digest({"order": "1183", "reason": "the customer asked"}),
        environment="order-desk",
        effects=frozenset({Effect.DESTRUCTIVE}),
        granted_by="dana",
    )

    result = await desk.start(grants=[grant])

    assert result.status is Status.APPROVAL_NEEDED and desk.opened == []


async def test_a_new_order_is_written_once(desk):
    asked = await desk.start(desk_data.NEW_ORDER, {"customer": "Ada Stone", "item": "dock", "quantity": 2})
    assert asked.request.effects == ("write",)

    done = await desk.approve(asked)

    assert done.status is Status.DONE and done.values == {"order": "1189"}
    created = desk.app.orders["1189"]
    assert (created.customer, created.item, created.quantity) == ("Ada Stone", "dock", 2)
    assert len(desk.app.orders) == 10


# ── Parameters and definitions ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "params, problem",
    [
        ({"reason": "x"}, "order is required"),
        ({"order": "12", "reason": "x"}, "order does not have the required form"),
        ({"order": "1182", "reason": "x", "extra": "y"}, "unknown parameter extra"),
        ({"order": 1182, "reason": "x"}, "order must be text"),
    ],
)
async def test_parameters_that_do_not_fit_stop_the_run_before_anything_happens(desk, params, problem):
    result = await desk.start(params=params)

    assert result.status is Status.INVALID and problem in result.reason
    assert desk.opened == [] and desk.executor.record(desk.key) is None


async def test_a_procedure_that_names_an_unknown_state_is_refused(desk):
    steps = [
        {**desk_data.ORDER_STATUS["steps"][0], "expect": "nowhere"},
        *desk_data.ORDER_STATUS["steps"][1:],
    ]

    result = await desk.start(changed(desk_data.ORDER_STATUS, steps=steps), {"order": "1183"})

    assert result.status is Status.INVALID
    assert result.reason == "step choose-find: the profile has no state 'nowhere'"
    assert desk.opened == []


# ── The application is not where the step expects it ─────────────────────────


async def test_a_check_that_fails_stops_the_run_before_anything_is_changed(desk):
    """Order 1184 is already cancelled, so the check on its status fails after the order is opened."""
    asked = await desk.start(params={"order": "1184", "reason": "the customer asked"})

    stopped = await desk.approve(asked)

    assert stopped.status is Status.UNEXPECTED_STATE and not stopped.final
    assert stopped.step == "open-order"
    assert stopped.reason == (
        'after step open-order: field "Status" holds "cancelled", which is not the expected value'
    )
    assert stopped.state == "order", "the caller is told where the application stands"
    assert desk.app.cancellations == [] and len(desk.sent) == 4


async def test_an_unknown_order_stops_at_the_find_screen(desk):
    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "9999"})

    assert stopped.status is Status.UNEXPECTED_STATE and stopped.step == "open-order"
    assert (stopped.expected, stopped.state) == ("order", "find")
    assert stopped.observation.messages == ("No order 9999",)


async def test_a_stopped_run_goes_on_after_the_application_is_put_right(desk_factory):
    app = OrderDesk(signed_on=True)
    app.type("Option", "2")
    app.press("enter")  # somebody left the application on the find screen
    desk = desk_factory(app=app)

    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})
    assert stopped.status is Status.UNEXPECTED_STATE
    assert stopped.reason == "step choose-find expects the state menu; the application shows find"
    assert desk.sent == []

    app.press("escape")  # back to the menu
    done = await desk.resume()

    assert done.status is Status.DONE and done.values["status"] == "open"


async def test_a_step_that_cannot_find_its_target_stops(desk):
    first = desk_data.ORDER_STATUS["steps"][0]
    missing = {**first, "action": {**first["action"], "target": {"role": "field", "name": "Choice"}}}

    stopped = await desk.start(
        changed(desk_data.ORDER_STATUS, steps=[missing, *desk_data.ORDER_STATUS["steps"][1:]]),
        {"order": "1183"},
    )

    assert stopped.status is Status.UNEXPECTED_STATE
    assert stopped.reason == 'step choose-find cannot find its target: field "Choice" matches no element'
    assert desk.sent == []


# ── The screen changed ───────────────────────────────────────────────────────


async def test_a_screen_that_changed_before_an_action_is_read_again(desk):
    desk.before_act[TYPE_NUMBER] = lambda env: desk.app.announce("Maintenance at 18:00")

    done = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert done.status is Status.DONE and done.values["status"] == "open"
    refused = desk.entries(done.run, "refused")
    assert [(e.step, e.data["why"]) for e in refused] == [("type-number", "stale")]
    assert len(desk.entries(done.run, "intent")) == 6, "five steps, one of them tried twice"
    assert len(desk.sent) == 5, "and sent once"


async def test_a_screen_that_keeps_changing_stops_the_run_as_stale(desk):
    for attempt in range(3):
        desk.before_act[TYPE_NUMBER + attempt] = lambda env, n=attempt: desk.app.announce(f"Notice {n}")

    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert stopped.status is Status.STALE and stopped.step == "type-number"
    assert len(desk.sent) == 2, "the first two steps were sent, the third never"
    assert desk.sessions.get(desk.key).observation.messages == ("Notice 2",), (
        "whoever goes on is shown the screen as it is now"
    )

    done = await desk.resume()
    assert done.status is Status.DONE and len(desk.sent) == 5


# ── The application has not settled ──────────────────────────────────────────


async def test_a_busy_application_stops_the_run_and_the_action_is_not_repeated(desk_factory):
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    asked = await desk.start()

    stopped = await desk.approve(asked)

    assert stopped.status is Status.NOT_STABLE and stopped.step == "confirm"
    assert stopped.observation.stable is False and stopped.observation.messages == ("Working",)
    assert desk.app.cancellations == [], "the application is still working on it"
    assert len(desk.sent) == CONFIRM

    for _ in range(30):
        desk.app.tick()
    done = await desk.resume()

    assert done.status is Status.DONE and done.values["refund"] == "147.00"
    assert desk.app.cancellations == [("1182", "the customer asked")]
    assert [e.step for e in desk.entries(done.run, "intent")].count("confirm") == 1
    assert len(desk.sent) == 10


def ends_when_waited(environment) -> None:
    """The session ends the next time anybody waits for its screen to settle."""
    waiting = environment.wait

    async def wait(*, timeout: float) -> Any:
        environment.drop()
        return await waiting(timeout=timeout)

    environment.wait = wait


async def test_a_session_that_ends_before_a_change_has_settled_leaves_its_outcome_unknown(desk_factory):
    """The application was still working on the cancellation when the session ended. Nobody saw what
    became of it: the change may have been made, so its outcome is not known. It is not a lost session
    from which the run could be ended as if nothing had been sent."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    asked = await desk.start()
    desk.before_act[CONFIRM] = ends_when_waited

    stopped = await desk.approve(asked)

    assert stopped.status is Status.OUTCOME_UNKNOWN and stopped.step == "confirm"
    assert stopped.reason == (
        "it is not known whether the action of step confirm took effect. It was not repeated. "
        "Check the application before anything else is done."
    )
    assert len(desk.sent) == CONFIRM and len(desk.sessions) == 0
    (unknown,) = desk.entries(stopped.run, "unknown")
    assert (unknown.step, unknown.data["changes"]) == ("confirm", True)
    assert unknown.data["why"] == "the session was lost before the screen settled after the action"


async def test_a_session_lost_while_a_change_was_left_to_settle_leaves_its_outcome_unknown(desk_factory):
    """The run stopped because the application had not settled, and the session ended before the run was
    taken up again: what the change did was never seen."""
    desk = desk_factory(app=OrderDesk(busy_ticks=30))
    working = await desk.approve(await desk.start())
    assert working.status is Status.NOT_STABLE and len(desk.sent) == CONFIRM
    desk.opened[-1].drop()

    stopped = await desk.resume()

    assert stopped.status is Status.OUTCOME_UNKNOWN and stopped.step == "confirm"
    assert len(desk.sent) == CONFIRM, "nothing was sent again"


async def test_a_session_lost_after_a_step_that_changes_nothing_is_a_lost_session(desk_factory):
    """Only a change makes an outcome that matters. A session lost before the screen settled after a step
    that changes nothing is what it was before: a lost session."""
    desk = desk_factory()
    pressed = desk.app.press

    def press_and_stay_busy(key: str) -> None:
        pressed(key)
        desk.app._busy = 30  # noqa: SLF001 - the application is busy with something of its own

    desk.before_act[OPEN_FIND - 1] = lambda environment: setattr(desk.app, "press", press_and_stay_busy)
    desk.before_act[OPEN_FIND] = ends_when_waited
    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert stopped.status is Status.SESSION_LOST and stopped.step == "open-find"
    assert len(desk.sent) == OPEN_FIND, "the step's key was sent"
    assert desk.entries(stopped.run, "unknown") == []


async def test_a_session_lost_just_before_a_change_was_sent_is_a_lost_session(desk):
    """The change was about to be sent when the session turned out to be gone. Nothing was sent, so
    nothing is in doubt, though the change was written down as intended."""
    asked = await desk.start()
    desk.before_act[CONFIRM] = lambda environment: environment.drop()

    stopped = await desk.approve(asked)

    assert stopped.status is Status.SESSION_LOST and stopped.step == "confirm"
    assert len(desk.sent) == CONFIRM - 1 and desk.app.cancellations == []
    assert [e.step for e in desk.entries(stopped.run, "intent")][-1] == "confirm"
    assert desk.entries(stopped.run, "unknown") == []


async def test_a_short_busy_period_is_waited_out(desk_factory):
    desk = desk_factory(app=OrderDesk(busy_ticks=2))

    done = await desk.approve(await desk.start())

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]


# ── The gate says no ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rules, reason",
    [
        (GateRules(read_only=True), "the procedure may cause effects that are blocked here: destructive"),
        (
            GateRules(forbidden=frozenset({Effect.DESTRUCTIVE})),
            "the procedure may cause effects that are blocked here: destructive",
        ),
    ],
)
async def test_a_procedure_the_rules_block_is_refused_before_anything_is_opened(desk_factory, rules, reason):
    desk = desk_factory(rules=rules)

    result = await desk.start()

    assert result.status is Status.BLOCKED and result.final and result.reason == reason
    assert desk.opened == [] and desk.app.screen().code == "SIGNON"


async def test_a_read_only_run_still_reads(desk_factory):
    desk = desk_factory(rules=GateRules(read_only=True))

    done = await desk.start(desk_data.ORDER_STATUS, {"order": "1182"})

    assert done.status is Status.DONE and done.values["total"] == "147.00"


async def test_a_step_whose_effect_the_procedure_does_not_declare_is_blocked(desk):
    undeclared = changed(desk_data.CANCEL_ORDER, effects=["read", "navigate"])

    blocked = await desk.start(undeclared)

    assert blocked.status is Status.BLOCKED and blocked.step == "confirm"
    assert blocked.reason == (
        "step confirm would cause an effect of class destructive, which the procedure does not declare"
    )
    assert len(desk.sent) == CONFIRM - 1 and desk.app.cancellations == []
    assert "approval_requested" not in desk.kinds(blocked.run), "a blocked action is not offered for approval"


# ── An approval is needed ────────────────────────────────────────────────────


async def test_with_ask_every_write_the_changing_step_asks_on_its_own(desk_factory):
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"))

    asked = await desk.start()

    assert asked.status is Status.APPROVAL_NEEDED and asked.step == "confirm"
    request = asked.request
    assert (request.scope, request.state, request.effects) == ("action", "confirm", ("destructive",))
    assert request.action == {"name": "press", "args": {"key": "enter"}}
    assert request.observation_digest == asked.observation.digest
    assert request.summary == (
        "Step confirm of cancel-order: press, in state confirm. "
        "The screen says: Cancel order 1182 for Dana Levi? "
        "Filled in: Reason=the customer asked, Confirm=YES. "
        "It may change data in a way that is hard to undo."
    )
    assert len(desk.sent) == CONFIRM - 1 and desk.app.cancellations == []

    done = await desk.approve(asked)

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]
    assert desk.entries(done.run, "intent")[CONFIRM - 1].data["rule"] == "action_grant"
    assert desk.executor.record(desk.key).grants == [], "the approval of one action is used up by it"


async def test_an_approval_is_void_when_the_screen_changed_since_it_was_asked(desk_factory):
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"))
    asked = await desk.start()

    desk.app.announce("Order 1182 was changed by another user")
    again = await desk.approve(asked)

    assert again.status is Status.APPROVAL_NEEDED, "the approval was for a screen that is no longer there"
    assert again.request.id != asked.request.id
    assert again.request.observation_digest != asked.request.observation_digest
    assert desk.app.cancellations == []

    done = await desk.approve(again)
    assert done.status is Status.DONE and len(desk.app.cancellations) == 1


async def test_a_denied_approval_ends_the_run_and_sends_nothing(desk):
    asked = await desk.start()

    denied = await desk.resume(approval=Approval(request=asked.request.id, approved=False, by="dana"))

    assert denied.status is Status.DENIED and denied.final and denied.reason == "dana did not approve"
    assert desk.opened == [] and desk.app.cancellations == []
    assert (await desk.resume()).status is Status.DENIED, "a run that is over stays over"


async def test_an_approval_for_another_request_is_refused(desk):
    asked = await desk.start()

    with pytest.raises(StaleApproval):
        await desk.resume(approval=Approval(request="not-the-one", approved=True, by="dana"))

    still = await desk.resume()
    assert still.status is Status.APPROVAL_NEEDED and still.request.id == asked.request.id
    assert desk.opened == []


async def test_an_approval_when_nothing_is_waiting_is_refused(desk):
    asked = await desk.start()
    await desk.approve(asked)

    with pytest.raises(StaleApproval):
        await desk.resume(approval=Approval(request=asked.request.id, approved=True, by="dana"))

    assert len(desk.app.cancellations) == 1, "the old approval did not act a second time"


async def test_a_grant_that_ran_out_does_not_cover_a_later_action(desk):
    """The run is approved for a minute, stops on a failed check, and goes on after the minute is over."""
    desk.app.orders["1182"].status = "on hold"
    asked = await desk.start()
    stopped = await desk.approve(asked, valid_for=60)
    assert stopped.status is Status.UNEXPECTED_STATE and stopped.step == "open-order"

    desk.app.orders["1182"].status = "open"
    desk.clock.advance(61)
    asked_again = await desk.resume()

    assert asked_again.status is Status.APPROVAL_NEEDED and asked_again.step == "confirm"
    assert asked_again.request.scope == "procedure" and desk.app.cancellations == []
    assert asked_again.request.observation_digest is not None, "asked at the step, with its screen"

    done = await desk.approve(asked_again)

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]


# ── The session is gone ──────────────────────────────────────────────────────


async def test_a_lost_session_stops_the_run(desk):
    desk.before_act[TYPE_NUMBER] = lambda env: env.drop()

    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert stopped.status is Status.SESSION_LOST and stopped.step == "type-number"
    assert len(desk.sessions) == 0 and len(desk.sent) == 2
    assert [(e.step, e.data["why"]) for e in desk.entries(stopped.run, "refused")] == [
        ("type-number", "closed")
    ]


async def test_a_run_goes_on_from_a_safe_step_in_a_new_session(desk):
    """Typing the order number is marked as safe to take up again when the application shows the find screen."""
    steps = [
        {**s, "safe_to_resume": True} if s["id"] == "type-number" else s
        for s in desk_data.ORDER_STATUS["steps"]
    ]
    desk.before_act[TYPE_NUMBER] = lambda env: env.drop()
    stopped = await desk.start(changed(desk_data.ORDER_STATUS, steps=steps), {"order": "1183"})
    assert stopped.status is Status.SESSION_LOST and len(desk.sent) == 2

    done = await desk.resume()

    assert done.status is Status.DONE and done.values["status"] == "open"
    assert len(desk.opened) == 2, "a second session was opened"
    (resumed,) = desk.entries(done.run, "resumed_after_loss")
    assert (resumed.step, resumed.data["state"]) == ("type-number", "find")
    assert len(desk.sent) == 5, "the two steps before the loss were not sent again"


async def test_a_session_lost_before_anything_was_done_is_no_loss(desk):
    """The first step is not marked as safe here. A new session is as good as the first one all the same."""
    steps = [{k: v for k, v in s.items() if k != "safe_to_resume"} for s in desk_data.ORDER_STATUS["steps"]]
    desk.before_act[1] = lambda env: env.drop()
    stopped = await desk.start(changed(desk_data.ORDER_STATUS, steps=steps), {"order": "1183"})
    assert stopped.status is Status.SESSION_LOST

    done = await desk.resume()

    assert done.status is Status.DONE and len(desk.opened) == 2


async def test_a_session_that_cannot_be_opened_stops_the_run_and_can_be_tried_again(desk_factory, caplog):
    desk = desk_factory(app=OrderDesk(users={"clerk": "changed-yesterday"}))

    with caplog.at_level("WARNING", logger="cuga.computer_use"):
        stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert stopped.status is Status.SESSION_LOST
    assert stopped.reason == (
        "the session could not be opened: SignOnRefused. The sign-on was refused just now and is not tried "
        "again for 600 seconds: every try counts against the account"
    ), "what the chooser is told"
    assert len(desk.sessions) == 0
    # Somebody has to put it right, and is told what the environment said: in the journal, and in the log.
    (failed,) = desk.entries(stopped.run, "failed")
    assert failed.data == {"what": "open", "said": "SignOnRefused: the sign-on was refused"}
    assert [record.getMessage() for record in caplog.records] == [
        "order-desk: the session could not be opened: SignOnRefused: the sign-on was refused"
    ]

    desk.app._users["clerk"] = "open-sesame"  # noqa: SLF001 - the password is put right
    desk.clock.advance(60)
    early = await desk.resume()
    assert early.status is Status.SESSION_LOST and len(desk.opened) == 1, "not tried before its time"
    assert early.reason == (
        "the session could not be opened: NotTriedAgain. The sign-on was refused 60 seconds ago and is not "
        "tried again for another 540 seconds: every try counts against the account"
    )
    assert len(desk.entries(stopped.run, "failed")) == 1, "what was not tried did not fail"

    desk.sessions.allow(desk.key)  # the one who put it right says so
    assert (await desk.resume()).status is Status.DONE


async def test_a_run_does_not_go_on_from_an_unsafe_step_in_a_new_session(desk):
    """The application still shows the find screen, but the step is not marked as safe to take up again."""
    desk.before_act[TYPE_NUMBER] = lambda env: env.drop()
    await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    for _ in range(2):
        refused = await desk.resume()
        assert refused.status is Status.SESSION_LOST
        assert (
            refused.reason
            == "the session was lost and step type-number cannot be taken up from a new session"
        )
        assert refused.state == "find"
    assert len(desk.sent) == 2, "nothing more was sent"


# ── Nobody knows whether the action took effect ──────────────────────────────


async def test_a_failure_after_a_changing_action_was_sent_is_never_repeated(desk_factory):
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"))
    asked = await desk.start()
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")

    unknown = await desk.approve(asked)

    assert unknown.status is Status.OUTCOME_UNKNOWN and unknown.final and unknown.step == "confirm"
    assert unknown.reason == (
        "it is not known whether the action of step confirm took effect. "
        "It was not repeated. Check the application before anything else is done."
    )
    assert desk.kinds(unknown.run)[-3:] == ["intent", "unknown", "stopped"]
    assert len(desk.sent) == CONFIRM

    again = await desk.resume()
    assert again.status is Status.OUTCOME_UNKNOWN and len(desk.sent) == CONFIRM, "resuming sends nothing"
    assert len(desk.app.cancellations) == 1, "here the action had taken effect; it was not sent again"


async def test_after_an_action_that_failed_half_way_the_session_holds_the_screen_as_it_is_now(desk_factory):
    """Whoever goes on after the run, a person or a model, is shown the session's screen. It must not be
    the one from before the action."""
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"))
    asked = await desk.start()
    desk.opened[0].fail_after_send = ConnectionResetError("the line dropped")

    unknown = await desk.approve(asked)

    assert unknown.status is Status.OUTCOME_UNKNOWN
    held = desk.sessions.get(desk.key).observation
    assert held.address == "ORDER" and held.messages == ("Order 1182 cancelled. Refund 147.00",)
    (entry,) = desk.entries(unknown.run, "unknown")
    assert entry.data["said"] == "ConnectionResetError: the line dropped", (
        "on record for whoever looks into it"
    )
    assert "the line dropped" not in unknown.reason


@pytest.mark.parametrize("point", ["fail_before_send", "fail_after_send"])
async def test_a_failure_during_a_step_that_changes_no_data_is_settled_by_the_screen(desk, point):
    """Before the send the screen is unchanged, so the step is taken again. After it, the new state shows it happened."""
    desk.before_act[OPEN_FIND] = lambda env: setattr(env, point, TimeoutError("no answer"))

    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})
    assert stopped.status is Status.INTERRUPTED and stopped.step == "open-find"

    done = await desk.resume()

    assert done.status is Status.DONE and done.values["status"] == "open"
    presses = [a for a in desk.sent if a.name == "press" and a.args["key"] == "enter"]
    assert len(presses) == 2, "enter was pressed once to open the find screen and once to open the order"
    (settled,) = desk.entries(done.run, "settled")
    assert (settled.step, settled.data["happened"]) == ("open-find", point == "fail_after_send")
    assert done.actions == 5, "the step counts once, whichever way it was settled"


async def test_a_cut_short_step_that_the_screen_cannot_settle_is_handed_back(desk):
    """Typing leaves the application in the same state, and here the text did arrive: code cannot tell and stops."""
    desk.before_act[TYPE_NUMBER] = lambda env: setattr(env, "fail_after_send", TimeoutError("no answer"))
    await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    stopped = await desk.resume()

    assert stopped.status is Status.UNEXPECTED_STATE
    assert stopped.reason == "step type-number was cut short and the screen does not show whether it happened"


async def test_a_cancelled_call_during_a_changing_action_leaves_the_outcome_unknown(desk_factory):
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"))
    asked = await desk.start()
    desk.opened[0].fail_after_send = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await desk.approve(asked)

    record = desk.executor.record(desk.key)
    assert record.status == "outcome_unknown"
    assert (await desk.resume()).status is Status.OUTCOME_UNKNOWN
    assert not desk.sessions.in_use(desk.key), "the conversation is free again after the cancelled call"


class _LosesOneSave(MemoryJournal):
    """A journal whose next save after the outcome of ``step`` fails, as a full disk would make it."""

    def __init__(self, step: str, outcome: str = "observed") -> None:
        super().__init__()
        self._step, self._outcome, self._armed = step, outcome, True
        self._last = None

    def append(self, run, kind, *, at, step=None, durable=False, **data):
        self._last = (kind, step)
        return super().append(run, kind, at=at, step=step, durable=durable, **data)

    def save(self, record):
        if self._armed and self._last == (self._outcome, self._step):
            self._armed = False
            raise OSError("no space left on device")
        super().save(record)


async def test_an_action_whose_record_was_not_saved_is_not_sent_again(desk_factory):
    """The screens before and after the cancellation count as one state here, so only the journal can tell."""
    coarse = {
        **desk_data.PROFILE,
        "signatures": [s for s in desk_data.PROFILE["signatures"] if s["state"] not in ("order", "confirm")]
        + [{"state": "order", "address": {"pattern": "ORDER|CONFIRM"}}],
        "effects": [e for e in desk_data.PROFILE["effects"] if e["state"] != "confirm"]
        + [
            {"state": "order", "action": "press", "where": {"key": "enter"}, "effect": "destructive"},
        ],
    }
    steps = []
    for step in desk_data.CANCEL_ORDER["steps"]:
        step = {k: v for k, v in step.items() if k not in ("checks", "capture")}
        for name in ("expect", "then"):
            if step.get(name) == "confirm":
                step[name] = "order"
        steps.append(step)
    desk = desk_factory(journal=_LosesOneSave("confirm"))
    desk.profile = Profile.model_validate(coarse)
    asked = await desk.start(changed(desk_data.CANCEL_ORDER, steps=steps))
    assert asked.status is Status.APPROVAL_NEEDED

    with pytest.raises(OSError):
        await desk.approve(asked)
    assert desk.executor.record(desk.key).phase == "before", "the record still says the step has not acted"
    assert len(desk.sent) == CONFIRM and len(desk.app.cancellations) == 1

    done = await desk.resume()

    assert done.status is Status.DONE and done.actions == 10
    assert [e.step for e in desk.entries(done.run, "intent")].count("confirm") == 1
    assert len(desk.app.cancellations) == 1 and len(desk.sent) == 10


@pytest.mark.parametrize("call", ["resume", "abandon", "close_what_was_left"])
async def test_an_unknown_outcome_whose_record_was_not_saved_ends_the_run_and_sends_nothing(
    desk_factory, call
):
    """The entry that says the outcome is not known was written, and the save that ends the run failed. The
    confirmation still stands on the screen and the approval still holds, so only the journal can tell: the
    run went on, pressed the key, and ended as done."""
    desk = desk_factory(journal=_LosesOneSave("confirm", outcome="unknown"))
    desk.before_act[CONFIRM] = lambda environment: setattr(
        environment, "fail_before_send", ConnectionResetError("the line dropped")
    )
    asked = await desk.start()

    with pytest.raises(OSError):
        await desk.approve(asked)
    record = desk.executor.record(desk.key)
    assert (record.status, record.phase) == ("running", "before"), "the record says the step has not acted"
    assert desk.kinds(asked.run)[-2:] == ["intent", "unknown"], "and the journal says that it may have"

    found = await desk.resume() if call == "resume" else getattr(desk.executor, call)(desk.key)

    assert found is not None and found.status is Status.OUTCOME_UNKNOWN and found.step == "confirm"
    assert found.reason.startswith("it is not known whether the action of step confirm took effect.")
    assert desk.executor.record(desk.key).status == "outcome_unknown"
    assert desk.kinds(asked.run)[-3:] == ["intent", "unknown", "stopped"]
    assert len(desk.sent) == CONFIRM - 1 and desk.app.cancellations == [], "nothing was sent after it"
    assert desk.executor.abandon(desk.key) is None, "the run is over"


class _ProcessDied(BaseException):
    """Stands for the process being killed: nothing gets to handle it."""


async def test_a_process_that_died_during_a_changing_action_is_found_after_a_restart(desk_factory, tmp_path):
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"), journal=FileJournal(tmp_path))
    asked = await desk.start()
    desk.opened[0].fail_after_send = _ProcessDied()
    with pytest.raises(_ProcessDied):
        await desk.approve(asked)
    assert desk.kinds(asked.run)[-1] == "intent", "the intent was written and nothing after it"

    restarted = desk_factory(
        rules=GateRules(procedure_approval="at_every_change"),
        journal=FileJournal(tmp_path),
        app=desk.app,
        clock=desk.clock,
    )
    found = await restarted.resume(
        environment=restarted.make,
        profile=restarted.profile,
        procedure=desk_data.procedure(desk_data.CANCEL_ORDER),
    )

    assert found.status is Status.OUTCOME_UNKNOWN and found.step == "confirm"
    assert restarted.opened == [] and restarted.sent == [], "the new process sent nothing"
    assert restarted.kinds(asked.run)[-2:] == ["unknown", "stopped"]


@pytest.mark.parametrize("call", ["abandon", "close_what_was_left"])
async def test_a_run_that_a_dead_process_left_in_a_change_cannot_be_ended_quietly(
    desk_factory, tmp_path, call
):
    """Ending the run so that another can start must not lose the one thing a person has to hear."""
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"), journal=FileJournal(tmp_path))
    asked = await desk.start()
    desk.opened[0].fail_after_send = _ProcessDied()
    with pytest.raises(_ProcessDied):
        await desk.approve(asked)

    restarted = desk_factory(
        rules=GateRules(procedure_approval="at_every_change"),
        journal=FileJournal(tmp_path),
        app=desk.app,
        clock=desk.clock,
    )
    ended = getattr(restarted.executor, call)(restarted.key)

    assert ended.status is Status.OUTCOME_UNKNOWN and ended.step == "confirm"
    assert restarted.executor.record(restarted.key).status == "outcome_unknown"
    assert restarted.kinds(asked.run)[-2:] == ["unknown", "stopped"]
    assert restarted.opened == [] and restarted.executor.abandon(restarted.key) is None, "the run is over"


async def test_closing_what_was_left_does_nothing_to_a_run_that_only_waits(desk):
    asked = await desk.start()

    assert desk.executor.close_what_was_left(desk.key) is None
    assert desk.executor.record(desk.key).status == "approval_needed"
    assert (await desk.approve(asked)).status is Status.DONE


async def test_an_unknown_outcome_is_reported_before_anything_else_that_is_wrong(desk_factory, tmp_path):
    """After the restart the procedure has also changed. The person still hears about the action first."""
    desk = desk_factory(rules=GateRules(procedure_approval="at_every_change"), journal=FileJournal(tmp_path))
    asked = await desk.start()
    desk.opened[0].fail_after_send = _ProcessDied()
    with pytest.raises(_ProcessDied):
        await desk.approve(asked)
    edited = changed(desk_data.CANCEL_ORDER, description="edited while the process was down")

    restarted = desk_factory(
        rules=GateRules(procedure_approval="at_every_change"),
        journal=FileJournal(tmp_path),
        app=desk.app,
        clock=desk.clock,
    )
    for _ in range(2):
        found = await restarted.resume(
            environment=restarted.make, profile=restarted.profile, procedure=desk_data.procedure(edited)
        )
        assert found.status is Status.OUTCOME_UNKNOWN and found.step == "confirm"


async def test_a_run_waiting_for_its_first_approval_goes_on_after_a_restart(desk_factory, tmp_path):
    desk = desk_factory(journal=FileJournal(tmp_path))
    asked = await desk.start()

    restarted = desk_factory(journal=FileJournal(tmp_path), app=desk.app, clock=desk.clock)
    done = await restarted.resume(
        approval=Approval(request=asked.request.id, approved=True, by="dana"),
        environment=restarted.make,
        profile=restarted.profile,
        procedure=desk_data.procedure(desk_data.CANCEL_ORDER),
    )

    assert done.status is Status.DONE and done.run == asked.run
    assert desk.app.cancellations == [("1182", "the customer asked")]


async def test_a_procedure_that_changed_while_the_run_waited_is_refused(desk_factory, tmp_path):
    desk = desk_factory(journal=FileJournal(tmp_path))
    asked = await desk.start()
    edited = changed(desk_data.CANCEL_ORDER, description="Cancel an order. Edited while the run was waiting.")

    restarted = desk_factory(journal=FileJournal(tmp_path), app=desk.app, clock=desk.clock)
    refused = await restarted.resume(
        approval=Approval(request=asked.request.id, approved=True, by="dana"),
        environment=restarted.make,
        profile=restarted.profile,
        procedure=desk_data.procedure(edited),
    )

    assert (
        refused.status is Status.INVALID and refused.reason == "the procedure changed since this run started"
    )
    assert restarted.opened == [] and desk.app.cancellations == []


async def test_a_run_that_is_not_in_memory_needs_its_definitions_again(desk_factory, tmp_path):
    desk = desk_factory(journal=FileJournal(tmp_path))
    await desk.start()

    restarted = desk_factory(journal=FileJournal(tmp_path), app=desk.app)
    with pytest.raises(LookupError, match="give its environment, profile and procedure"):
        await restarted.resume()


# ── One thing at a time ──────────────────────────────────────────────────────


async def test_a_second_call_on_a_busy_conversation_is_refused(desk_factory):
    desk = desk_factory()
    reached, release = asyncio.Event(), asyncio.Event()

    async def held_sleep(seconds: float) -> None:
        reached.set()
        await release.wait()

    desk.app.busy_ticks = 1
    original = desk.make

    def make_slow():
        environment = original()
        environment._sleep = held_sleep  # noqa: SLF001 - the test holds the environment inside its wait
        return environment

    desk.make = make_slow
    asked = await desk.start()
    running = asyncio.create_task(desk.approve(asked))
    await reached.wait()

    with pytest.raises(RunBusy):
        await desk.resume()
    with pytest.raises(RunBusy):
        desk.executor.abandon(desk.key)

    release.set()
    assert (await running).status is Status.DONE


async def test_a_conversation_cannot_start_a_second_run_before_the_first_is_over(desk):
    waiting = await desk.start()

    with pytest.raises(RunInProgress):
        await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    abandoned = desk.executor.abandon(desk.key)
    assert abandoned.status is Status.ABANDONED and abandoned.run == waiting.run
    done = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})
    assert done.status is Status.DONE and done.run != waiting.run


async def test_two_conversations_have_two_sessions_and_two_runs(desk_factory):
    first = desk_factory()
    second = desk_factory(conversation="conversation-2", journal=first.journal)
    second.executor = Executor(
        sessions=first.sessions, journal=first.journal, gate=first.gate, clock=first.clock, settle_timeout=0.1
    )

    one, two = await asyncio.gather(
        first.executor.start(
            first.key,
            environment=first.make,
            profile=first.profile,
            procedure=desk_data.procedure(desk_data.ORDER_STATUS),
            params={"order": "1183"},
        ),
        second.executor.start(
            second.key,
            environment=second.make,
            profile=second.profile,
            procedure=desk_data.procedure(desk_data.ORDER_STATUS),
            params={"order": "1185"},
        ),
    )

    assert (one.values["total"], two.values["total"]) == ("129.00", "189.00")
    assert len(first.sessions) == 2 and one.run != two.run


# ── What is written down ─────────────────────────────────────────────────────


async def test_the_journal_names_a_secret_and_never_holds_its_value(desk_factory, tmp_path):
    steps = [dict(s) for s in desk_data.CANCEL_ORDER["steps"]]
    reason = next(s for s in steps if s["id"] == "type-reason")
    by_name = {"secret": "note"}  # pragma: allowlist secret
    reason["action"] = {**reason["action"], "args": {"text": by_name}}
    desk = desk_factory(journal=FileJournal(tmp_path))

    done = await desk.approve(await desk.start(changed(desk_data.CANCEL_ORDER, steps=steps)))

    assert done.status is Status.DONE
    assert desk.app.cancellations == [("1182", "a-reason-nobody-may-log")], "the application got the value"
    written = "".join(path.read_text() for path in tmp_path.iterdir())
    assert "a-reason-nobody-may-log" not in written and "open-sesame" not in written
    typed = next(e for e in desk.entries(done.run, "intent") if e.step == "type-reason")
    assert typed.data["action"]["args"]["text"] == {"secret": "note"}  # pragma: allowlist secret


async def test_the_intent_of_a_changing_action_is_stored_safely_before_the_action_is_sent(
    desk_factory, tmp_path
):
    journal = FileJournal(tmp_path)
    desk = desk_factory(journal=journal)
    written = []
    append = journal.append

    def watched(run, kind, *, at, step=None, durable=False, **data):
        written.append((kind, step, durable, len(desk.sent)))
        return append(run, kind, at=at, step=step, durable=durable, **data)

    journal.append = watched

    await desk.approve(await desk.start())

    intents = [w for w in written if w[0] == "intent"]
    assert ("intent", "confirm", True, CONFIRM - 1) in intents, (
        "forced to disk while the action was still unsent"
    )
    assert [w[2] for w in intents].count(True) == 1, "steps that change no data do not pay for it"
    assert ("observed", "confirm", True, CONFIRM) in written, "and so is its outcome"
    assert [w[2] for w in written if w[0] == "observed"].count(True) == 1


def test_a_durable_entry_is_forced_to_disk(tmp_path, monkeypatch):
    forced = []
    monkeypatch.setattr(
        "cuga.backend.computer_use.journal.os.fsync", lambda descriptor: forced.append(descriptor)
    )
    journal = FileJournal(tmp_path)

    journal.append("run-1", "observed", at=1.0)
    assert forced == []
    journal.append("run-1", "intent", at=2.0, durable=True)
    assert len(forced) == 1


async def test_each_part_of_a_step_is_timed(desk_factory):
    seen = []

    class Recorder:
        def span(self, name, *, step=None, **attrs):
            seen.append((name, step))
            return _Nothing()

    class _Nothing:
        def __enter__(self):
            return {}

        def __exit__(self, *exc):
            return False

    desk = desk_factory(recorder=Recorder())

    await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    for part in ("recognise", "gate", "journal", "environment"):
        assert (part, 0) in seen, f"the first step has no {part} span"
    assert ("environment", None) in seen, "opening the session is timed too"


async def test_a_run_that_is_over_frees_its_memory(desk):
    done = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})

    assert done.final and desk.executor._contexts == {}  # noqa: SLF001
    assert len(desk.sessions) == 1, "the session stays open: it belongs to the conversation, not to the run"


def test_file_journals_in_one_directory_see_the_same_run(tmp_path):
    first, second = FileJournal(tmp_path), FileJournal(tmp_path)
    first.append("run-1", "started", at=1.0)
    second.append("run-1", "intent", at=2.0, step="a", durable=True)

    assert [(e.seq, e.kind) for e in FileJournal(tmp_path).entries("run-1")] == [
        (1, "started"),
        (2, "intent"),
    ]


# ── When a person is asked about a procedure ─────────────────────────────────

AT_THE_STEP = (
    "Run cancel-order (order=1182, reason=the customer asked) on order-desk. Its step confirm comes next: "
    "press, in state confirm. The screen says: Cancel order 1182 for Dana Levi? "
    "Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is hard to undo."
)
TYPE_REASON = 7


def two_new_orders() -> Dict[str, Any]:
    """A procedure with two steps that change data: it enters the same order twice."""
    steps = [
        {**step, "id": f"{step['id']}-{turn}"} for turn in (1, 2) for step in desk_data.NEW_ORDER["steps"]
    ]
    return changed(desk_data.NEW_ORDER, name="two-new-orders", steps=steps)


ORDER = {"customer": "Ada Stone", "item": "dock", "quantity": 1}


async def test_the_person_who_is_asked_is_told_what_the_procedure_has_read_so_far(desk_factory):
    """A total, a name: what code read on the way is what the person is about to agree to."""
    steps = [dict(step) for step in desk_data.CANCEL_ORDER["steps"]]
    steps[3]["capture"] = {
        "customer": {"element": {"role": "field", "name": "Customer"}},
        "total": {"element": {"role": "field", "name": "Total"}},
    }
    desk = desk_factory(rules=GateRules())

    asked = await desk.start(changed(desk_data.CANCEL_ORDER, steps=steps))

    assert asked.status is Status.APPROVAL_NEEDED
    assert asked.request.summary == AT_THE_STEP.replace(
        "It may change", "Read so far: customer=Dana Levi, total=147.00. It may change"
    )


async def test_what_a_procedure_has_read_is_never_cut_where_nobody_sees_it(desk_factory):
    """A value is as long as the application makes it. What does not fit is told by its two ends and the
    number of characters between them: the person who agrees knows how much they were not shown."""
    steps = [dict(step) for step in desk_data.CANCEL_ORDER["steps"]]
    steps[3]["capture"] = {"customer": {"element": {"role": "field", "name": "Customer"}}}
    desk = desk_factory(rules=GateRules())
    desk.app.orders["1182"].customer = "Dana " + "x" * 300 + " Levi"

    asked = await desk.start(changed(desk_data.CANCEL_ORDER, steps=steps))

    assert asked.status is Status.APPROVAL_NEEDED
    read = asked.request.summary.partition("Read so far: ")[2].partition(". It may change")[0]
    assert read.startswith("customer=Dana xxx") and read.endswith("xxx Levi") and len(read) <= 200
    assert " [... " in read and " more characters ...] " in read


async def another_order_shows_at_the_confirmation(desk):
    """The application ends up at the confirmation of another order than the one the procedure was started
    for, whatever the reason. Here the test makes it so, just before the last field is typed into."""

    def switch(environment):
        desk.app._order = "1180"  # noqa: SLF001 - the application shows another record

    desk.before_act[TYPE_REASON + 1] = switch


async def test_where_procedures_are_vouched_for_a_screen_that_shows_another_record_is_changed_unasked(
    desk_factory,
):
    """What the next test guards against, shown first without the guard."""
    desk = desk_factory(rules=GateRules(procedure_approval="never"))
    await another_order_shows_at_the_confirmation(desk)

    await desk.start()

    assert [order for order, _reason in desk.app.cancellations] == ["1180"], (
        "not the order it was started for"
    )


async def test_a_check_asks_before_a_change_on_a_screen_that_does_not_show_the_record_it_was_started_for(
    desk_factory,
):
    desk = desk_factory(rules=GateRules(procedure_approval="never"))
    desk.gate._checks = (shows_what_it_was_started_for("order"),)  # noqa: SLF001 - a gate with one further check
    await another_order_shows_at_the_confirmation(desk)

    asked = await desk.start()

    assert asked.status is Status.APPROVAL_NEEDED and asked.step == "confirm"
    assert asked.request.summary.startswith(
        "The screen does not show order=1182, so this step asks before it changes anything. Run cancel-order"
    )
    assert "Cancel order 1180 for Noa Peretz?" in asked.request.summary, "the person sees which record it is"
    assert desk.app.cancellations == []
    assert desk.entries(asked.run, "approval_requested")[-1].data["rule"] == "screen_shows_other"

    denied = await desk.resume(approval=Approval(request=asked.request.id, approved=False, by="dana"))

    assert denied.status is Status.DENIED and desk.app.cancellations == []


async def test_the_check_says_nothing_when_the_screen_shows_the_record(desk_factory):
    desk = desk_factory(rules=GateRules(procedure_approval="never"))
    desk.gate._checks = (shows_what_it_was_started_for("order"),)  # noqa: SLF001

    done = await desk.start()

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]


async def test_asked_at_the_first_change_the_person_sees_the_screen_that_is_about_to_be_sent(desk_factory):
    desk = desk_factory(rules=GateRules())

    asked = await desk.start()

    assert asked.status is Status.APPROVAL_NEEDED and (asked.step, asked.actions) == ("confirm", 8)
    assert asked.request.scope == "procedure" and asked.request.summary == AT_THE_STEP
    assert desk.app.cancellations == [] and desk.app.screen().code == "CONFIRM"

    done = await desk.approve(asked)

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]
    assert [e.kind for e in desk.entries(done.run, "approved")] == ["approved"], "asked once"


async def test_asked_at_the_first_change_nobody_is_asked_about_a_procedure_that_stops_before_it(desk_factory):
    """Order 1184 is already cancelled, so the run stops at its check of the status."""
    desk = desk_factory(rules=GateRules())

    stopped = await desk.start(params={"order": "1184", "reason": "it was entered twice"})

    assert stopped.status is Status.UNEXPECTED_STATE and stopped.step == "open-order"
    assert desk.entries(stopped.run, "approval_requested") == [] and stopped.request is None


async def test_an_approval_given_at_a_step_is_for_the_screen_it_was_asked_on(desk_factory):
    desk = desk_factory(rules=GateRules())
    asked = await desk.start()
    desk.app.type("Reason", "another reason")  # the screen is not the one the person was shown

    asked_again = await desk.approve(asked)

    assert asked_again.status is Status.APPROVAL_NEEDED and asked_again.request.id != asked.request.id
    assert "Filled in: Reason=another reason, Confirm=YES." in asked_again.request.summary
    assert desk.app.cancellations == [], "nothing was sent on a screen nobody agreed to"
    assert desk.executor.record(desk.key).grant_after is None, "the first approval brings nothing any more"

    done = await desk.approve(asked_again)

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "another reason")]


async def test_an_approval_that_was_overtaken_by_a_new_request_cannot_be_used_later(desk_factory):
    """The person is asked about one screen, then about another, and says no to the second. Putting the
    first screen back must not bring the first approval back with it."""
    desk = desk_factory(rules=GateRules())
    asked = await desk.start()
    desk.app.type("Reason", "another reason")
    asked_again = await desk.approve(asked)
    assert asked_again.status is Status.APPROVAL_NEEDED

    desk.app.type("Reason", "the customer asked")  # the first screen again
    still_asking = await desk.resume()

    assert still_asking.status is Status.APPROVAL_NEEDED and desk.app.cancellations == []
    assert [g for g in desk.executor.record(desk.key).grants if g["scope"] == "action"] == []


@pytest.mark.parametrize(
    "mode, approvals, rules_of_the_two_changes",
    [
        ("at_start", 1, ["procedure_grant", "procedure_grant"]),
        ("at_first_change", 1, ["action_grant", "procedure_grant"]),
        ("at_every_change", 2, ["action_grant", "action_grant"]),
        ("never", 0, ["trusted_procedure", "trusted_procedure"]),
    ],
)
async def test_what_one_approval_covers_depends_on_how_the_deployment_asks(
    desk_factory, mode, approvals, rules_of_the_two_changes
):
    desk = desk_factory(rules=GateRules(procedure_approval=mode))

    result = await desk.start(two_new_orders(), ORDER)
    given = 0
    while result.status is Status.APPROVAL_NEEDED and given < 5:
        given += 1
        result = await desk.approve(result)

    assert result.status is Status.DONE and given == approvals
    assert len(desk.app.orders) == 11, "both orders were entered, each once"
    changes = [e for e in desk.entries(result.run, "intent") if e.data["changes"]]
    assert [(e.step, e.data["rule"]) for e in changes] == list(
        zip(["submit-1", "submit-2"], rules_of_the_two_changes)
    )


async def test_asked_at_the_first_change_a_run_that_could_not_open_its_session_is_not_asked_at_the_start(
    desk_factory,
):
    """The second try is a run with no action yet and no session. That alone does not make it ask first."""
    desk = desk_factory(rules=GateRules(), app=OrderDesk(users={"clerk": "changed-yesterday"}))
    stopped = await desk.start()
    assert stopped.status is Status.SESSION_LOST and stopped.request is None
    desk.app._users["clerk"] = "open-sesame"  # noqa: SLF001 - the password is put right
    desk.sessions.allow(desk.key)

    asked = await desk.resume()

    assert asked.status is Status.APPROVAL_NEEDED and (asked.step, asked.actions) == ("confirm", 8)
    assert asked.request.summary == AT_THE_STEP


async def test_where_the_deployment_vouches_for_its_procedures_nobody_is_asked(desk_factory):
    desk = desk_factory(rules=GateRules(procedure_approval="never"))

    done = await desk.start()

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]
    assert desk.entries(done.run, "approval_requested") == []


@pytest.mark.parametrize("mode", ["at_start", "at_first_change", "never"])
async def test_after_somebody_else_acted_in_the_middle_the_next_change_is_put_before_a_person(
    desk_factory, mode
):
    """The run stops at a notice. Somebody else takes the notice away. Whatever was agreed before, the
    cancellation is then asked for again, with the screen it is about to act on."""
    desk = desk_factory(rules=GateRules(procedure_approval=mode))
    desk.before_act[TYPE_REASON] = lambda environment: desk.app.interrupt("Maintenance tonight at 22:00.")
    stopped = await desk.start()
    if mode == "at_start":
        stopped = await desk.approve(stopped)
    assert stopped.status is Status.UNEXPECTED_STATE and stopped.step == "type-reason"
    desk.app.press("enter")
    desk.sessions.acted(desk.key, "chooser")  # what the stepper notes when it sends an action

    asked = await desk.resume()

    assert asked.status is Status.APPROVAL_NEEDED and asked.step == "confirm"
    assert asked.request.summary == (
        "The application was acted on in the middle of this procedure, so it asks again before it changes "
        "anything. " + AT_THE_STEP
    )
    assert desk.app.cancellations == [] and "acted_on_in_between" in desk.kinds(asked.run)

    done = await desk.approve(asked)

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]
    assert desk.executor.record(desk.key).touched is False, (
        "after the person agreed, the run is code's alone again"
    )


async def test_a_run_that_was_alone_keeps_what_was_agreed_when_it_goes_on(desk):
    """The same stop, and nobody acts: the application leaves the notice by itself."""
    desk.before_act[TYPE_REASON] = lambda environment: desk.app.interrupt("Maintenance tonight at 22:00.")
    asked = await desk.start()
    stopped = await desk.approve(asked)
    assert stopped.status is Status.UNEXPECTED_STATE
    desk.app.press("enter")

    done = await desk.resume()

    assert done.status is Status.DONE and desk.app.cancellations == [("1182", "the customer asked")]
    assert [e.kind for e in desk.entries(done.run, "approved")] == ["approved"], "asked once"


async def test_a_procedure_that_starts_after_somebody_else_acted_is_asked_once(desk_factory):
    """What somebody did before the procedure began is not the procedure's concern: it takes its own way
    from its first step. And its own actions do not count as somebody else's when it pauses and goes on."""
    desk = desk_factory(rules=GateRules())
    await desk.stepper.look(desk.key)
    field = next(e.id for e in desk.stepper.view(desk.key)[0].elements if e.name == "Option")
    assert (await desk.stepper.act(desk.key, "type", {"element": field, "text": "9"})).acted
    for act in range(2, 12):
        desk.before_act[act] = lambda environment: desk.clock.advance(1.0)

    result = await desk.start(seconds=2.0)
    approvals = pauses = 0
    while result.status in (Status.TIME_UP, Status.APPROVAL_NEEDED) and approvals + pauses < 20:
        if result.status is Status.APPROVAL_NEEDED:
            approvals += 1
            answer = Approval(request=result.request.id, approved=True, by="dana")
            result = await desk.resume(approval=answer, seconds=2.0)
        else:
            pauses += 1
            result = await desk.resume(seconds=2.0)

    assert result.status is Status.DONE and (approvals, pauses) == (1, 4)
    assert desk.app.cancellations == [("1182", "the customer asked")]
    assert "acted_on_in_between" not in desk.kinds(result.run)


async def test_what_changes_nothing_goes_on_after_somebody_else_acted(desk_factory):
    desk = desk_factory(rules=GateRules())
    desk.before_act[TYPE_NUMBER] = lambda environment: desk.app.interrupt("Maintenance tonight at 22:00.")
    stopped = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})
    assert stopped.status is Status.UNEXPECTED_STATE
    desk.app.press("enter")
    desk.sessions.acted(desk.key, "chooser")

    done = await desk.resume()

    assert done.status is Status.DONE and done.values == {"status": "open", "total": "129.00"}
    assert desk.executor.record(desk.key).touched is True and done.request is None


# ── The time one call may take ───────────────────────────────────────────────


async def test_a_call_with_a_time_gives_control_back_between_two_steps(desk):
    for act in range(1, 6):
        desk.before_act[act] = lambda environment: desk.clock.advance(1.0)

    paused = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"}, seconds=2.0)

    assert paused.status is Status.TIME_UP and not paused.final
    assert paused.reason == "the time for one call was used up"
    assert (paused.step, paused.actions) == ("type-number", 2), (
        "it stands before a step, with the last one checked"
    )
    assert desk.executor.record(desk.key).phase == "before"
    assert desk.kinds(paused.run)[-3:] == ["intent", "observed", "stopped"]

    done = await desk.resume()

    assert done.status is Status.DONE and done.actions == 5
    assert [e.step for e in desk.entries(done.run, "intent")] == [
        "choose-find",
        "open-find",
        "type-number",
        "open-order",
        "back-to-menu",
    ]


async def test_a_call_whose_time_is_already_over_still_takes_one_step(desk):
    paused = await desk.start(desk_data.ORDER_STATUS, {"order": "1183"}, seconds=0.0)

    assert paused.status is Status.TIME_UP and paused.actions == 1
    assert (await desk.resume(seconds=0.0)).actions == 2
    assert (await desk.resume()).status is Status.DONE


async def test_without_a_time_a_run_goes_to_its_end_however_long_it_takes(desk):
    for act in range(1, 6):
        desk.before_act[act] = lambda environment: desk.clock.advance(3600.0)

    assert (await desk.start(desk_data.ORDER_STATUS, {"order": "1183"})).status is Status.DONE


# ── Which run a new session can take up ──────────────────────────────────────


@pytest.mark.parametrize(
    "position, phase, lost, for_good",
    [
        (0, "before", True, False),  # nothing was done yet: a new session is as good as the old one
        (1, "before", True, True),  # open-find is not marked as safe to take up again
        (2, "before", True, False),  # type-number is, in this procedure
        (
            2,
            "after",
            True,
            True,
        ),  # the action was sent to a session that is gone: its result cannot be checked
        (2, "unsure", True, True),
        (5, "before", True, False),  # every step is done
        (1, "before", False, False),  # the session was not lost
    ],
)
def test_a_run_can_go_on_in_a_new_session_only_from_a_step_marked_as_safe(position, phase, lost, for_good):
    definition = changed(
        desk_data.ORDER_STATUS,
        steps=[
            {**step, "safe_to_resume": True} if step["id"] == "type-number" else step
            for step in desk_data.ORDER_STATUS["steps"]
        ],
    )
    steps = desk_data.procedure(definition).steps
    record = RunRecord(
        run="r",
        conversation="c",
        environment="order-desk",
        procedure="order-status",
        procedure_digest="",
        params={},
        params_digest="",
        position=position,
        phase=phase,
        lost=lost,
    )

    assert lost_for_good(record, steps) is for_good
