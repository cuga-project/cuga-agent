"""The adapter with procedures: one tool for each, one to go on, and the same confirm tool.

The stand-in agent of ``test_adapter`` is used again. The tools are called
directly, the way CUGA's sandbox step calls them.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from cuga.backend.computer_use import Effect, Gate, GateRules, Profile
from cuga.backend.computer_use.adapter import ComputerUse, _time_for_one_call
from cuga.backend.computer_use.model import ActionSpec
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen
from tests.unit.computer_use.test_adapter import Bench, request_of

pytestmark = pytest.mark.unit

THREAD = "conversation-1"
# What the model is told after what is not known: a real model that looked at the application afterwards
# told the user that a change had failed while it was still being made.
NOT_SETTLED = (
    "The application may still be doing it, so what it shows after this does not settle it. Tell the user that "
    "it is not known, and that they should check the application. Do not say that it failed or that it was "
    "done. Before the next action that changes something, the user is asked to check it."
)
STOPPED_NEXT = (
    " Put the application right with the other tools, then call screen_continue. "
    "If that cannot be done, tell the user where it stopped."
)


def procedures(*definitions: Dict[str, Any]):
    chosen = definitions or (desk_data.CANCEL_ORDER, desk_data.ORDER_STATUS, desk_data.NEW_ORDER)
    return [desk_data.procedure(definition) for definition in chosen]


async def attached(**options: Any) -> Bench:
    """A bench with the order desk's procedures. ``options`` go to the bench."""
    bench = Bench(procedures=procedures(), **options)
    await bench.use.attach(bench.agent)
    return bench


@pytest.fixture
async def bench():
    made = await attached()
    yield made
    await made.use.aclose()


# ── What the agent is given ──────────────────────────────────────────────────


def test_there_is_one_tool_for_each_procedure_and_one_to_go_on():
    tools = {tool.name: tool for tool in Bench(procedures=procedures()).use.tools()}

    assert list(tools) == [
        "screen_look",
        "screen_type",
        "screen_press",
        "screen_run_cancel_order",
        "screen_run_order_status",
        "screen_run_new_order",
        "screen_continue",
        "screen_confirm",
    ]
    new_order = tools["screen_run_new_order"]
    assert new_order.description == (
        "Enter one new order and report its number. A procedure: code takes every step in this one call and "
        "returns the values it read."
    )
    schema = new_order.args_schema.model_json_schema()
    assert schema["required"] == ["customer", "item", "quantity"]
    assert schema["properties"]["item"] == {
        "description": "What is ordered.",
        "enum": ["cable", "dock", "keyboard", "monitor", "mouse"],
        "title": "Item",
        "type": "string",
    }
    assert schema["properties"]["quantity"]["type"] == "integer"
    assert tools["screen_continue"].args_schema.model_json_schema()["properties"] == {}
    assert all(tool.coroutine is not None for tool in tools.values())


@pytest.mark.parametrize(
    "open_early, then",
    [
        (
            False,
            "Not settled yet: look again in a moment. Call screen_look with wait_seconds, then screen_continue.",
        ),
        (
            True,
            "Not settled yet: it may still change. Call screen_continue: it waits for the application and goes on.",
        ),
    ],
)
async def test_a_procedure_that_finds_the_application_still_working_says_how_to_give_it_time(
    open_early, then
):
    """A model that has no tool to look is not sent to one: going on with the procedure is the wait."""
    bench = await attached(
        open_early=open_early, app=OrderDesk(busy_ticks=40), gate=Gate(GateRules(free=frozenset(Effect)))
    )

    stopped = await bench.call("screen_run_new_order", customer="Ada Stone", item="dock", quantity=2)

    assert stopped == (
        "Stopped at step submit of new-order, after 6 actions by code: the application has not settled. "
        f"State: new_order. Messages: Working. {then}"
    )
    for _ in range(40):
        bench.app.tick()
    done = await bench.call("screen_continue")
    assert done == "Done: new-order, 7 actions by code. Values: order=1189. State: menu."
    await bench.use.aclose()


def test_a_parameter_with_a_default_need_not_be_given():
    with_default = {
        **desk_data.ORDER_STATUS,
        "params": {"order": {"pattern": "[0-9]{4}", "default": "1183", "description": "The order number."}},
    }

    tool = next(
        t
        for t in Bench(procedures=procedures(with_default)).use.tools()
        if t.name == "screen_run_order_status"
    )

    assert "required" not in tool.args_schema.model_json_schema()


def test_the_instructions_speak_of_procedures_only_when_there_are_some():
    without = Bench().use.instructions()
    with_some = Bench(procedures=procedures()).use.instructions()

    assert "procedure" not in without
    assert with_some.startswith(without)
    assert with_some[len(without) :] == (
        "\n- The tools named screen_run_... are procedures. Code takes every step of one in a single call and "
        "gives you the values it read. When a task is what a procedure does, call the procedure and do not take "
        "its steps yourself."
        "\n- When a procedure stops before its end, its reply says where and why. Put the application right with "
        "the other tools, then call screen_continue."
    )


def test_an_action_of_the_environment_named_like_a_procedure_tool_is_refused():
    class Clashing(InMemoryTextScreen):
        def actions(self):
            return (*super().actions(), ActionSpec("continue", "Go on.", (), Effect.READ))

    def make():
        return Clashing(OrderDesk())

    with pytest.raises(ValueError, match="clash with the adapter's own tools: continue"):
        ComputerUse(environment=make, profile=desk_data.profile(), procedures=procedures())
    assert ComputerUse(environment=make, profile=desk_data.profile()).look_tool == "screen_look", (
        "without procedures there is no tool to go on, and so no clash"
    )


def test_two_procedures_whose_names_give_one_tool_name_are_refused():
    twin = {**desk_data.ORDER_STATUS, "name": "order_status"}

    with pytest.raises(ValueError, match="give the same tool name: run_order_status"):
        Bench(procedures=procedures(desk_data.ORDER_STATUS, twin))


@pytest.mark.parametrize(
    "limit, settle, expected", [(30, 5.0, 20.0), (30, 0.1, 25.0), (12, 5.0, 2.0), (4, 5.0, 1.0)]
)
def test_the_time_for_one_call_leaves_room_before_cuga_cancels_the_tool_call(
    monkeypatch, limit, settle, expected
):
    from cuga.config import settings

    monkeypatch.setattr(settings.advanced_features, "sandbox_execution_timeout", limit, raising=False)

    assert _time_for_one_call(settle) == expected


# ── Running a procedure ──────────────────────────────────────────────────────


async def test_a_procedure_that_only_reads_answers_in_one_call_and_leaves_the_newest_screen(bench):
    reply = await bench.call("screen_run_order_status", order="1183")

    assert reply == "Done: order-status, 5 actions by code. Values: status=open, total=129.00. State: menu."
    assert bench.use.values(THREAD) == {"status": "open", "total": "129.00"}
    assert "Screen: Order desk: main menu" in bench.screen(), "the session is open and no look was needed"
    assert (await bench.type("Option", "1")).startswith('Done: type on field "Option".')


async def test_a_procedure_that_changes_data_is_approved_through_the_confirm_tool(bench):
    reply = await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked")

    request = bench.use.pending(THREAD)
    assert reply == (
        "Not done: this needs the user's approval. Call screen_confirm with the request and the summary below, "
        "copied exactly. The user is asked then.\n"
        f"request: {request.id}\n"
        "summary: Run cancel-order (order=1182, reason=the customer asked) on order-desk. Its step confirm comes "
        "next: press, in state confirm. The screen says: Cancel order 1182 for Dana Levi? "
        "Filled in: Reason=the customer asked, Confirm=YES. It may change data in a way that is hard to undo."
    )
    assert request.scope == "procedure" and request.step == "confirm"
    assert bench.app.screen().code == "CONFIRM" and bench.app.cancellations == [], (
        "the change waits for the user"
    )

    done = await bench.call("screen_confirm", **request_of(reply))

    assert (
        done
        == "Done: cancel-order, 10 actions by code. Values: refund=147.00, status=cancelled. State: menu."
    )
    assert bench.app.cancellations == [("1182", "the customer asked")]
    assert bench.use.pending(THREAD) is None
    assert bench.use.values(THREAD) == {"refund": "147.00", "status": "cancelled"}


async def test_where_the_deployment_asks_first_the_request_comes_before_any_session():
    bench = await attached(gate=Gate(GateRules(procedure_approval="at_start")))

    reply = await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked")

    request = bench.use.pending(THREAD)
    assert reply == (
        "Not done: this needs the user's approval. Call screen_confirm with the request and the summary below, "
        "copied exactly. The user is asked then.\n"
        f"request: {request.id}\n"
        "summary: Run cancel-order (order=1182, reason=the customer asked) on order-desk. "
        "It may change data in a way that is hard to undo."
    )
    assert request.step is None and len(bench.use.sessions) == 0

    done = await bench.call("screen_confirm", **request_of(reply))

    assert done.startswith("Done: cancel-order, 10 actions by code.")
    assert bench.app.cancellations == [("1182", "the customer asked")]


async def test_a_procedure_that_stops_at_its_own_check_asks_the_user_nothing(bench):
    reply = await bench.call("screen_run_cancel_order", order="1184", reason="it was entered twice")

    assert reply.startswith(
        "Stopped at step open-order of cancel-order, after 4 actions by code: after step open-order: field "
        '"Status" holds "cancelled", which is not the expected value. State: order.'
    )
    assert bench.use.pending(THREAD) is None and bench.app.cancellations == []


async def test_a_summary_that_is_not_the_procedures_approves_nothing(bench):
    asked = request_of(await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked"))

    refused = await bench.call("screen_confirm", request=asked["request"], summary="Look up order 1182.")

    assert refused.startswith("Not done: the summary is not the one of this request")
    assert bench.app.cancellations == [] and bench.use.pending(THREAD) is not None


async def test_a_procedure_whose_summary_is_copied_wrongly_twice_is_given_up_and_ended(bench):
    asked = request_of(await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked"))

    await bench.call("screen_confirm", request=asked["request"], summary="Cancel order 1182.")
    given_up = await bench.call("screen_confirm", request=asked["request"], summary="Cancel the order.")
    after = await bench.call("screen_confirm", **asked)

    assert given_up.startswith(
        "Not done: the summary is again not the one of this request, so nothing was approved, and the request "
        "is given up. Do not ask for this approval again."
    )
    assert after == f"Not done: no request {asked['request']} is waiting for approval."
    assert bench.app.cancellations == [] and bench.use.pending(THREAD) is None


async def test_a_summary_without_its_last_full_stop_is_still_the_summary(bench):
    """A real model left the full stop out. The user had approved by then, nothing was approved, and the
    user was asked a second time."""
    asked = request_of(await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked"))
    assert asked["summary"].endswith(".")

    other = await bench.call(
        "screen_confirm", request=asked["request"], summary=asked["summary"] + " And 1183."
    )
    done = await bench.call("screen_confirm", request=asked["request"], summary=asked["summary"].rstrip("."))

    assert other.startswith("Not done: the summary is not the one of this request")
    assert done.startswith("Done: cancel-order")
    assert bench.app.cancellations == [("1182", "the customer asked")]


async def test_where_approvals_are_switched_off_a_procedure_that_needs_one_does_not_run():
    bench = await attached(policies_enabled=False)
    asked = request_of(await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked"))

    refused = await bench.call("screen_confirm", **asked)

    assert refused == (
        "Not done: approvals are switched off in this deployment, so an action that needs one cannot be taken. "
        "Tell the user."
    )
    assert bench.app.cancellations == [] and bench.app.orders["1182"].status == "open"
    assert bench.use.pending(THREAD) is None and bench.use.runner.waiting(bench.use.key(THREAD)) is None


async def test_parameters_that_do_not_fit_are_said_in_plain_words(bench):
    wrong_item = await bench.call("screen_run_new_order", customer="Ada Stone", item="sofa", quantity=1)
    wrong_form = await bench.call("screen_run_order_status", order="118")

    assert wrong_item == "Not done: item must be one of: cable, dock, keyboard, monitor, mouse."
    assert wrong_form == "Not done: order does not have the required form."
    assert len(bench.use.sessions) == 0


async def test_a_blocked_procedure_is_refused_without_a_request():
    bench = await attached(gate=None)
    bench.use.stepper._gate.rules = GateRules(read_only=True)  # noqa: SLF001 - a read-only deployment

    reply = await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked")

    assert reply == (
        "Not done and not allowed: the procedure may cause effects that are blocked here: destructive. "
        "Do not try it again."
    )
    assert bench.use.pending(THREAD) is None and len(bench.use.sessions) == 0


async def test_a_run_without_a_conversation_id_starts_no_procedure():
    bench = await attached(thread_id=None)
    said = "Not done: this agent needs a conversation id. Call invoke with a thread_id."

    assert await bench.call("screen_run_order_status", order="1183") == said
    assert await bench.call("screen_continue") == said
    assert len(bench.use.sessions) == 0


# ── A procedure that stops ───────────────────────────────────────────────────


async def test_a_procedure_that_stops_tells_the_model_how_to_go_on():
    bench = await attached(app=OrderDesk(notice_after_keys=2))

    stopped = await bench.call("screen_run_order_status", order="1183")

    assert stopped == (
        "Stopped at step open-find of order-status, after 2 actions by code: after step open-find the state find "
        'was expected; the application shows no known state. State: not recognised, at "Order desk: notice".'
        + STOPPED_NEXT
    )
    assert bench.screen().splitlines()[1:] == [
        "This is the screen after the last step of the procedure.",
        "Screen: Order desk: notice",
        "At: NOTICE | state: not recognised | version 3",
        "Text:",
        "Maintenance tonight at 22:00.",
        "Press enter to go on.",
    ]

    # Nobody described this screen, so even the key that leaves it needs the user's approval.
    asked = await bench.press("enter")
    assert asked.startswith("Not done: this needs the user's approval.")
    assert bench.use.pending(THREAD).scope == "action"
    assert await bench.call("screen_confirm", **request_of(asked)) == "Done: press. State: find."

    done = await bench.call("screen_continue")

    assert done == "Done: order-status, 5 actions by code. Values: status=open, total=129.00. State: menu."


async def test_a_stop_that_a_message_of_the_application_explains_is_told_as_the_outcome(bench):
    """Told only to put the application right, a real model looked an order that is not there up a second
    time in nearly every run, and in one went on until its steps ran out."""
    stopped = await bench.call("screen_run_cancel_order", order="1199", reason="the customer asked")

    assert stopped == (
        "Stopped at step open-order of cancel-order, after 4 actions by code: after step open-order the state "
        "order was expected; the application shows find. State: find. Messages: No order 1199. When that "
        "message says why this cannot be done, it is the outcome: tell the user what it says, and try nothing "
        "else for it. Otherwise put the application right with the other tools, then call screen_continue. If "
        "that cannot be done, tell the user where it stopped."
    )
    assert bench.use.pending(THREAD) is None and bench.app.cancellations == []


async def test_on_a_screen_the_profile_describes_the_model_goes_on_without_asking():
    knows_notices = {
        **desk_data.PROFILE,
        "signatures": [*desk_data.PROFILE["signatures"], {"state": "notice", "address": "NOTICE"}],
        "effects": [
            *desk_data.PROFILE["effects"],
            {"state": "notice", "action": "press", "where": {"key": "enter"}, "effect": "navigate"},
        ],
    }
    bench = await attached(app=OrderDesk(notice_after_keys=2), profile=Profile.model_validate(knows_notices))

    stopped = await bench.call("screen_run_order_status", order="1183")
    pressed = await bench.press("enter")
    done = await bench.call("screen_continue")

    assert stopped.endswith("the application shows notice. State: notice." + STOPPED_NEXT)
    assert pressed == "Done: press. State: find."
    assert done.startswith("Done: order-status, 5 actions by code.")


async def test_going_on_with_nothing_waiting_says_so(bench):
    assert await bench.call("screen_continue") == "Not done: no procedure is waiting to go on."


async def test_a_procedure_that_takes_long_pauses_between_steps_and_goes_on():
    bench = await attached(procedure_seconds=0.0)

    replies = [await bench.call("screen_run_order_status", order="1183")]
    while replies[-1].startswith("Paused") and len(replies) < 20:
        replies.append(await bench.call("screen_continue"))

    assert replies[0] == (
        "Paused before step open-find of order-status, after 1 action by code: the time for one call was used "
        "up. Nothing is wrong. Call screen_continue to go on."
    )
    assert len(replies) == 5 and replies[-1].startswith("Done: order-status, 5 actions by code.")
    assert len(bench.environments[-1].sent) == 5, "every step once"


async def test_starting_another_procedure_says_that_the_one_that_waited_was_ended():
    bench = await attached(app=OrderDesk(notice_after_keys=2))
    await bench.call("screen_run_order_status", order="1183")

    reply = await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked")

    assert reply.startswith(
        "The run of order-status that had stopped at step open-find was ended. "
        "Stopped at step choose-find of cancel-order, after 0 actions by code: step choose-find expects the "
        "state menu; the application shows no known state."
    )


# ── When an outcome is not known ─────────────────────────────────────────────


async def test_after_an_unknown_outcome_in_a_procedure_the_next_change_of_either_way_asks_first(bench):
    made = bench.make

    def make_one_that_fails_on_the_cancellation():
        environment = made()
        send = environment.act

        async def act(action, *, expected_version):
            if action.name == "press" and bench.app.screen().code == "CONFIRM":
                environment.fail_after_send = ConnectionResetError("the line dropped")
            return await send(action, expected_version=expected_version)

        environment.act = act
        return environment

    bench.use.runner._make = make_one_that_fails_on_the_cancellation  # noqa: SLF001 - the session of this run
    asked = request_of(await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked"))

    unknown = await bench.call("screen_confirm", **asked)

    assert unknown == (
        "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of "
        f"its step confirm was never seen. It was not repeated. {NOT_SETTLED}"
    )
    assert "Order 1182 cancelled. Refund 147.00" in bench.screen(), (
        "the model is shown the screen as it is now"
    )
    # Reading goes on, by a key that changes nothing and by a procedure that only reads.
    assert await bench.press("escape") == "Done: press. State: menu."
    assert (await bench.call("screen_run_order_status", order="1182")) == (
        "Done: order-status, 5 actions by code. Values: status=cancelled, total=147.00. State: menu."
    )

    held = await bench.call("screen_run_new_order", customer="Ada Stone", item="dock", quantity=1)
    assert held.startswith("Not done: this needs the user's approval.")
    assert request_of(held)["summary"].startswith(
        "It is not known whether cancel-order (order=1182, reason=the customer asked) took effect: the result of "
        "its step confirm was never seen. Check the application before you approve this: approving says that you "
        "have checked. "
    )
    assert len(bench.app.orders) == 9

    entered = await bench.call("screen_confirm", **request_of(held))

    assert entered.startswith("Done: new-order") and len(bench.app.orders) == 10
    settled = [e for e in bench.use.audit(THREAD) if e["kind"] == "settled"]
    assert [e["by"] for e in settled] == ["the user, through CUGA's approval"]


# ── The audit ────────────────────────────────────────────────────────────────


async def test_the_audit_tells_what_was_done_where_who_chose_it_and_who_allowed_it():
    """Somebody who was not there has to be able to tell from it what was changed, on which screen, whether a
    model or a procedure chose it, who agreed to it and what they had been shown, and what came back."""
    bench = await attached(secrets=["note"])
    await bench.call("screen_look")
    await bench.type("Option", "2")
    await bench.press("enter")
    await bench.call("screen_type", element=bench.element("Order number"), text="secret:note")
    await bench.press("escape")
    asked = await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked")
    await bench.call("screen_confirm", **request_of(asked))

    audit = bench.use.audit(THREAD)

    assert all(
        (e["conversation"], e["environment"], e["tenant"]) == (THREAD, "order-desk", "") for e in audit
    )
    assert [e["at"] for e in audit] == sorted(e["at"] for e in audit), "oldest first"
    assert [
        (e["chosen_by"], e["kind"]) for e in audit if e["kind"] in ("opened", "procedure", "started")
    ] == [
        ("the model", "opened"),
        ("procedure cancel-order", "started"),
    ]
    changed = [e for e in audit if e["kind"] == "intent" and e["changes"]]
    assert len(changed) == 1, "one action changed something"
    change = changed[0]
    assert (change["chosen_by"], change["step"], change["effect"], change["rule"]) == (
        "procedure cancel-order",
        "confirm",
        "destructive",
        "action_grant",
    )
    assert change["action"] == {"name": "press", "args": {"key": "enter"}}
    assert (change["state"], change["title"], change["address"]) == (
        "confirm",
        "Order desk: confirm",
        "CONFIRM",
    )
    after = next(e for e in audit if e["kind"] == "observed" and e["seq"] == change["seq"] + 1)
    assert (after["state"], after["title"]) == ("order", "Order desk: order 1182")
    assert after["messages"] == ["Order 1182 cancelled. Refund 147.00"]

    requested = next(e for e in audit if e["kind"] == "approval_requested")
    approved = next(e for e in audit if e["kind"] == "approved")
    assert requested["summary"].startswith(
        "Run cancel-order (order=1182, reason=the customer asked) on order-desk."
    )
    assert requested["summary"].endswith("It may change data in a way that is hard to undo.")
    assert (approved["request"], approved["by"]) == (
        requested["request"],
        "the user, through CUGA's approval",
    )
    assert requested["at"] <= approved["at"] <= change["at"]

    typed = next(
        e
        for e in audit
        if e["kind"] == "intent" and e["action"]["name"] == "type" and e["step"] != "type-number"
    )
    import json

    told = json.dumps(audit)
    by_its_name = '{"secret": "note"}'  # pragma: allowlist secret
    assert by_its_name in told and "kept-out-of-sight" not in told, "a secret is there by its name"
    assert typed["target"] == {"arg": "element", "role": "field", "name": "Option"}
    await bench.use.aclose()


async def test_a_refusal_that_the_host_passes_on_is_written_down_and_ends_the_request(bench):
    """CUGA ends a run that the user refused, and calls no tool. So nobody but the host can say that the user
    said no, and without it the audit would not hold the refusal."""
    asked = request_of(await bench.call("screen_run_cancel_order", order="1182", reason="the customer asked"))

    assert await bench.use.deny(THREAD, by="dana") is True

    assert bench.use.pending(THREAD) is None and bench.app.cancellations == []
    denied = [e for e in bench.use.audit(THREAD) if e["kind"] == "denied"]
    assert [(e["request"], e["by"]) for e in denied] == [(asked["request"], "dana")]
    assert await bench.call("screen_confirm", **asked) == (
        f"Not done: no request {asked['request']} is waiting for approval."
    )
    assert await bench.use.deny(THREAD, by="dana") is False, "nothing waits any more"


async def test_a_refusal_of_one_action_is_written_down_too(bench):
    asked = request_of(await bench.reach_confirm())

    assert await bench.use.deny(THREAD, by="dana") is True

    assert bench.use.pending(THREAD) is None and bench.app.cancellations == []
    assert [e["by"] for e in bench.use.audit(THREAD) if e["kind"] == "denied"] == ["dana"]
    assert (await bench.call("screen_confirm", **asked)).startswith("Not done: no request")


async def test_the_audit_of_a_conversation_that_did_nothing_is_empty(bench):
    assert bench.use.audit("nobody-was-here") == []
