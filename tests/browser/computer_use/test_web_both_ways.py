"""Both ways of taking a step on the web: procedures by code and single actions that somebody chose.

The same core as on the text-screen order desk, with nothing changed in it:
the executor, the stepper, the runner, the gate and the journal. Only the
environment, the profile and the procedures are the web's. No model and no CUGA
are involved: the tests play the part of the model.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import pytest

from cuga.backend.computer_use import (
    Effect,
    Executor,
    Gate,
    GateRules,
    MemoryJournal,
    Profile,
    Runner,
    SessionKey,
    SessionRegistry,
    Status,
    Stepper,
)
from cuga.backend.computer_use.draft import draft_procedure
from cuga.backend.computer_use.procedure import Procedure
from cuga.backend.computer_use.runner import CONFIRM, PUT_RIGHT, WAIT
from cuga.backend.computer_use.stepper import ACTED, APPROVAL_NEEDED
from cuga.backend.computer_use.testing import web_desk_profile as web_data
from cuga.backend.computer_use.testing.web_desk import WebOrderDesk
from cuga.backend.computer_use.web import WebEnvironment

from .conftest import Web, element

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

CANCEL = {"order": "1182", "reason": "the customer asked"}

# A deployment that has described the notice: it is a page like any other, and its button only leaves it.
KNOWS_NOTICES: Dict[str, Any] = {
    **web_data.PROFILE,
    "signatures": [
        *web_data.PROFILE["signatures"],
        {"state": "notice", "address": {"pattern": ".*/notice\\?.*"}},
    ],
    "effects": [
        *web_data.PROFILE["effects"],
        {
            "state": "notice",
            "action": "click",
            "target": {"role": "button", "name": "Continue"},
            "effect": "navigate",
        },
    ],
}


@dataclass
class WebDesk:
    """One conversation at the web order desk, with everything a test needs to look inside."""

    app: WebOrderDesk
    sessions: SessionRegistry
    journal: MemoryJournal
    stepper: Stepper
    runner: Runner
    key: SessionKey

    def page(self):
        observation, _state = self.stepper.view(self.key)
        return observation

    async def click(self, role: str, name: str):
        return await self.stepper.act(self.key, "click", {"element": element(self.page(), role, name)})

    async def type(self, name: str, text: str):
        return await self.stepper.act(
            self.key, "type", {"element": element(self.page(), "field", name), "text": text}
        )

    def steps(self, run: str):
        return [entry.step for entry in self.journal.entries(run) if entry.kind == "intent"]


def desk(
    web: Web,
    *,
    rules: Optional[GateRules] = None,
    profile: Optional[Dict[str, Any]] = None,
    app: Optional[WebOrderDesk] = None,
    procedures: Optional[list] = None,
    patience: float = 5.0,
    **environment: Any,
) -> WebDesk:
    """``patience`` is how long the runtime waits for a page to settle before it stops and says so."""
    app = app if app is not None else web.app()
    known = Profile.model_validate(profile or web_data.PROFILE)
    sessions, journal, gate = SessionRegistry(), MemoryJournal(), Gate(rules)
    make = web.factory(app, **environment)
    stepper = Stepper(
        sessions=sessions,
        journal=journal,
        gate=gate,
        profile=known,
        environment=make,
        settle_timeout=patience,
    )
    offered = (
        procedures
        if procedures is not None
        else [web_data.CANCEL_ORDER, web_data.ORDER_STATUS, web_data.NEW_ORDER]
    )
    runner = Runner(
        executor=Executor(sessions=sessions, journal=journal, gate=gate, settle_timeout=patience),
        stepper=stepper,
        profile=known,
        environment=make,
        procedures=[web_data.procedure(definition) for definition in offered],
    )
    return WebDesk(
        app, sessions, journal, stepper, runner, SessionKey("", "conversation-1", "web-order-desk")
    )


# ── Procedures by code ───────────────────────────────────────────────────────


async def test_a_procedure_that_only_reads_runs_by_code_and_gives_its_values(web):
    made = desk(web)

    report = await made.runner.start(made.key, "order-status", {"order": "1183"})

    assert report.done and report.text == (
        "Done: order-status, 4 actions by code. Values: status=open, total=129.00. State: menu."
    )
    assert made.steps(report.result.run) == ["open-find", "type-number", "open-order", "back-to-menu"]


async def test_a_procedure_that_changes_data_shows_the_page_it_is_about_to_send_and_asks_once(web):
    made = desk(web)

    asked = await made.runner.start(made.key, "cancel-order", CANCEL)

    assert asked.next == CONFIRM and asked.request.step == "confirm"
    assert asked.request.summary == (
        "Run cancel-order (order=1182, reason=the customer asked) on web-order-desk. Its step confirm comes "
        'next: click on button "Cancel the order", in state confirm. The screen says: Cancel order 1182 for '
        "Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is "
        "hard to undo."
    )
    assert made.app.cancellations == [], "the form is filled in and not sent"

    done = await made.runner.confirm(made.key, asked.request.id, by="dana")

    assert done.done and done.text == (
        "Done: cancel-order, 8 actions by code. Values: refund=147.00, status=cancelled. State: menu."
    )
    assert made.app.cancellations == [("1182", "the customer asked")], "cancelled once"
    assert [r for r in made.app.requests if r[0] == "POST" and r[1].endswith("/cancel")] == [
        ("POST", "/orders/1182/cancel")
    ]


async def test_a_new_order_is_entered_once(web):
    made = desk(web, rules=GateRules(procedure_approval="never"))

    done = await made.runner.start(
        made.key, "new-order", {"customer": "Ada Stone", "item": "dock", "quantity": 2}
    )

    assert done.done and done.result.values == {"order": "1189"}
    assert made.app.orders["1189"].total == "258.00" and len(made.app.orders) == 10


async def test_a_procedure_stops_at_its_own_check_and_asks_nobody(web):
    made = desk(web)

    stopped = await made.runner.start(made.key, "cancel-order", {"order": "1184", "reason": "entered twice"})

    assert stopped.outcome == "unexpected_state" and stopped.request is None
    assert stopped.text == (
        "Stopped at step open-order of cancel-order, after 3 actions by code: after step open-order: field "
        '"Status" holds "cancelled", which is not the expected value. State: order.'
    )
    assert made.app.cancellations == []


async def test_an_order_that_does_not_exist_stops_at_the_find_page_with_its_message(web):
    made = desk(web)

    stopped = await made.runner.start(made.key, "order-status", {"order": "9999"})

    assert stopped.text == (
        "Stopped at step open-order of order-status, after 3 actions by code: after step open-order the state "
        "order was expected; the application shows find. State: find. Messages: No order 9999."
    )


async def test_a_server_that_takes_a_moment_is_waited_for(web):
    made = desk(
        web, rules=GateRules(procedure_approval="never"), app=web.app(busy_seconds=0.6), settle_timeout=0.2
    )

    done = await made.runner.start(
        made.key, "new-order", {"customer": "Ada Stone", "item": "dock", "quantity": 2}
    )

    assert done.done and done.result.values == {"order": "1189"}, (
        "the page was not settled, and the wait was enough"
    )


async def test_a_procedure_goes_on_when_one_reading_of_its_page_takes_long(web, monkeypatch):
    """Once in thirty runs through the chat page a procedure stopped at a step: "the page is on its way to
    another one: wait for it". The page was there. One reading of it had taken longer than a quarter of a
    second, the action of the step was refused, and code that runs a procedure does not choose again."""
    made = desk(web, rules=GateRules(procedure_approval="never"))
    read_page, act = WebEnvironment._read_page, WebEnvironment.act  # noqa: SLF001 - the reading itself
    told = {"actions": 0, "slow": False}

    async def slowly(self, number, given):
        if told["slow"]:
            told["slow"] = False
            await asyncio.sleep(0.5)
        return await read_page(self, number, given)

    async def counted(self, action, *, expected_version):
        told["actions"] += 1
        told["slow"] = told["actions"] == 3  # the reading that the third action is held against
        return await act(self, action, expected_version=expected_version)

    monkeypatch.setattr(WebEnvironment, "_read_page", slowly)
    monkeypatch.setattr(WebEnvironment, "act", counted)

    done = await made.runner.start(
        made.key, "new-order", {"customer": "Ada Stone", "item": "dock", "quantity": 2}
    )

    assert told["actions"] >= 3 and not told["slow"], "the reading before the third action took its time"
    assert done.done and done.result.values == {"order": "1189"}
    assert [r for r in made.app.requests if r == ("POST", "/new")] == [("POST", "/new")], "sent once"


async def test_a_server_that_takes_longer_than_the_wait_stops_the_run_and_the_change_is_made_once(web):
    made = desk(
        web,
        rules=GateRules(procedure_approval="never"),
        app=web.app(busy_seconds=1.2),
        settle_timeout=0.2,
        patience=0.2,
    )

    stopped = await made.runner.start(
        made.key, "new-order", {"customer": "Ada Stone", "item": "dock", "quantity": 2}
    )

    assert stopped.outcome == "not_stable" and stopped.next == WAIT and stopped.result.step == "submit"
    done = stopped
    deadline = time.monotonic() + 10
    while done.outcome == "not_stable" and time.monotonic() < deadline:
        done = await made.runner.go_on(made.key)

    assert done.done and done.result.values == {"order": "1189"}
    assert [r for r in made.app.requests if r == ("POST", "/new")] == [("POST", "/new")], "sent once"


async def test_a_lost_session_goes_on_from_a_safe_step_in_a_new_one(web):
    made = desk(web, rules=GateRules(procedure_approval="never"))
    started = await made.runner.start(made.key, "order-status", {"order": "1183"})
    assert started.done
    made.sessions.get(made.key).environment.drop()

    lost = await made.runner.start(made.key, "order-status", {"order": "1185"})
    again = await made.runner.go_on(made.key)

    assert lost.outcome == "session_lost"
    assert again.done and again.result.values == {"status": "open", "total": "189.00"}


# ── Single actions that somebody chose ───────────────────────────────────────


async def test_a_model_walks_through_the_pages_one_action_at_a_time(web):
    made = desk(web)
    looked = await made.stepper.look(made.key)

    replies = [
        (await made.click("link", "Find an order")).text,
        (await made.type("Order number", "1183")).text,
        (await made.click("button", "Find")).text,
    ]

    assert looked.text == "Shown. State: menu. Messages: Signed on as clerk."
    assert replies == [
        'Done: click on link "Find an order". State: find.',
        'Done: type on field "Order number". State: find.',
        'Done: click on button "Find". State: order.',
    ]
    assert [e.value for e in made.page().elements if e.name in ("Status", "Total")] == ["129.00", "open"]


async def test_a_button_that_changes_data_waits_for_approval_and_a_link_does_not(web):
    made = desk(web)
    await made.stepper.look(made.key)
    for kind, argument in (
        ("click", ("link", "Find an order")),
        ("type", ("Order number", "1182")),
        ("click", ("button", "Find")),
        ("click", ("link", "Cancel this order")),
        ("type", ("Reason", "the customer asked")),
        ("type", ("Confirm", "YES")),
    ):
        result = await (made.click(*argument) if kind == "click" else made.type(*argument))
        assert result.outcome == ACTED, (argument, result.text)

    asked = await made.click("button", "Cancel the order")

    assert asked.outcome == APPROVAL_NEEDED and asked.effect is Effect.DESTRUCTIVE
    assert asked.request.summary == (
        'On "Order desk: confirm" (confirm): click on "Cancel the order". The screen says: Cancel order 1182 '
        "for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that "
        "is hard to undo."
    )
    assert made.app.cancellations == []

    done = await made.stepper.confirm(made.key, asked.request.id, by="dana")

    assert done.text == (
        'Done: click on button "Cancel the order". State: order. Messages: Order 1182 cancelled. Refund 147.00.'
    )
    assert made.app.cancellations == [("1182", "the customer asked")]


async def test_a_link_that_turns_a_page_says_what_the_page_now_shows(web):
    made = desk(web)
    await made.stepper.look(made.key)
    await made.click("link", "List orders")

    turned = await made.click("link", "Next page")

    assert (
        turned.text == 'Done: click on link "Next page". The screen now says: "Page 2 of 3". State: orders.'
    )


async def test_on_a_page_nobody_described_a_click_asks_and_typing_does_not(web):
    without_find = {
        **web_data.PROFILE,
        "signatures": [s for s in web_data.PROFILE["signatures"] if s["state"] != "find"],
        "effects": [e for e in web_data.PROFILE["effects"] if e["state"] != "find"],
    }
    made = desk(web, profile=without_find, procedures=[])
    await made.stepper.look(made.key)
    arrived = await made.click("link", "Find an order")

    typed = await made.type("Order number", "1182")
    asked = await made.click("button", "Find")

    assert (
        arrived.text
        == 'Done: click on link "Find an order". State: not recognised, at "Order desk: find an order".'
    )
    assert typed.outcome == ACTED
    assert asked.outcome == APPROVAL_NEEDED and asked.effect is Effect.WRITE


# ── Both ways in one run ─────────────────────────────────────────────────────


async def test_a_notice_stops_the_procedure_and_after_the_model_left_it_the_change_is_asked_for(web):
    """The notice comes in place of the page of the order. The profile describes it, so the model leaves
    it without asking. The model has acted, so the cancellation is put before the user with its page."""
    made = desk(web, profile=KNOWS_NOTICES, app=web.app(notice_after_pages=3))

    stopped = await made.runner.start(made.key, "cancel-order", CANCEL)

    assert stopped.outcome == "unexpected_state" and stopped.next == PUT_RIGHT
    assert stopped.text == (
        "Stopped at step open-order of cancel-order, after 3 actions by code: after step open-order the state "
        "order was expected; the application shows notice. State: notice."
    )
    left = await made.click("button", "Continue")
    asked = await made.runner.go_on(made.key)

    assert left.text == 'Done: click on button "Continue". State: order.'
    assert asked.next == CONFIRM and asked.request.summary.startswith(
        "The application was acted on in the middle of this procedure, so it asks again before it changes "
        "anything. Run cancel-order (order=1182, reason=the customer asked) on web-order-desk."
    )
    assert made.app.cancellations == []

    done = await made.runner.confirm(made.key, asked.request.id, by="dana")

    assert done.done and made.app.cancellations == [("1182", "the customer asked")]
    assert made.steps(done.result.run).count("open-order") == 1, (
        "the step that met the notice was not taken twice"
    )


async def test_a_model_cannot_point_an_approved_procedure_at_another_record(web):
    """The sequence that showed the fault on the text screens, on the web. The procedure for order 1182 is
    approved and stops at a notice, after its own checks of the order. The model walks to the confirmation
    of order 1180 with links, a search and typing, none of which needs approval."""
    made = desk(
        web,
        profile=KNOWS_NOTICES,
        rules=GateRules(procedure_approval="at_start"),
        app=web.app(notice_after_pages=4),
    )
    asked = await made.runner.start(made.key, "cancel-order", CANCEL)
    stopped = await made.runner.confirm(made.key, asked.request.id, by="dana")
    assert stopped.outcome == "unexpected_state" and stopped.result.step == "ask-to-cancel"
    for kind, argument in (
        ("click", ("button", "Continue")),
        ("click", ("link", "Back to the order")),
        ("click", ("link", "Menu")),
        ("click", ("link", "Find an order")),
        ("type", ("Order number", "1180")),
        ("click", ("button", "Find")),
        ("click", ("link", "Cancel this order")),
    ):
        result = await (made.click(*argument) if kind == "click" else made.type(*argument))
        assert result.outcome == ACTED, (argument, result.text)
    assert made.page().body.startswith("Cancel order 1180 for Noa Peretz?")

    asked_again = await made.runner.go_on(made.key)

    assert made.app.cancellations == [], "nothing was cancelled"
    assert asked_again.next == CONFIRM and asked_again.request.step == "confirm"
    assert "The screen says: Cancel order 1180 for Noa Peretz?" in asked_again.request.summary, (
        "the user is shown the record that the step would act on"
    )

    denied = await made.runner.confirm(made.key, asked_again.request.id, by="dana", approved=False)

    assert denied.outcome == "denied"
    assert made.app.orders["1180"].status == "open" and made.app.orders["1182"].status == "open"


async def test_the_status_of_a_run_is_what_the_executor_says(web):
    made = desk(web)

    asked = await made.runner.start(made.key, "cancel-order", CANCEL)

    assert asked.result.status is Status.APPROVAL_NEEDED and asked.result.actions == 6


# ── From a run that somebody took step by step to a procedure ────────────────


async def test_a_web_application_that_nobody_described_gets_a_profile_and_a_procedure_from_one_run(web):
    """Level 1: the address and the sign-on, and nothing else. Every click asks, because no state is known.
    The run is recorded. From it come a signature for every page and a procedure, and the next order is
    cancelled by code on those: one approval, at the click that changes data."""
    nothing_known = {"name": "web-order-desk", "kind": "web", "signatures": []}
    recorded = desk(web, profile=nothing_known, procedures=[])
    await recorded.stepper.look(recorded.key)
    asked_for = 0
    for role, name, text in (
        ("link", "Find an order", None),
        ("field", "Order number", "1182"),
        ("button", "Find", None),
        ("link", "Cancel this order", None),
        ("field", "Reason", "the customer asked"),
        ("field", "Confirm", "YES"),
        ("button", "Cancel the order", None),
    ):
        result = await (recorded.type(name, text) if text is not None else recorded.click(role, name))
        if result.request is not None:
            asked_for += 1
            result = await recorded.stepper.confirm(recorded.key, result.request.id, by="dana")
        assert result.acted, result.text
    assert asked_for == 4, "every click asked: nothing was known about this application"
    run = recorded.stepper.record(recorded.key).run

    draft = draft_procedure(
        recorded.journal.entries(run),
        name="cancel-an-order",
        parameters={"order": "1182", "reason": "the customer asked"},
    )

    assert [signature["state"] for signature in draft.signatures] == [
        "menu",
        "find",
        "orders-n",
        "orders-n-cancel",
    ]
    assert draft.signatures[2] == {
        "state": "orders-n",
        "address": {"pattern": r"https?://[^/]+/orders/[0-9]+(\?.*)?"},
    }
    assert [(step["expect"], step.get("then")) for step in draft.procedure["steps"]] == [
        ("menu", "find"),
        ("find", None),
        ("find", "orders-n"),
        ("orders-n", "orders-n-cancel"),
        ("orders-n-cancel", None),
        ("orders-n-cancel", None),
        ("orders-n-cancel", "orders-n"),
    ]
    assert draft.procedure["steps"][-1]["checks"] == [
        {"message": {"pattern": r"Order\ ${order}\ cancelled\.\ Refund\ [0-9]+\.[0-9]+"}}
    ]

    drafted_profile = {"name": "web-order-desk", "kind": "web", "signatures": draft.signatures}
    again = desk(web, profile=drafted_profile, procedures=[])
    again.runner = Runner(
        executor=Executor(sessions=again.sessions, journal=again.journal, gate=Gate(), settle_timeout=5.0),
        stepper=again.stepper,
        profile=Profile.model_validate(drafted_profile),
        environment=web.factory(again.app),
        procedures=[Procedure.model_validate(draft.procedure)],
    )
    asked = await again.runner.start(
        again.key, "cancel-an-order", {"order": "1183", "reason": "ordered twice"}
    )
    assert asked.next == CONFIRM and again.app.cancellations == [], asked.text
    done = await again.runner.confirm(again.key, again.runner.pending(again.key).id, by="dana")

    assert done.done, done.text
    assert again.app.cancellations == [("1183", "ordered twice")]
    assert recorded.app.cancellations == [("1182", "the customer asked")]
