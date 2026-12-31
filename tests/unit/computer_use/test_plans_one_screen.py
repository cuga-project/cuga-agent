"""Several actions in one call, for the screen that is shown and no other.

The chooser has seen one screen. With ``ahead=False`` every step has to be for that screen: it
names its element by the id the screen gave it, and the steps after one that leads to another
screen are not taken. These tests play the part of the model. No model and no CUGA are involved.
"""

from __future__ import annotations

import pytest

from cuga.backend.computer_use import Profile
from cuga.backend.computer_use.stepper import ACTED, APPROVAL_NEEDED, REFUSED
from cuga.backend.computer_use.testing.text_screen import Screen, ScreenField

from .test_adapter import Bench
from .test_plans import TO_THE_ORDER, pressed, shown, typed

pytestmark = pytest.mark.unit


def the_id(observation, name):
    (found,) = [element.id for element in observation.elements if element.name == name]
    return found


def typed_at(observation, name, text):
    return {"action": "type", "element": the_id(observation, name), "text": text}


async def test_the_fields_of_the_screen_that_is_shown_are_filled_in_and_sent_in_one_call(desk):
    await shown(desk)
    await desk.stepper.plan(desk.key, [*TO_THE_ORDER, typed("Command", "C"), pressed(expect="confirm")])
    confirm = await shown(desk)
    plan = [typed_at(confirm, "Reason", "the customer asked"), typed_at(confirm, "Confirm", "YES"), pressed()]

    asked = await desk.stepper.plan(desk.key, plan, ahead=False)

    assert asked.outcome == APPROVAL_NEEDED and asked.request is not None
    assert asked.text.startswith(
        "Stopped at step 3 of 3, press: it needs the user's approval. Steps 1 to 2 were taken:"
    )
    assert desk.app.cancellations == []
    taken = await desk.stepper.confirm(desk.key, asked.request.id, by="dana")
    assert taken.acted and desk.app.cancellations == [("1182", "the customer asked")]


async def test_a_step_that_leads_to_another_screen_is_the_last_one_that_is_taken(desk):
    menu = await shown(desk)
    plan = [typed_at(menu, "Option", "2"), pressed(), pressed()]

    stopped = await desk.stepper.plan(desk.key, plan, ahead=False)

    assert stopped.outcome == REFUSED and stopped.state == "find"
    assert stopped.text == (
        "Stopped at step 3 of 3, press: a step before it led to another screen: choose the steps from here "
        "on on the screen that is shown now. Steps 1 to 2 were taken: 1: type on field \"Option\". 2: press "
        "(find). State: find."
    )
    assert len(desk.sent) == 2, "the key was not pressed on a screen that the chooser never saw"


async def test_an_id_of_the_screen_that_was_shown_is_not_taken_on_the_screen_after_it(desk):
    menu = await shown(desk)
    plan = [typed_at(menu, "Option", "2"), pressed(), typed_at(menu, "Option", "1182")]

    stopped = await desk.stepper.plan(desk.key, plan, ahead=False)

    assert stopped.outcome == REFUSED and len(desk.sent) == 2
    assert "and this is another screen: choose the steps from here on on the screen that is shown now" in (
        stopped.text
    )
    assert "by its role and its name" not in stopped.text


async def test_a_step_for_a_later_screen_cannot_be_named(desk):
    await shown(desk)

    refused = await desk.stepper.plan(desk.key, [typed("Option", "2"), pressed()], ahead=False)

    assert refused.outcome == REFUSED and desk.sent == []
    assert refused.text.startswith(
        "Stopped at step 1 of 2, type: type needs an element: its id on the screen that is shown now. No step "
        "was taken."
    )


async def test_what_a_step_was_to_lead_to_is_not_asked_of_one_screen(desk):
    menu = await shown(desk)

    done = await desk.stepper.plan(
        desk.key, [typed_at(menu, "Option", "2"), pressed(expect="no screen says this")], ahead=False
    )

    assert done.outcome == ACTED and done.state == "find"


def test_the_tool_for_one_screen_offers_no_way_to_name_a_later_screen():
    tools = {tool.name: tool for tool in Bench(plans="screen").use.tools()}

    step = tools["screen_steps"].args_schema.model_json_schema()["$defs"]["screen_step"]
    assert list(step["properties"]) == ["action", "element", "text", "key"]
    assert step["properties"]["element"]["description"] == "The id of the element on the screen shown now."
    assert "An element is named by its id on the screen shown now." in tools["screen_steps"].description
    told = Bench(plans="screen").use.instructions()
    assert (
        "When the screen shown has several things to fill in, take them in one call with screen_steps" in told
    )
    assert "by its role and its name" not in told


def test_plans_are_off_ahead_or_for_one_screen():
    with pytest.raises(ValueError, match='plans is False, True or "screen"'):
        Bench(plans="later")


async def test_the_tool_for_one_screen_refuses_a_step_that_is_named_by_role():
    made = Bench(plans="screen")
    await made.use.attach(made.agent)
    try:
        await made.call("screen_look")
        made.screen()

        reply = await made.call(
            "screen_steps", steps=[{"action": "type", "role": "field", "name": "Option", "text": "2"}]
        )

        assert reply.startswith("Stopped at step 1 of 1, type: type needs an element: its id on the screen")
    finally:
        await made.use.aclose()


class AsksOnTheSamePage:
    """A page that asks "are you sure?" where it stands: the same title and the same place, and one more
    field. Enter on it sends the answer."""

    def __init__(self) -> None:
        self.note = ""
        self.sent = []

    def screen(self) -> Screen:
        asks = (ScreenField("Sure", "", editable=True),) if self.note else ()
        return Screen(
            code="FORM", title="A form", fields=(ScreenField("Note", self.note, editable=True), *asks)
        )

    def type(self, field: str, text: str) -> None:
        self.note = text

    def press(self, key: str) -> None:
        self.sent.append(key)

    def tick(self) -> None:
        pass

    def sign_off(self) -> None:
        pass


ASKS = {
    "name": "form",
    "kind": "text_screen",
    "signatures": [
        {"state": "asked", "address": "FORM", "has": [{"role": "field", "name": "Sure"}]},
        {"state": "form", "address": "FORM", "lacks": [{"role": "field", "name": "Sure"}]},
    ],
    "effects": [{"state": state, "action": "press", "effect": "navigate"} for state in ("form", "asked")],
}


async def test_a_screen_that_the_profile_knows_as_another_state_is_another_screen():
    """It is called the same and it is at the same place. The key was planned for the form, and the
    screen that it would be pressed on is one the chooser never saw."""
    bench = Bench(app=AsksOnTheSamePage(), profile=Profile.model_validate(ASKS))
    await bench.use.attach(bench.agent)
    await bench.use.open("conversation-1")
    key = bench.use.key("conversation-1")
    await bench.use.stepper.look(key)
    form, state = bench.use.stepper.view(key)
    assert state == "form"

    stopped = await bench.use.stepper.plan(key, [typed_at(form, "Note", "x"), pressed()], ahead=False)

    assert stopped.outcome == REFUSED and stopped.state == "asked"
    assert stopped.text.startswith(
        "Stopped at step 2 of 2, press: a step before it led to another screen: choose the steps from here on "
        'on the screen that is shown now. Step 1 was taken: 1: type on field "Note" (asked). State: asked.'
    )
    assert bench.app.sent == [], "the key was not pressed"
    await bench.use.aclose()
