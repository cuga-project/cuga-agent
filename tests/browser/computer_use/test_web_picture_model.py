"""A model that reads pictures operates the web order desk, in a real browser.

The model is a stand-in that follows a script in the words of Fara. Everything below it is what a
real model of that kind would run through: the translator, the picture of the page, the element at
a position, the tools, the gate, the approval and the record. The same cancellation is also taken
by a model that calls tools, and the two are held against each other.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional

import pytest

from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.picture import size_of
from cuga.backend.computer_use.testing import web_desk_profile as web_data
from cuga.backend.computer_use.testing.picture_stand_in import PictureStandIn, Seen
from cuga.backend.computer_use.testing.web_desk import WebOrderDesk
from tests.unit.computer_use.test_agent_end_to_end import approval, settings_for_an_agent

from .conftest import Web
from .test_web_agent_end_to_end import TASK, WebBench, cancelling

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)


def the_message(picture: Any) -> Any:
    return ("say", "Done. " + picture.observation.messages[0])


CANCELLING = [
    ("click", "link", "Find an order"),
    ("click", "field", "Order number"),
    ("type", "1182"),
    ("click", "button", "Find"),
    ("click", "link", "Cancel this order"),
    ("click", "field", "Reason"),
    ("type", "the customer asked"),
    ("click", "field", "Confirm"),
    ("type", "YES"),
    ("click", "button", "Cancel the order"),
    the_message,
]


class PictureBench:
    """An agent over web order desks whose model reads pictures. Every session gets a desk of its own.
    ``path`` is the page that a session starts at, and ``settings`` go to its environment."""

    def __init__(
        self,
        web: Web,
        script: List[Any],
        *,
        application: Dict[str, Any] = {},
        path: str = "/",
        settings: Dict[str, Any] = {},
        **options: Any,
    ):
        self._web, self._application, self._path, self._settings = web, application, path, settings
        self.apps: List[WebOrderDesk] = []
        self.seen = Seen()
        self.model = PictureStandIn(script, self.seen)
        options = {"profile": web_data.profile(), "picture_model": "fara", "wrap": self.seen.wrap, **options}
        self.use = ComputerUse(environment=self.make, **options)
        self.agent: Any = None

    def make(self) -> Any:
        self.apps.append(self._web.app(**self._application))
        return self._web.environment(self.apps[-1], path=self._path, **self._settings)

    @property
    def opened(self) -> List[WebOrderDesk]:
        return [app for app in self.apps if app.requests]

    async def start(self) -> "PictureBench":
        self.agent = await self.use.create_agent(
            model=self.model, reset_policy_storage=True, filesystem_sync=False
        )
        return self

    async def until_done(self, task: Optional[str], thread: str) -> Any:
        """Run the task and give every approval that is asked for. Returns the last result and the approvals."""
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


def what_was_done(use: ComputerUse, thread: str) -> List[Any]:
    """The record of a conversation, as far as it says what was done to the application and who agreed."""
    return [
        (entry["kind"], (entry.get("action") or {}).get("name"), entry.get("target"), entry.get("effect"))
        for entry in use.audit(thread)
        if entry["kind"] in ("opened", "intent", "approval_requested", "approved", "observed", "refused")
    ]


# ── A whole request ──────────────────────────────────────────────────────────


async def test_a_model_that_reads_pictures_cancels_an_order_and_the_user_is_asked_once(web):
    bench = await PictureBench(web, CANCELLING).start()
    thread = {"configurable": {"thread_id": "pictures"}}
    try:
        paused = await bench.agent.invoke(TASK, thread_id="pictures")

        (app,) = bench.opened
        assert "An action on web-order-desk needs your approval." in paused.answer
        assert "Cancel order 1182 for Dana Levi?" in paused.answer, "the user is shown what will be done"
        assert (await bench.agent.graph.aget_state(thread)).next == ("WaitForResponse",)
        assert app.cancellations == [], "nothing was sent while the user decides"
        assert bench.use.pending("pictures").summary == (
            'On "Order desk: confirm" (confirm): click on "Cancel the order". The screen says: Cancel order '
            "1182 for Dana Levi? Filled in: Reason=the customer asked, Confirm=YES. It may change data in a "
            "way that is hard to undo."
        ), "in the words that the user of every model reads"
        assert bench.model.at == len(CANCELLING) - 1, "no model was asked to make the call for the approval"

        done = await bench.agent.invoke(None, thread_id="pictures", action_response=approval(True))
        state = await bench.agent.graph.aget_state(thread)
    finally:
        await bench.close()

    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00" and done.error is None
    assert app.cancellations == [("1182", "the customer asked")], "cancelled once"
    # Nothing of a picture is kept in the conversation, and the model was sent none of CUGA's own words.
    kept = json.dumps(state.values, default=str)
    assert "iVBOR" not in kept and "image_url" not in kept
    sent = json.dumps(bench.model.requests[-1])
    assert "You are Cuga Agent" not in sent and "## The application" not in sent and "web_click" not in sent


async def test_with_pictures_sent_larger_the_same_order_is_cancelled_and_the_user_is_asked_once(web):
    """The page is drawn as it is. The model is sent its picture one and a half times as large, and a
    position in that picture is the element of the page that stands there."""
    bench = await PictureBench(web, CANCELLING, picture_scale=1.5).start()
    try:
        done, approvals = await bench.until_done(TASK, "larger")
        (app,) = bench.opened
    finally:
        await bench.close()

    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00" and done.error is None
    assert (app.cancellations, approvals) == ([("1182", "the customer asked")], 1)
    window = bench.seen.newest
    sent = set()
    for request in bench.model.requests:
        (part,) = [one for one in request[-1]["content"] if one["type"] == "image_url"]
        sent.add(size_of(base64.b64decode(part["image_url"]["url"].split(",", 1)[1])))
    assert (window.width, window.height) == (1280, 720), "the window that the page is drawn in"
    assert sent == {(1920, 1080)}, "and what the model was sent, every time"


async def test_the_record_is_the_one_that_a_model_that_calls_tools_leaves(web):
    """The same cancellation both ways. The record says the same of the two: which element each action was
    aimed at, what class it had, that a person was asked and agreed. A position stands nowhere in it."""
    by_tools = await WebBench(web, {"Cancel": cancelling("1182", "the customer asked")}).start()
    by_pictures = await PictureBench(web, CANCELLING).start()
    try:
        tools_done, tools_asked = await by_tools.until_done(TASK, "both-ways")
        pictures_done, pictures_asked = await by_pictures.until_done(TASK, "both-ways")
        left = what_was_done(by_tools.use, "both-ways"), what_was_done(by_pictures.use, "both-ways")
        whole = json.dumps(by_pictures.use.audit("both-ways"), default=str)
    finally:
        await by_tools.close()
        await by_pictures.close()

    assert tools_done.answer == pictures_done.answer == "Done. Order 1182 cancelled. Refund 147.00"
    assert (tools_asked, pictures_asked) == (1, 1)
    assert (
        by_tools.opened[0].cancellations
        == by_pictures.opened[0].cancellations
        == [("1182", "the customer asked")]
    )
    assert left[0] == left[1] and len(left[0]) == 17, "one opening, seven actions, one of them approved"
    assert (
        "intent",
        "click",
        {"arg": "element", "role": "button", "name": "Cancel the order"},
        "destructive",
    ) in left[1]
    assert "coordinate" not in whole and "left_click" not in whole


async def test_the_loop_may_open_the_session_and_the_model_is_asked_for_an_action_at_once(web):
    bench = await PictureBench(web, CANCELLING, open_early=True).start()
    try:
        done, asked = await bench.until_done(TASK, "opened-early")
    finally:
        await bench.close()

    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00" and asked == 1
    assert "web_look" not in json.dumps(bench.use.audit("opened-early"), default=str)


# ── What a position is turned into ───────────────────────────────────────────


async def test_a_question_of_the_page_is_told_in_words_and_answered_with_a_key(web):
    """A box of the browser's own is in no picture. The model is told what the page asks and which keys
    answer it, and its key is a click on that answer: the user is asked before yes, as with every model."""
    script = [
        ("click", "button", "Delete"),
        ("key", "Enter"),
        lambda picture: ("say", "It says: " + picture.observation.messages[0]),
    ]
    bench = await PictureBench(web, script, path="/asks", settings={"sign_in": None}).start()
    try:
        done, asked = await bench.until_done("Delete customer 7.", "asks")
    finally:
        await bench.close()

    (app,) = bench.opened
    assert app.answered == [("deleted", "")] and done.error is None
    assert asked == 2, "the click on Delete on a page that nobody described, and the yes"
    question = "".join(p.get("text", "") for p in bench.model.requests[1][-1]["content"])
    assert question.startswith(
        "Current URL: about:question\nNo picture of this screen can be shown: a box of the browser stands "
        'open, which is no part of the page. The key enter stands for "OK". The key escape stands for '
        '"Cancel". In words, the screen is:\nScreen: A question from the page'
    )
    assert 'The page "Order desk: questions" asks: "Delete customer 7?"' in question
    assert not any(p["type"] == "image_url" for p in bench.model.requests[1][-1]["content"])
    record = what_was_done(bench.use, "asks")
    assert ("intent", "click", {"arg": "element", "role": "answer", "name": "OK"}, "write") in record


@pytest.mark.parametrize("how", [("click_option", "Size", "large"), ("type", "large")])
async def test_the_list_of_a_choice_is_shown_in_the_picture_and_a_click_on_an_option_chooses_it(web, how):
    """The list that a browser opens for a choice is in no picture of the page. It is drawn into the
    picture that the model is sent, and a click on one of its rows is the environment's own action. What
    is typed while the list is open chooses too. Here the choice stands in a frame."""
    script = [
        ("click", "field", "Customer"),
        ("type", "Omar"),
        ("click", "choice", "Size"),
        how,
        ("click", "button", "Send"),
        lambda picture: ("say", picture.observation.messages[0]),
    ]
    bench = await PictureBench(web, script, path="/frames", settings={"sign_in": None}).start()
    try:
        done, _ = await bench.until_done("Order a large one for Omar.", "chooses")
    finally:
        await bench.close()

    (app,) = bench.opened
    assert app.framed == [("Omar", "large")] and done.answer == "Sent for Omar, large"
    told = "".join(p.get("text", "") for p in bench.model.requests[3][-1]["content"])
    assert 'The list of "Size" is open: click the option you want, or type it.' in told
    record = what_was_done(bench.use, "chooses")
    assert ("intent", "choose", {"arg": "element", "role": "choice", "name": "Size"}, "write") in record
    assert not any(
        kind == "intent" and action == "click" and target["role"] == "choice"
        for kind, action, target, _ in record
        if target
    ), "the choice itself was never clicked on the page"


async def test_what_is_typed_after_the_key_that_moves_on_goes_into_the_next_field_of_a_real_page(web):
    """The model clicks a field and types, presses the key that moves on to the next field, and types
    again. The page's own cursor is in the next field then. The field that the model had clicked was
    kept as the one to type into, and the second text replaced the first."""
    script = [
        ("click", "field", "First Name"),
        ("type", "Ada"),
        ("key", "Tab"),
        ("type", "Stone"),
        ("say", "Filled in."),
    ]
    bench = await PictureBench(web, script, path="/classic", settings={"sign_in": None}).start()
    try:
        done, asked = await bench.until_done("Fill in the name Ada Stone.", "moves-on")
        holds = {e.name: e.value for e in bench.seen.newest.observation.elements if e.role == "field"}
    finally:
        await bench.close()

    assert done.answer == "Filled in." and asked == 0, "typing and that key send nothing"
    assert (holds["First Name"], holds["Last Name"]) == ("Ada", "Stone")


async def test_a_click_on_what_lies_under_a_layer_reaches_nothing_and_the_model_is_told(web):
    script = [("click", "button", "Save"), ("say", "The page is covered.")]
    bench = await PictureBench(web, script, path="/covered", settings={"sign_in": None}).start()
    try:
        done, asked = await bench.until_done("Save it.", "covered")
    finally:
        await bench.close()

    (app,) = bench.opened
    assert done.answer == "The page is covered." and asked == 0 and app.saved == 0
    told = "".join(p.get("text", "") for p in bench.model.requests[1][-1]["content"])
    assert "Nothing that can be acted on is at that point." in told
    assert [kind for kind, *_ in what_was_done(bench.use, "covered")] == ["opened"], "nothing was sent"


async def test_a_click_on_a_checkbox_of_a_real_page_is_sent_as_a_click(web):
    """The reading says of a checkbox that it can be changed, as it says of a field. It is no field to type
    into: a click on it reaches the page."""
    script = [("click", "checkbox", "Send me news"), ("say", "Ticked.")]
    bench = await PictureBench(web, script, path="/classic", settings={"sign_in": None}).start()
    try:
        done, asked = await bench.until_done("Ask for the news.", "ticks")
        ticked = next(e for e in bench.seen.newest.observation.elements if e.name == "Send me news")
    finally:
        await bench.close()

    assert done.answer == "Ticked." and asked == 1, "a click on a page that nobody described asks"
    assert ticked.value == "on", "the picture after the click shows it ticked"
    record = what_was_done(bench.use, "ticks")
    assert (
        "intent",
        "click",
        {"arg": "element", "role": "checkbox", "name": "Send me news"},
        "write",
    ) in record
