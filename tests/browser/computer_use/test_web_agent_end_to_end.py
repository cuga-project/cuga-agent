"""A real ``CugaAgent`` operating the web order desk in a real browser, with a scripted model.

The same agent, adapter and scripted model as for the text-screen order desk.
Only the environment, the profile and the procedures are the web's, so these
tests show that nothing in the agent is about one kind of application.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List

import pytest
from langchain_core.messages import ToolMessage

from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.testing import web_desk_profile as web_data
from cuga.backend.computer_use.testing.web_desk import WebOrderDesk
from tests.unit.computer_use.test_agent_end_to_end import (
    ScriptedModel,
    Step,
    approval,
    prompt_text,
    settings_for_an_agent,
)

from .conftest import Web

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

TASK = "Cancel order 1182 because the customer asked."


def element_of(screen: str, role: str, name: str) -> str:
    return re.search(rf'\[(e\d+)\] {role} "{re.escape(name)}"', screen).group(1)


def look(screen: str, last: str) -> Any:
    return "web_look", {}


def clicking(role: str, name: str) -> Step:
    return lambda screen, last: ("web_click", {"element": element_of(screen, role, name)})


def typing(name: str, text: str) -> Step:
    return lambda screen, last: ("web_type", {"element": element_of(screen, "field", name), "text": text})


def confirming(screen: str, last: str) -> Any:
    asked = dict(line.split(": ", 1) for line in last.splitlines() if ": " in line)
    return "web_confirm", {"request": asked["request"], "summary": asked["summary"]}


def going_on(screen: str, last: str) -> Any:
    return "web_continue", {}


def reporting_status(screen: str, last: str) -> str:
    seen = dict(re.findall(r'field "(\w+)" = "([^"]*)"', screen))
    return f"Order {seen['Order']} is {seen['Status']}. Total {seen['Total']}."


def reporting_message(screen: str, last: str) -> str:
    return "Done. " + re.search(r"^- (.+)$", screen, re.M).group(1)


def reporting_values(screen: str, last: str) -> str:
    return "The procedure is done. " + re.search(r"Values: (.+?)\. State:", last).group(1) + "."


def status_of(order: str) -> List[Step]:
    return [
        look,
        clicking("link", "Find an order"),
        typing("Order number", order),
        clicking("button", "Find"),
        reporting_status,
    ]


def cancelling(order: str, reason: str) -> List[Step]:
    return [
        look,
        clicking("link", "Find an order"),
        typing("Order number", order),
        clicking("button", "Find"),
        clicking("link", "Cancel this order"),
        typing("Reason", reason),
        typing("Confirm", "YES"),
        clicking("button", "Cancel the order"),
        confirming,
        reporting_message,
    ]


BY_PROCEDURE: List[Step] = [
    lambda screen, last: ("web_run_cancel_order", {"order": "1182", "reason": "the customer asked"}),
    confirming,
    reporting_values,
]
WITH_A_SURPRISE: List[Step] = [
    BY_PROCEDURE[0],
    clicking("button", "Continue"),
    confirming,
    going_on,
    confirming,
    reporting_values,
]


class WebBench:
    """An agent over web order desks. Every session gets an application of its own."""

    def __init__(
        self, web: Web, scripts: Dict[str, List[Step]], *, application: Dict[str, Any] = {}, **options: Any
    ):
        self._web = web
        self._application = application
        self.apps: List[WebOrderDesk] = []
        self.model = ScriptedModel(scripts)
        self.use = ComputerUse(environment=self.make, profile=web_data.profile(), **options)
        self.agent: Any = None

    def make(self) -> Any:
        self.apps.append(self._web.app(**self._application))
        return self._web.environment(self.apps[-1])

    @property
    def opened(self) -> List[WebOrderDesk]:
        """The applications that a session was opened on. The first one made was only asked for its actions."""
        return [app for app in self.apps if app.requests]

    async def start(self) -> "WebBench":
        self.agent = await self.use.create_agent(
            model=self.model, reset_policy_storage=True, filesystem_sync=False
        )
        return self

    async def until_done(self, task: str, thread: str) -> Any:
        """Run the task and give every approval that is asked for. Returns the last result and the approvals given."""
        config = {"configurable": {"thread_id": thread}}
        result = await self.agent.invoke(task, thread_id=thread)
        approvals = 0
        while (await self.agent.graph.aget_state(config)).next == ("WaitForResponse",) and approvals < 5:
            approvals += 1
            result = await self.agent.invoke(None, thread_id=thread, action_response=approval(True))
        return result, approvals

    async def close(self) -> None:
        await self.use.aclose()
        await self.agent.aclose()


def procedures() -> List[Any]:
    return [
        web_data.procedure(definition)
        for definition in (web_data.CANCEL_ORDER, web_data.ORDER_STATUS, web_data.NEW_ORDER)
    ]


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)


async def test_an_open_task_on_the_web_completes_without_a_pause(web):
    bench = await WebBench(web, {"status": status_of("1183")}).start()
    try:
        result = await bench.agent.invoke("What is the status of order 1183?", thread_id="reads")
    finally:
        await bench.close()

    assert result.answer == "Order 1183 is open. Total 129.00." and result.error is None
    assert bench.model.bound[0] == [
        "web_look",
        "web_click",
        "web_type",
        "web_choose",
        "web_press",
        "web_back",
        "web_confirm",
    ]
    assert len(bench.model.seen) == 5, "one model call per action, and one for the answer"
    replies = [m.content for m in bench.model.seen[-1] if isinstance(m, ToolMessage)]
    assert replies == [
        'Shown. State: menu. Messages: Signed on as clerk. Read the screen under "The application now".',
        'Done: click on link "Find an order". State: find.',
        'Done: type on field "Order number". State: find.',
        'Done: click on button "Find". State: order.',
    ]


async def test_a_task_that_changes_data_on_the_web_pauses_for_approval_and_goes_on(web):
    bench = await WebBench(web, {"Cancel": cancelling("1182", "the customer asked")}).start()
    thread = {"configurable": {"thread_id": "cancels"}}
    try:
        paused = await bench.agent.invoke(TASK, thread_id="cancels")

        (app,) = bench.opened
        assert "An action on web-order-desk needs your approval." in paused.answer
        assert "Cancel order 1182 for Dana Levi?" in paused.answer, "the user is shown what will be done"
        assert (await bench.agent.graph.aget_state(thread)).next == ("WaitForResponse",)
        assert app.cancellations == [], "nothing was sent while the user decides"
        assert bench.use.pending("cancels").summary == (
            'On "Order desk: confirm" (confirm): click on "Cancel the order". The screen says: Cancel order '
            "1182 for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data in a "
            "way that is hard to undo."
        )

        done = await bench.agent.invoke(None, thread_id="cancels", action_response=approval(True))
        state = await bench.agent.graph.aget_state(thread)
    finally:
        await bench.close()

    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00"
    assert app.cancellations == [("1182", "the customer asked")], "cancelled once"
    assert len(bench.model.seen) == 10

    # As on the text screens: the prompt holds one page, the newest, and no page is saved.
    last = prompt_text(bench.model.seen[-1])
    assert last.count("Screen: ") == 1 and "Screen: Order desk: order 1182" in last
    for earlier in ("Order desk: main menu", "Order desk: find an order", "Order desk: confirm"):
        assert f"Screen: {earlier}" not in last
    saved = json.dumps(state.values, default=str)
    assert "Elements:" not in saved and "Screen: " not in saved and "[e1]" not in saved


async def test_the_same_cancellation_three_ways_on_the_web(web):
    """The model takes every step, a procedure takes them, and a procedure meets a notice on the way."""
    ways = {
        "the model takes every step": WebBench(web, {"Cancel": cancelling("1182", "the customer asked")}),
        "a procedure": WebBench(web, {"Cancel": BY_PROCEDURE}, procedures=procedures()),
        "a procedure and a surprise": WebBench(
            web, {"Cancel": WITH_A_SURPRISE}, procedures=procedures(), application={"notice_after_pages": 4}
        ),
    }
    counted = {}
    for name, bench in ways.items():
        await bench.start()
        try:
            done, approvals = await bench.until_done(TASK, "three-ways")
        finally:
            await bench.close()
        (app,) = bench.opened
        assert app.cancellations == [("1182", "the customer asked")], (name, done.answer)
        counted[name] = (len(bench.model.seen), approvals)

    assert counted == {
        "the model takes every step": (10, 1),
        "a procedure": (3, 1),
        "a procedure and a surprise": (6, 2),
    }, "model calls and approvals"


def aimed(action: str, role: str, name: str, **more: Any) -> Dict[str, Any]:
    return {"action": action, "role": role, "name": name, **more}


PLAN_TO_THE_CHANGE = [
    aimed("click", "link", "Find an order", expect="find"),
    aimed("type", "field", "Order number", text="1182"),
    aimed("click", "button", "Find", expect="order"),
    aimed("click", "link", "Cancel this order", expect="confirm"),
    aimed("type", "field", "Reason", text="the customer asked"),
    aimed("type", "field", "Confirm", text="YES"),
    aimed("click", "button", "Cancel the order"),
]


async def test_with_a_plan_the_model_takes_the_cancellation_on_the_web_in_four_calls(web):
    """Seven actions over four pages in one model call. The click that changes data asks, as it does alone."""
    plan = [
        look,
        lambda screen, last: ("web_steps", {"steps": PLAN_TO_THE_CHANGE}),
        confirming,
        reporting_message,
    ]
    bench = await WebBench(web, {"Cancel": plan}, plans=True).start()
    try:
        paused = await bench.agent.invoke(TASK, thread_id="planned")

        (app,) = bench.opened
        assert "Cancel order 1182 for Dana Levi?" in paused.answer and app.cancellations == []
        assert bench.use.pending("planned").summary.startswith('On "Order desk: confirm" (confirm): click on')

        done = await bench.agent.invoke(None, thread_id="planned", action_response=approval(True))
    finally:
        await bench.close()

    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00"
    assert app.cancellations == [("1182", "the customer asked")]
    assert len(bench.model.seen) == 4, "against 10 when the model takes every step"


async def test_a_procedure_on_the_web_asks_with_the_page_it_is_about_to_send(web):
    bench = await WebBench(web, {"Cancel": BY_PROCEDURE}, procedures=procedures()).start()
    try:
        paused = await bench.agent.invoke(TASK, thread_id="procedure")

        (app,) = bench.opened
        assert "Its step confirm comes next" in paused.answer
        assert "Cancel order 1182 for Dana Levi?" in paused.answer and app.cancellations == []

        done = await bench.agent.invoke(None, thread_id="procedure", action_response=approval(True))
    finally:
        await bench.close()

    assert done.answer == "The procedure is done. refund=147.00, status=cancelled."
    assert bench.use.values("procedure") == {"refund": "147.00", "status": "cancelled"}
    replies = [m.content for m in bench.model.seen[-1] if isinstance(m, ToolMessage)]
    assert replies[-1] == (
        "Done: cancel-order, 8 actions by code. Values: refund=147.00, status=cancelled. State: menu."
    )


async def test_on_the_web_a_new_conversation_is_given_a_page_that_is_open_and_signed_in_already(web):
    """A real site took seven to ten seconds to open, and every first request of a conversation waited for
    it before the model was asked. With a spare session the page is open before the request comes."""
    bench = await WebBench(
        web, {"status": status_of("1183")[1:]}, open_early=True, spare_session=True
    ).start()
    spare = ("", bench.use.name)
    try:
        assert await bench.use.sessions.spare_ready(spare) is True
        (waiting,) = bench.opened
        opening = list(waiting.requests)
        assert ("POST", "/signon") in opening, "opened and signed in before anybody asked"

        result = await bench.agent.invoke("What is the status of order 1183?", thread_id="reads")

        assert result.answer == "Order 1183 is open. Total 129.00." and result.error is None
        assert waiting.requests[: len(opening)] == opening and len(waiting.requests) > len(opening), (
            "the request was taken in the page that was open: nothing was opened for it"
        )
        first = prompt_text(bench.model.seen[0])
        assert f"## The application now ({bench.use.name})\nScreen: Order desk: main menu" in first
        assert len(bench.model.seen) == 4, "three actions and the answer: no call to open the session"

        assert await bench.use.sessions.spare_ready(spare) is True
        assert len(bench.opened) == 2, "one more page was opened meanwhile, for the conversation after it"
        assert bench.opened[1].requests == opening, (
            "it is at the start, signed in, and nothing was done in it"
        )
        kept = [entry for entry in bench.use.audit("reads") if entry["kind"] == "opened"]
        assert len(kept) == 1 and kept[0]["spare_for"] >= 0
    finally:
        await bench.close()
    signed_off = [app.requests[-2:] for app in bench.opened]
    assert signed_off == [[("POST", "/signoff"), ("GET", "/signon")]] * 2, "both are signed off at the end"


# ── A page that holds more than a screen shows ───────────────────────────────


class LongPage(WebBench):
    """An agent on the desk's list of a hundred and twenty orders: more than a screen of the adapter shows."""

    def make(self) -> Any:
        self.apps.append(self._web.app(**self._application))
        return self._web.environment(self.apps[-1], path="/many?what=table&count=120", sign_in=None)


def pressing(key: str) -> Step:
    return lambda screen, last: ("web_press", {"key": key})


def orders_on(screen: str) -> List[int]:
    return [int(number) for number in re.findall(r'^\[e\d+\] row "(\d{5})"', screen, flags=re.M)]


async def test_a_model_reads_a_long_page_through_part_by_part(web):
    """The model is shown one part, told that it is one and what brings the next, and after each key told
    which part is shown now. The parts are measured by the environment with the adapter's own limit, so
    every order is on one screen and on no other."""

    def last_order(screen: str, last: str) -> str:
        return f"The last order on the list is {orders_on(screen)[-1]}."

    turns = 18
    bench = await LongPage(
        web, {"last order": [look, *[pressing("page_down")] * turns, last_order]}, screen_limit=3000
    ).start()
    try:
        result = await bench.agent.invoke("Which is the last order on the list?", thread_id="reads")
    finally:
        await bench.close()

    assert result.answer == "The last order on the list is 70120." and result.error is None
    screens = [screen_of(messages) for messages in bench.model.seen[1:]]
    assert all(len(screen) <= 3000 for screen in screens), "a screen of the adapter"
    shown = [order for screen in screens for order in orders_on(screen)]
    assert shown[: shown.index(70120) + 1] == list(range(70001, 70121)), "every order, once, in its order"
    assert 12 <= len({screen for screen in screens}) <= 16
    assert (
        "Only a part of this page is shown: it holds more than a screen shows. Before this part: nothing."
        in (screens[0])
    )
    assert (
        "The keys page_down and page_up show the next part and the one before, and end shows the last."
        in (screens[0])
    )
    replies = [m.content for m in bench.model.seen[-1] if isinstance(m, ToolMessage)]
    where = 'State: not recognised, at "Order desk: a page that holds much".'
    parts = len({screen for screen in screens})
    assert replies[1 : parts - 1] == [f"Done: press. The next part of the page is shown now. {where}"] * (
        parts - 2
    ), "every key brought the next part: none was refused because the screen had changed by itself"
    assert replies[parts - 1] == f"Done: press. The last part of the page is shown now. {where}"
    assert set(replies[parts:]) == {f"Done: press. The screen did not change. {where}"}, (
        "at the end, the key does nothing"
    )


def screen_of(messages: List[Any]) -> str:
    """The screen that one call of the model was shown: what the last message of its conversation holds
    after what earlier screens held and after the heading."""
    return "Screen: " + str(messages[-1].content).rsplit("\nScreen: ", 1)[1]
