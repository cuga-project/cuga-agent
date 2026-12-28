"""The plan tool as the adapter hands it to an agent: one more tool, behind a setting."""

from __future__ import annotations

import pytest

from .test_adapter import SECRETS, Bench, request_of

pytestmark = pytest.mark.unit

CONFIRMATION = [
    {"action": "type", "role": "field", "name": "Option", "text": "2"},
    {"action": "press", "key": "enter", "expect": "find"},
    {"action": "type", "role": "field", "name": "Order number", "text": "1182"},
    {"action": "press", "key": "enter", "expect": "order"},
    {"action": "type", "role": "field", "name": "Command", "text": "C"},
    {"action": "press", "key": "enter", "expect": "confirm"},
    {"action": "type", "role": "field", "name": "Reason", "text": "the customer asked"},
    {"action": "type", "role": "field", "name": "Confirm", "text": "YES"},
    {"action": "press", "key": "enter"},
]


@pytest.fixture
async def planner():
    made = Bench(plans=True)
    await made.use.attach(made.agent)
    yield made
    await made.use.aclose()


def test_plans_are_one_more_tool_and_only_where_the_deployment_wants_them():
    without = [tool.name for tool in Bench().use.tools()]
    tools = {tool.name: tool for tool in Bench(plans=True).use.tools()}

    assert "screen_steps" not in without
    assert list(tools) == ["screen_look", "screen_type", "screen_press", "screen_steps", "screen_confirm"]
    schema = tools["screen_steps"].args_schema.model_json_schema()
    step = schema["$defs"]["screen_step"]
    assert schema["required"] == ["steps"] and step["required"] == ["action"]
    assert list(step["properties"]) == ["action", "element", "role", "name", "text", "key", "expect"]
    assert step["properties"]["action"]["description"] == "One of: type, press."
    with_plans = Bench(plans=True).use.instructions()
    assert "take them in one call with screen_steps" in with_plans
    assert with_plans.splitlines()[1] == "You operate an application through its screens."
    assert "screen_steps" not in Bench().use.instructions()
    assert "through its screens, one action per turn." in Bench().use.instructions()


def test_an_environment_whose_action_is_called_steps_cannot_have_plans():
    from cuga.backend.computer_use import Effect
    from cuga.backend.computer_use.model import ActionSpec

    class Clashing(Bench):
        def make(self):
            environment = super().make()
            environment.actions = lambda: (ActionSpec("steps", "Climb.", (), Effect.READ),)
            return environment

    Clashing()  # without plans the name is free
    with pytest.raises(ValueError, match="clash with the adapter's own tools: steps"):
        Clashing(plans=True)


async def test_a_plan_runs_through_the_tool_and_tells_how_far_it_got(planner):
    await planner.call("screen_look")
    planner.screen()

    reply = await planner.call("screen_steps", steps=CONFIRMATION[:4])

    assert reply == (
        'Done: 4 steps. 1: type on field "Option". 2: press (find). 3: type on field "Order number". '
        "4: press (order). State: order."
    )
    assert "Screen: Order desk: order 1182" in planner.screen(), (
        "the next call is shown the screen it ended on"
    )


async def test_a_plan_that_reaches_a_change_tells_the_model_exactly_what_to_call(planner):
    await planner.call("screen_look")
    planner.screen()

    reply = await planner.call("screen_steps", steps=CONFIRMATION)

    request = planner.use.pending("conversation-1")
    assert reply.splitlines()[0].startswith(
        "Stopped at step 9 of 9, press: it needs the user's approval. Steps 1 to 8 were taken:"
    )
    assert reply.splitlines()[0].endswith(
        " The steps after it were not taken: plan them again once it is done. Call screen_confirm with the "
        "request and the summary below, copied exactly. The user is asked then."
    )
    assert reply.splitlines()[1:] == [f"request: {request.id}", f"summary: {request.summary}"]
    assert planner.app.cancellations == []

    done = await planner.call("screen_confirm", **request_of(reply))

    assert done == "Done: press. State: order. Messages: Order 1182 cancelled. Refund 147.00."
    assert planner.app.cancellations == [("1182", "the customer asked")]


async def test_a_stored_secret_is_named_in_a_plan_as_in_a_single_action():
    bench = Bench(plans=True, secrets=["password"])
    await bench.use.attach(bench.agent)
    await bench.call("screen_look")
    bench.app.sign_off()
    await bench.call("screen_look")
    bench.screen()
    sign_on = [
        {"action": "type", "role": "field", "name": "User", "text": "clerk"},
        {"action": "type", "role": "field", "name": "Password", "text": "secret:password"},
        {"action": "press", "key": "enter", "expect": "menu"},
    ]

    unknown = await bench.call("screen_steps", steps=[{**sign_on[1], "text": "secret:badge"}])
    done = await bench.call("screen_steps", steps=sign_on)

    assert unknown == "Not done: there is no stored secret named 'badge'. No step was taken."
    assert done.startswith("Done: 3 steps.") and done.endswith("State: menu. Messages: Signed on as clerk.")
    assert SECRETS["password"] not in done
    await bench.use.aclose()


async def test_a_plan_without_a_conversation_id_cannot_use_the_application():
    bench = Bench(plans=True, thread_id=None)
    await bench.use.attach(bench.agent)

    reply = await bench.call("screen_steps", steps=CONFIRMATION[:1])

    assert reply == "Not done: this agent needs a conversation id. Call invoke with a thread_id."
