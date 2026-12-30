"""A model that reads pictures, standing where the agent's model stands.

The order desk of the text screens is given pictures here: every element stands in a row of its
own, and a point of the picture is the element of that row. So the translator is tried without a
browser: on what it turns each kind of answer into, and on what it tells the model in place of an
action that cannot be taken. The model is a stand-in that follows a script in the words of Fara.

``Loop`` does what CUGA's loop does around a model and nothing more: it asks the model, runs the one
tool call, puts the reply into the conversation and asks again. The tests of the browser run the
same translator inside a real ``CugaAgent``.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from cuga.backend.computer_use import Profile
from cuga.backend.computer_use.dialect import CLICK, DONE, Chosen, Dialect, Shown
from cuga.backend.computer_use.dialect_fara import NEXT
from cuga.backend.computer_use.picture import Box, Picture, rows_of_a_list, size_of
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing import text_screen
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.picture_stand_in import Answer, OffScript, PictureStandIn, Seen
from cuga.backend.computer_use.translator import (
    GAVE_NONE,
    LAST,
    LIST_CLOSED,
    NO_KEYS_IN_A_LIST,
    MOVED,
    NO_CURSOR,
    NO_PICTURE_TO_CLICK,
    NOT_APPROVED,
    NOT_SCROLLED,
    NOTHING_THERE,
    ONE_KEY,
    Translator,
)

from .test_adapter import SECRETS, Bench, no_sleep
from .test_picture import IMAGE, ROW, WIDTH, Drawn, pixel

pytestmark = pytest.mark.unit

STATUS = "What is the status of order 1183?"
CANCEL = "Cancel order 1182 because the customer asked."


class PictureBench(Bench):
    """The adapter over one order desk that gives pictures, set for a model that reads them."""

    def __init__(self, script: List[Any], **options: Any) -> None:
        self.seen = Seen()
        options = {"picture_model": "fara", "wrap": self.seen.wrap, **options}
        super().__init__(**options)
        self.model = PictureStandIn(script, self.seen)
        self.translator: Any = self.use.translator(self.model) if self.use.picture_model else None

    def make(self) -> Drawn:
        environment = Drawn(
            self.app, credentials=SECRETS.__getitem__, settle_timeout=0.2, poll=0.05, sleep=no_sleep
        )
        self.environments.append(environment)
        return environment

    @property
    def desk(self) -> Drawn:
        """The environment of the session: the first one made was only asked what it can do."""
        return next(one for one in self.environments if one.was_opened)


async def pictured(script: List[Any], **options: Any) -> PictureBench:
    """A bench whose adapter is tied to its agent, as an agent that is given the environment ties it."""
    bench = PictureBench(script, **options)
    await bench.use.attach(bench.agent)
    return bench


class Loop:
    """What CUGA's loop does around a model. ``calls`` are the tool calls that the model's answers came
    to, in order, and ``messages`` is the conversation as CUGA keeps it."""

    def __init__(self, bench: PictureBench, translator: Optional[Translator] = None) -> None:
        self.bench = bench
        self.model = (translator or bench.translator).bind_tools(list(bench.tools.values()))
        self.messages: List[Any] = []
        self.calls: List[Any] = []
        self.waiting: Optional[Dict[str, Any]] = None  # the call that asks the user, while they decide

    def sent(self) -> List[Any]:
        """What CUGA sends its model: its own instructions, the conversation, and the screen in words."""
        return [SystemMessage(content="# ROLE"), *self.messages, HumanMessage(content=self.bench.screen())]

    async def say(self, words: str, most: int = 30) -> str:
        """The user says something, and the loop goes on until the model answers or the user is asked."""
        if self.waiting is not None:
            # The user did not approve: CUGA ends that run, and the call is left without a result.
            self.messages.append(
                ToolMessage(
                    content="No result was recorded for this call.",
                    tool_call_id=self.waiting["id"],
                    name=self.waiting["name"],
                )
            )
            self.waiting = None
        self.messages.append(HumanMessage(content=words))
        return await self.go(most)

    async def approve(self, most: int = 30) -> str:
        """The user approves: the tool that waited is run, and the loop goes on."""
        call, self.waiting = self.waiting, None
        await self._run(call)
        return await self.go(most)

    async def go(self, most: int = 30) -> str:
        for _ in range(most):
            reply = await self.model.ainvoke(self.sent(), config={})
            self.messages.append(reply)
            if not reply.tool_calls:
                return str(reply.content)
            (call,) = reply.tool_calls
            self.calls.append((call["name"], call["args"]))
            if call["name"] == self.bench.use.confirm_tool:
                self.waiting = call
                return "(the user is asked)"
            await self._run(call)
        raise AssertionError("the model never answered")

    async def _run(self, call: Dict[str, Any]) -> None:
        result = await self.bench.tools[call["name"]].coroutine(**call["args"])
        self.messages.append(ToolMessage(content=result, tool_call_id=call["id"], name=call["name"]))


def told(request: List[Any], at: int = -1) -> str:
    """The words of one message that the picture model was sent."""
    content = request[at]["content"]
    return content if isinstance(content, str) else "".join(p.get("text", "") for p in content)


def pictures_in(request: List[Any]) -> int:
    return sum(
        part.get("type") == "image_url"
        for message in request
        if isinstance(message["content"], list)
        for part in message["content"]
    )


def status(picture: Picture) -> Any:
    fields = {element.name: element.value for element in picture.observation.elements}
    return ("say", f"Order {fields['Order']} is {fields['Status']}. Total {fields['Total']}.")


def message(picture: Picture) -> Any:
    return ("say", "Done. " + picture.observation.messages[0])


FIND_1183 = [
    ("click", "field", "Option"),
    ("type", "2"),
    ("key", "Enter"),
    ("click", "field", "Order number"),
    ("type", "1183"),
    ("key", "Enter"),
]
CANCEL_1182 = [
    ("click", "field", "Option"),
    ("type", "2"),
    ("key", "Enter"),
    ("click", "field", "Order number"),
    ("type", "1182"),
    ("key", "Enter"),
    ("click", "field", "Command"),
    ("type", "C"),
    ("key", "Enter"),
    ("click", "field", "Reason"),
    ("type", "the customer asked"),
    ("click", "field", "Confirm"),
    ("type", "YES"),
    ("key", "Enter"),
]


# ── A request from its first word to its answer ──────────────────────────────


async def test_a_request_is_taken_through_the_application_by_clicks_typing_and_keys():
    bench = await pictured([*FIND_1183, status])
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert answer == "Order 1183 is open. Total 129.00."
    assert [name for name, _ in loop.calls] == [
        "screen_look",  # the session is opened by code, as a model that calls tools opens it
        "screen_type",
        "screen_press",
        "screen_type",
        "screen_press",
    ], "a click on a field sends nothing: it says where the cursor is"
    assert loop.calls[1][1]["text"] == "2" and loop.calls[2][1] == {"key": "enter"}
    assert bench.model.at == 7 and bench.translator.asked == 7, "the model was asked once for each entry"
    record = bench.use.stepper.record(bench.use.key("conversation-1"))
    assert record.actions == 4, "and the record holds the four actions, as with every model"


async def test_the_model_is_sent_its_own_words_and_a_picture_and_nothing_of_cugas():
    bench = await pictured([*FIND_1183, status])
    loop = Loop(bench)
    await loop.say(STATUS)

    first, second, third = bench.model.requests[:3]
    assert first[0]["content"].startswith("You are Fara")
    assert [m["role"] for m in first] == ["system", "user"]
    assert told(first) == STATUS and pictures_in(first) == 1, "the task, with the first picture"
    assert first[1]["content"][0]["type"] == "image_url", "the picture stands before the words"
    assert first[1]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,iVBOR")
    # A click on a field: nothing was sent, and the model is told where the cursor is, with the screen again.
    assert told(second) == (
        f'Current URL: MENU\nThe cursor is in the field "Option". Type what belongs there.\n{NEXT}'
    )
    assert second[2]["role"] == "assistant" and "<tool_call>" in second[2]["content"], "what it said before"
    assert told(third) == f"Current URL: MENU\n{NEXT}", "after an action that was taken: the next picture"
    sent = "\n".join(told(request, at) for request in bench.model.requests for at in range(len(request)))
    assert "# ROLE" not in sent and "The application now" not in sent and "screen_type" not in sent


async def test_only_the_newest_pictures_are_sent_and_kept():
    bench = await pictured([*FIND_1183, status])
    loop = Loop(bench)
    await loop.say(STATUS)

    assert [pictures_in(request) for request in bench.model.requests] == [1, 2, 3, 3, 3, 3, 3]
    last = bench.model.requests[-1]
    assert told(last, 1) == STATUS, "the words of the first moment stay when its picture has gone"
    held = [
        m for m in bench.translator._talks[bench.use.key("conversation-1")].moments if isinstance(m, Shown)
    ]
    assert sum(moment.image is not None for moment in held) == 3


# ── Approval ─────────────────────────────────────────────────────────────────


async def test_the_call_for_an_approval_is_made_by_code_with_the_request_as_it_was_given():
    bench = await pictured([*CANCEL_1182, message])
    loop = Loop(bench)

    paused = await loop.say(CANCEL)

    waiting = bench.use.pending("conversation-1")
    assert paused == "(the user is asked)" and waiting is not None
    assert loop.calls[-1] == ("screen_confirm", {"request": waiting.id, "summary": waiting.summary})
    assert bench.model.at == len(CANCEL_1182), "no model was asked to copy the request"
    assert bench.app.cancellations == [], "and nothing is sent while the user decides"

    answer = await loop.approve()

    assert answer == "Done. Order 1182 cancelled. Refund 147.00"
    assert bench.app.cancellations == [("1182", "the customer asked")]
    assert told(bench.model.requests[-1]).endswith(NEXT), "after the approval: the next picture"


async def test_an_approval_that_the_user_refused_is_told_to_the_model_with_what_they_said_next():
    bench = await pictured([*CANCEL_1182, ("say", "Nothing was cancelled.")])
    loop = Loop(bench)
    await loop.say(CANCEL)

    answer = await loop.say("No. Leave the order as it is.")

    assert answer == "Nothing was cancelled." and bench.app.cancellations == []
    assert (
        told(bench.model.requests[-1])
        == f"Current URL: CONFIRM\n{NOT_APPROVED}\nNo. Leave the order as it is."
    )


# ── What the model is told in place of an action ─────────────────────────────


async def test_a_click_where_nothing_is_sends_nothing_and_the_model_is_shown_the_screen_again():
    bench = await pictured([("click_at", 390, 290), *FIND_1183, status])
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert answer == "Order 1183 is open. Total 129.00."
    assert loop.calls[0][0] == "screen_look" and loop.calls[1][0] == "screen_type", "no call for the click"
    assert told(bench.model.requests[1]) == f"Current URL: MENU\n{NOTHING_THERE}\n{NEXT}"
    assert pictures_in(bench.model.requests[1]) == 2, "with a picture of the screen as it is"


async def test_a_model_that_gives_nothing_that_can_be_taken_ends_the_request_and_says_so():
    bench = await pictured([("click_at", 390, 290)] * 8)
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert answer == f"{GAVE_NONE} It was told last: {NOTHING_THERE}"
    assert bench.model.at == 8, "it is asked eight times for one step, and no more"
    assert [name for name, _ in loop.calls] == ["screen_look"], "and nothing reached the application"


async def test_what_is_typed_needs_a_field_that_holds_the_cursor():
    bench = await pictured([("type", "2"), ("click", "field", "Option"), ("type", "2"), ("say", "Typed.")])
    loop = Loop(bench)

    await loop.say(STATUS)

    assert told(bench.model.requests[1]) == f"Current URL: MENU\n{NO_CURSOR}\n{NEXT}"
    assert [name for name, _ in loop.calls] == ["screen_look", "screen_type"]


async def test_what_is_typed_goes_where_the_application_says_its_cursor_is():
    bench = await pictured([("type", "2"), ("say", "Typed.")])
    loop = Loop(bench)
    await bench.call("screen_look")
    bench.desk.cursor_in = "Option"

    await loop.say(STATUS)

    assert loop.calls == [("screen_type", {"element": bench.element("Option"), "text": "2"})]


async def test_after_the_key_that_moves_on_what_is_typed_goes_where_the_application_says_its_cursor_is(
    monkeypatch,
):
    """The model clicks a field and types, presses the key that moves on to the next field, and types
    again. The field that it had clicked was kept as the one that holds the cursor, and what was typed
    next replaced what stood in it."""
    # A desk that has the key: on its form it moves from one field to the next, and sends nothing.
    monkeypatch.setattr(text_screen, "KEYS", (*text_screen.KEYS, "tab"))
    moves_on = {"state": "new_order", "action": "press", "where": {"key": "tab"}, "effect": "read"}
    knows_the_key = {**desk_data.PROFILE, "effects": [*desk_data.PROFILE["effects"], moves_on]}
    script = [
        ("click", "field", "Option"),
        ("type", "3"),
        ("key", "Enter"),
        ("click", "field", "Customer"),
        ("type", "Ada Stone"),
        ("key", "Tab"),
        ("type", "dock"),
        ("say", "Typed."),
    ]
    bench = await pictured(script, profile=Profile.model_validate(knows_the_key))
    loop = Loop(bench)
    await bench.call("screen_look")
    bench.desk.cursor_in = "Item"  # where the desk's own cursor stands on the form, after the key

    await loop.say("Enter a new order.")

    assert loop.calls[-3:] == [
        ("screen_type", {"element": bench.element("Customer"), "text": "Ada Stone"}),
        ("screen_press", {"key": "tab"}),
        ("screen_type", {"element": bench.element("Item"), "text": "dock"}),
    ]


async def test_an_action_that_the_application_has_not_is_answered_in_words():
    bench = await pictured(
        [
            ("click", "option", "1"),  # this application has nothing to click: its options are typed
            ("back",),
            ("visit", "https://elsewhere.example/"),
            ("say", "It cannot be done."),
        ]
    )
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert answer == "It cannot be done." and [name for name, _ in loop.calls] == ["screen_look"]
    assert "There is no such action here: left_click." in told(bench.model.requests[1])
    assert "There is no such action here: history_back." in told(bench.model.requests[2])
    assert (
        "visit_url is not available here: this session works in one application and starts at its own "
        "address. Use what the page offers." in told(bench.model.requests[3])
    )


async def test_one_key_at_a_time_and_a_key_that_is_not_there_is_refused_by_the_application():
    bench = await pictured([("key", "Control", "a"), ("key", "F5"), ("say", "No such key.")])
    loop = Loop(bench)

    await loop.say(STATUS)

    assert told(bench.model.requests[1]) == f"Current URL: MENU\n{ONE_KEY}\n{NEXT}"
    assert loop.calls[1] == ("screen_press", {"key": "f5"}), "the application says whether it has the key"
    assert told(bench.model.requests[2]) == f"Current URL: MENU\nNot done: unknown key 'f5'.\n{NEXT}"


async def test_the_wheel_turns_the_page_by_the_keys_of_the_application():
    bench = await pictured([("scroll", -300), ("scroll", 300), ("say", "Scrolled.")])
    loop = Loop(bench)

    await loop.say(STATUS)

    assert loop.calls[1:] == [("screen_press", {"key": "page_down"}), ("screen_press", {"key": "page_up"})]


@pytest.mark.parametrize("pixels", [0, float("nan")], ids=["by nothing", "by what is no number"])
async def test_a_turn_of_the_wheel_that_goes_neither_way_turns_nothing_and_the_model_is_told(pixels):
    """Whatever was not down was taken for up: a scroll by nothing turned the page to the part before."""
    bench = await pictured([("scroll", pixels), ("say", "Not scrolled.")])
    loop = Loop(bench)

    await loop.say(STATUS)

    assert [name for name, _ in loop.calls] == ["screen_look"], "no key was pressed for it"
    assert told(bench.model.requests[1]) == f"Current URL: MENU\n{NOT_SCROLLED}\n{NEXT}"


async def test_an_answer_that_cannot_be_read_is_told_and_asked_again():
    bench = await pictured([("raw", "I think I should click the first option."), ("say", "Read.")])
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert answer == "Read."
    assert told(bench.model.requests[1]) == (
        "Current URL: MENU\nYour last answer could not be read: it holds no action between <tool_call> and "
        f"</tool_call>. Answer with one action.\n{NEXT}"
    )


async def test_a_fact_that_the_model_notes_stays_in_what_it_is_sent():
    bench = await pictured([("keep", "the desk has three options"), ("say", "Noted.")])
    loop = Loop(bench)

    await loop.say(STATUS)

    again = bench.model.requests[1]
    assert "the desk has three options" in again[2]["content"], "its own words, sent to it again"
    assert told(again) == f"Current URL: MENU\n{NEXT}" and [name for name, _ in loop.calls] == ["screen_look"]


async def test_a_question_of_the_models_own_is_answered_from_the_text_of_the_screen():
    bench = await pictured([("read", "Which options are there?"), ("say", "Three.")], screen_limit=6000)
    bench.model._answers = lambda page: "Orders, find an order, sign off."
    loop = Loop(bench)

    await loop.say(STATUS)

    (page,) = bench.model.pages
    assert page.startswith("Page content:\nScreen: Order desk: main menu") and page.endswith(
        "Question: Which options are there?"
    )
    assert told(bench.model.requests[1]) == (
        "Current URL: MENU\nI read the page to answer: Which options are there?\n"
        f"Answer: Orders, find an order, sign off.\n{NEXT}"
    )
    assert bench.translator.asked == 3, "the question is a call of the model too"


async def test_a_wait_is_the_tool_that_waits_where_the_model_has_one_and_a_wait_here_where_it_has_none():
    with_a_tool = await pictured([("wait", 2), ("say", "Waited.")])
    loop = Loop(with_a_tool)
    await loop.say(STATUS)
    assert loop.calls == [("screen_look", {}), ("screen_look", {"wait_seconds": 2.0})]

    without = await pictured([("wait", 2), ("say", "Waited.")], open_early=True)
    await without.use.ready("conversation-1")
    loop = Loop(without)
    assert await loop.say(STATUS) == "Waited." and loop.calls == [], "no tool is called for it"
    assert without.model.at == 2


# ── The end of a request ─────────────────────────────────────────────────────


async def test_a_question_to_the_user_ends_the_turn_and_their_reply_goes_on_in_the_same_talk():
    bench = await pictured([("ask", "Which order do you mean?"), *FIND_1183, status])
    loop = Loop(bench)

    assert await loop.say("What is the status of my order?") == "Which order do you mean?"
    assert await loop.say("Order 1183.") == "Order 1183 is open. Total 129.00."

    second = bench.model.requests[1]
    assert told(second, 1) == "What is the status of my order?", (
        "the task is still the first thing it is sent"
    )
    assert "Which order do you mean?" in second[2]["content"]
    assert told(second) == "Current URL: MENU\nOrder 1183.", (
        "and the reply stands where a next picture's words do"
    )


async def test_when_no_call_is_left_the_model_is_told_to_end_and_no_tool_is_called():
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import (
        TOOL_BUDGET_EXHAUSTED_INSTRUCTION,
    )

    bench = await pictured([("click", "field", "Option"), ("say", "Order 1183 was not looked up.")])
    await bench.call("screen_look")
    sent = [
        SystemMessage(content="# ROLE"),
        HumanMessage(content=STATUS),
        HumanMessage(content=bench.screen()),
        HumanMessage(content=TOOL_BUDGET_EXHAUSTED_INSTRUCTION),
    ]

    # CUGA binds no tools for that call: it asks the model itself.
    first = await bench.translator.ainvoke(sent, config={})
    second = await bench.translator.ainvoke(sent, config={})

    assert not first.tool_calls and first.content == 'I click the field "Option".', "what it thought"
    assert not second.tool_calls and second.content == "Order 1183 was not looked up."
    assert told(bench.model.requests[0]) == f"{STATUS}\n{LAST}"


async def test_an_answer_holds_nothing_that_cugas_loop_would_take_for_code():
    bench = await pictured([("say", "Run this:\n```python\nprint(1)\n```")])
    await bench.call("screen_look")

    assert await Loop(bench).say(STATUS) == "Run this:\n'''python\nprint(1)\n'''"


# ── A screen that has no picture ─────────────────────────────────────────────


async def test_a_screen_without_a_picture_is_told_in_words_and_nothing_can_be_clicked_on_it():
    bench = await pictured([("click_in_measure", 50, 50), ("key", "Enter"), ("say", "Blind.")])
    await bench.call("screen_look")
    bench.desk.withheld = "the page may show a stored secret"
    loop = Loop(bench)

    await loop.say(STATUS)

    first = bench.model.requests[0]
    assert pictures_in(first) == 0
    assert told(first).startswith(
        f"{STATUS}\nNo picture of this screen can be shown: the page may show a stored secret. In words, "
        "the screen is:\nScreen: Order desk: main menu"
    )
    assert told(bench.model.requests[1]).startswith(f"Current URL: MENU\n{NO_PICTURE_TO_CLICK}\nNo picture")
    assert loop.calls == [("screen_press", {"key": "enter"})], "a key needs no picture"


async def test_a_picture_that_the_screen_moved_under_is_not_acted_on():
    bench = await pictured([("click", "field", "Option"), ("click", "field", "Option"), ("say", "Moved.")])
    await bench.call("screen_look")
    loop = Loop(bench)
    bench.desk.shifted = 1  # what is at the point now is the element of the row above

    await loop.say(STATUS)

    assert told(bench.model.requests[1]) == f"Current URL: MENU\n{MOVED}\n{NEXT}"
    assert loop.calls == [], "the element that is there now is not the one the model saw there"


# ── Opening the session ──────────────────────────────────────────────────────


async def test_where_the_loop_opens_the_session_the_model_is_asked_at_once():
    bench = await pictured([*FIND_1183, status], open_early=True)
    await bench.use.ready("conversation-1")
    loop = Loop(bench)

    assert await loop.say(STATUS) == "Order 1183 is open. Total 129.00."
    assert "screen_look" not in [name for name, _ in loop.calls]


async def test_a_session_that_cannot_be_opened_is_looked_for_once_and_then_the_user_is_told():
    class Shut(OrderDesk):
        def screen(self) -> Any:
            raise ConnectionError("the application is not there")

    bench = await pictured([], app=Shut())
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert [name for name, _ in loop.calls] == ["screen_look"], "once: the model is not asked what to do"
    assert answer.startswith("There is no session with the application: ConnectionError.")
    assert bench.model.at == 0


async def test_where_the_model_has_no_tool_to_look_and_there_is_no_session_the_user_is_told():
    bench = await pictured([], open_early=True)
    loop = Loop(bench)

    answer = await loop.say(STATUS)

    assert "Its session is being opened" in answer and loop.calls == []
    await bench.use.stepper.opened_ahead(bench.use.key("conversation-1"))


# ── What the translator keeps, and what it does without it ───────────────────


async def test_a_conversation_that_is_no_longer_held_goes_on_from_what_cuga_holds_of_it():
    bench = await pictured([("click", "field", "Option"), ("type", "2"), ("key", "Enter")])
    loop = Loop(bench)
    with pytest.raises(OffScript):
        await loop.say(STATUS)  # the first model ends in the middle of the request, as a process does

    again = PictureStandIn(
        [("click", "field", "Order number"), ("type", "1183"), ("key", "Enter"), status], bench.seen
    )
    after = Loop(bench, bench.use.translator(again))
    after.messages = list(loop.messages)

    assert await after.go() == "Order 1183 is open. Total 129.00."
    first = told(again.requests[0]).splitlines()
    assert first[:3] == [STATUS, "", "So far, for this request:"]
    assert [line.split(": ")[0] for line in first[3:]] == [
        "- screen_look()",
        "- screen_type(element='e5', text='2')",
        "- screen_press(key='enter')",
    ], "each call that was made for the request"
    assert first[4].endswith('Done: type on field "Option". State: menu. Messages: Signed on as clerk.')


async def test_the_task_is_what_the_user_said_without_what_cuga_puts_after_it():
    bench = await pictured([("say", "Seen.")])
    await bench.call("screen_look")
    added = f"{STATUS}\n\n## Available Variables\n\n# Variables Summary\n\n## tool_result_call_1\n- Type: str"

    await bench.translator.bind_tools([]).ainvoke(
        [SystemMessage(content="# ROLE"), HumanMessage(content=added), HumanMessage(content=bench.screen())]
    )

    assert told(bench.model.requests[0]) == STATUS


async def test_a_stored_secret_is_named_to_the_model_and_typed_by_its_name():
    bench = await pictured(
        [("click", "field", "Option"), ("type", "secret:note"), ("say", "Typed.")], secrets=["note"]
    )
    loop = Loop(bench)

    await loop.say(STATUS)

    assert told(bench.model.requests[0]) == (
        f"{STATUS}\n\nTo type a stored secret, type secret:NAME in place of its value. Known names: note."
    )
    assert bench.app.screen().fields[0].value == "kept-out-of-sight", "the environment typed its value"
    assert "kept-out-of-sight" not in str(bench.model.requests)


async def test_two_conversations_are_kept_apart_and_only_so_many_are_kept():
    bench = await pictured([("say", "One."), ("say", "Two."), ("say", "Three.")])
    bench.translator = Translator(bench.model, bench.use, bench.use.picture_model, conversations=2)
    for thread in ("first", "second", "third"):
        bench.agent.hooks.thread_id = thread
        await bench.call("screen_look")
        loop = Loop(bench)
        await loop.say(f"A request of {thread}.")

    assert [told(request) for request in bench.model.requests] == [
        "A request of first.",
        "A request of second.",
        "A request of third.",
    ], "each begins with its own task"
    assert [key.conversation for key in bench.translator._talks] == ["second", "third"]


async def test_a_run_that_is_not_the_agents_own_is_answered_as_its_tools_answer_it():
    from langchain_core.runnables.config import var_child_runnable_config

    bench = await pictured([])
    token = var_child_runnable_config.set(
        {"configurable": {"thread_id": "sub_cuga_1", "cuga_hooks": object()}}
    )
    try:
        reply = await bench.translator.bind_tools([]).ainvoke([HumanMessage(content=STATUS)])
    finally:
        var_child_runnable_config.reset(token)

    assert not reply.tool_calls and "A sub-agent cannot use it" in reply.content and bench.model.at == 0


# ── The setting ──────────────────────────────────────────────────────────────


def test_an_environment_that_is_not_set_for_such_a_model_gives_it_no_translator():
    bench = Bench()

    assert bench.use.picture_model is None
    with pytest.raises(ValueError, match="it is not set for a model that reads pictures"):
        bench.use.translator(object())


def test_a_kind_that_gives_no_pictures_cannot_be_set_for_such_a_model():
    with pytest.raises(ValueError, match="the text_screen kind gives no pictures of its screen"):
        Bench(picture_model="fara")

    hides = Profile.model_validate(
        {"name": "desk", "kind": "text_screen", "signatures": [], "masks": [{"text": "secret"}]}
    )
    with pytest.raises(ValueError, match="gives no pictures"):
        Bench(picture_model="fara", profile=hides)  # masks stand around it, and give none either


def test_an_agent_is_given_its_model_behind_the_translator_only_where_the_environment_is_set_for_it():
    from cuga.backend.computer_use.adapter import for_an_agent

    model = PictureStandIn([], Seen())
    plain, pictured = Bench().use, PictureBench([]).use

    assert for_an_agent([plain], model=model)[1]["model"] is model, "by default: the model as it was given"
    assert for_an_agent([plain])[1]["model"] is None

    made = for_an_agent([pictured], model=model)[1]["model"]
    assert isinstance(made, Translator) and made.picture_model is model
    assert for_an_agent([pictured], model=made)[1]["model"] is made, (
        "a translator is not stood behind another"
    )
    with pytest.raises(ValueError, match="such a model has to be given to the agent"):
        for_an_agent([pictured])
    other = Bench(prefix="other").use
    with pytest.raises(ValueError, match="operates one application: the agent was given 2"):
        for_an_agent([pictured, other], model=model)


async def test_with_the_setting_off_no_picture_is_ever_taken():
    """The desk can give pictures here, and nothing asks it for one: the tools, the hook and a look are
    what they are without the setting."""
    bench = await pictured([], picture_model=None)
    await bench.call("screen_look")
    await bench.type("Option", "2")
    await bench.press("enter")
    bench.screen()

    assert bench.use.picture_model is None and bench.desk.pictures == 0
    assert sorted(bench.tools) == sorted(Bench().tools)
    assert bench.use.instructions() == Bench().use.instructions()


# ── Inside a real agent, and not inside a server ─────────────────────────────


async def test_an_agent_that_is_given_the_environment_stands_its_model_behind_the_translator(
    monkeypatch, tmp_path
):
    """``CugaAgent(model=..., environments=[...])`` is all that a deployment writes. The whole request runs
    through CUGA: its loop, its policies, the pause for the user."""
    from .test_agent_end_to_end import approval, settings_for_an_agent

    settings_for_an_agent(monkeypatch, tmp_path)
    bench = PictureBench([*CANCEL_1182, message])
    agent = await bench.use.create_agent(model=bench.model, reset_policy_storage=True, filesystem_sync=False)
    try:
        paused = await agent.invoke(CANCEL, thread_id="whole")
        asked_for = bench.use.pending("whole")
        done = await agent.invoke(None, thread_id="whole", action_response=approval(True))
    finally:
        await bench.use.aclose()
        await agent.aclose()

    assert isinstance(agent._model, Translator) and agent._model.picture_model is bench.model
    assert "needs your approval" in paused.answer and asked_for is not None
    assert done.answer == "Done. Order 1182 cancelled. Refund 147.00" and done.error is None
    assert bench.app.cancellations == [("1182", "the customer asked")]


async def test_a_server_is_not_given_such_an_environment():
    """A CUGA server takes its model from CUGA's settings, and that model calls tools."""
    from cuga.backend.computer_use.hosting import host

    with pytest.raises(ValueError, match="a CUGA server uses that one: take the setting out there"):
        await host([PictureBench([]).use], policy_system=object())


async def test_what_cuga_asks_of_its_model_beside_the_next_step_is_passed_on_to_the_picture_model():
    """A summary of a long conversation, for one: CUGA asks the agent's model for it, with no tools. The
    translator is a chat model like any other to CUGA, and the model behind it answers."""
    from langchain_core.language_models.chat_models import BaseChatModel

    class Answers:
        model_name = "a-model-that-reads-pictures"

        def __init__(self) -> None:
            self.asked: List[Any] = []

        async def ainvoke(self, messages: Any, config: Any = None, stop: Any = None) -> Any:
            self.asked.append(("waited for", messages))
            return Answer("A summary.")  # a model that is no chat model of LangChain's answers as it likes

        def invoke(self, messages: Any, config: Any = None, stop: Any = None) -> AIMessage:
            self.asked.append(("at once", messages))
            return AIMessage(content="A summary.")

    behind = Answers()
    bench = await pictured([])
    translator = bench.use.translator(behind)
    asked = [
        SystemMessage(content="Summarize this conversation."),
        HumanMessage(content="It went like this."),
    ]

    assert isinstance(translator, BaseChatModel) and translator.model_name == "a-model-that-reads-pictures"
    assert (await translator.ainvoke(asked)).content == "A summary."
    assert translator.invoke(asked).content == "A summary."
    assert [how for how, _ in behind.asked] == ["waited for", "at once"]
    assert [m.content for m in behind.asked[0][1]] == ["Summarize this conversation.", "It went like this."]
    assert bench.environments[-1].was_opened is False, "and nothing of the application was asked for it"


# ── A page with things to click, to choose and to answer ─────────────────────


class Page:
    """A page in memory that gives pictures, with the actions of the web: a link, a button, a field, a
    field that cannot be typed into, a choice, an answer and a checkbox, each in a row of its own. It
    keeps what was sent to it."""

    kind = "web"

    def __init__(self) -> None:
        self.sent: List[Any] = []
        self.values = {"Name": "", "Size": "small"}
        self.sizes: Any = ("small", "large")
        self.keys: Dict[str, str] = {}
        self.cursor: Optional[str] = None  # the element that holds the cursor of the page
        self.open_now = False

    def actions(self) -> Any:
        from cuga.backend.computer_use.web import BACK, CHOOSE, CLICK, PRESS, TYPE

        return (CLICK, TYPE, CHOOSE, PRESS, BACK)

    def _screen(self) -> Any:
        from cuga.backend.computer_use import Element, make_observation

        elements = [
            Element("e1", "link", "Orders"),
            Element("e2", "button", "Save"),
            Element("e3", "field", "Name", self.values["Name"], True),
            Element("e4", "field", "Number", "17", False),
            Element("e5", "choice", "Size", self.values["Size"], True, tuple(self.sizes)),
            Element("e6", "answer", "OK"),
            Element("e7", "checkbox", "News", "off", True),
        ]
        return make_observation(
            version=len(self.sent) + 1, stable=True, title="A form", address="app://form", elements=elements
        )

    async def open(self) -> Any:
        self.open_now = True
        return self._screen()

    async def observe(self) -> Any:
        return self._screen()

    async def act(self, action: Any, *, expected_version: int) -> Any:
        self.sent.append((action.name, dict(action.args)))
        if action.name == "type":
            self.values["Name"] = action.args["text"]
        if action.name == "choose":
            self.values["Size"] = action.args["option"]
        return self._screen()

    async def wait(self, *, timeout: float) -> Any:
        return self._screen()

    async def close(self) -> None:
        self.open_now = False

    async def picture(self) -> Picture:
        screen = self._screen()
        places = {one.id: Box(10, 10 + ROW * at, 300, 20) for at, one in enumerate(screen.elements)}
        return Picture(screen, IMAGE, WIDTH, 300, places, keys=dict(self.keys), cursor=self.cursor)

    async def at(self, x: float, y: float) -> Optional[str]:
        row = int((y - 10) // ROW)
        return f"e{row + 1}" if 10 <= x < 310 and 0 <= row < 7 and (y - 10) % ROW < 20 else None


class PageBench:
    """The adapter over one such page, with rules under which nothing asks, and the loop around it."""

    def __init__(self, script: List[Any], **options: Any) -> None:
        from cuga.backend.computer_use import Gate, GateRules
        from cuga.backend.computer_use.adapter import ComputerUse

        from .test_adapter import Agent

        self.page = Page()
        self.seen = Seen()
        profile = Profile.model_validate({"name": "form", "kind": "web", "signatures": []})
        free = GateRules(free=frozenset(["read", "navigate", "write", "destructive", "leave"]))
        self.use = ComputerUse(
            environment=lambda: self.page,
            profile=profile,
            gate=Gate(free),
            picture_model="fara",
            wrap=self.seen.wrap,
            open_early=True,
            **options,
        )
        self.agent = Agent()
        self.tools = {tool.name: tool for tool in self.use.tools()}
        self.model = PictureStandIn(script, self.seen)
        self.translator = self.use.translator(self.model)

    def screen(self) -> str:
        return self.use.hooks().before_llm_call(self.agent.hooks.thread_id).ephemeral_user_message

    async def run(self, words: str = "Fill in the form.") -> Any:
        await self.use.attach(self.agent)
        await self.use.ready("conversation-1")
        loop = Loop(self)  # type: ignore[arg-type]
        answer = await loop.say(words)
        return loop, answer


async def test_a_click_on_a_link_or_a_button_is_a_click_on_that_element():
    bench = PageBench([("click", "link", "Orders"), ("click", "button", "Save"), ("say", "Clicked.")])

    loop, answer = await bench.run()

    assert answer == "Clicked."
    assert loop.calls == [("web_click", {"element": "e1"}), ("web_click", {"element": "e2"})]
    assert bench.page.sent == [("click", {"element": "e1"}), ("click", {"element": "e2"})]


async def test_a_click_on_a_checkbox_is_a_click_though_a_checkbox_can_be_changed():
    """A field and a checkbox can both be changed. Only the field is typed into: a click on the checkbox
    is sent, and what is typed after it has nowhere to go."""
    bench = PageBench([("click", "checkbox", "News"), ("type", "yes"), ("say", "Ticked.")])
    bench.page.cursor = "e7"  # as a browser has it after the click

    loop, _ = await bench.run()

    assert loop.calls == [("web_click", {"element": "e7"})] and bench.page.sent == [
        ("click", {"element": "e7"})
    ]
    assert told(bench.model.requests[2]) == f"Current URL: app://form\n{NO_CURSOR}\n{NEXT}"


def picture_sent(request: List[Any], at: int = -1) -> bytes:
    """The newest picture of a request, as the model was sent it."""
    (part,) = [one for one in request[at]["content"] if one["type"] == "image_url"]
    return base64.b64decode(part["image_url"]["url"].split(",", 1)[1])


async def test_the_list_of_a_choice_is_drawn_into_the_picture_and_a_click_on_a_row_chooses():
    """A browser opens the list of a choice in a box of its own, which no picture of the page shows. A real
    model clicked a choice, saw nothing happen and clicked it again, four times, until its request ended."""
    bench = PageBench([("click", "choice", "Size"), ("click_option", "Size", "large"), ("say", "Chosen.")])

    loop, _ = await bench.run()

    assert told(bench.model.requests[1]) == (
        'Current URL: app://form\nThe list of "Size" is open: click the option you want, or type it.\n' + NEXT
    )
    rows, left_out = rows_of_a_list(Box(10, 10 + ROW * 4, 300, 20), ["small", "large"], (WIDTH, 300))
    opened, as_it_is = picture_sent(bench.model.requests[1]), picture_sent(bench.model.requests[0])
    assert left_out == 0 and [option for option, _ in rows] == ["small", "large"]
    assert pixel(as_it_is, *rows[1][1].middle) == (255, 255, 255) == pixel(opened, 350, 280), "the page"
    assert pixel(opened, rows[0][1].x + 290, rows[0][1].y + 12) == (200, 220, 250), (
        "the option that is chosen"
    )
    assert pixel(opened, rows[1][1].x + 290, rows[1][1].y + 12) == (255, 255, 255)
    assert opened != as_it_is and picture_sent(bench.model.requests[2]) == as_it_is, "and it is closed after"
    assert loop.calls == [("web_choose", {"element": "e5", "option": "large"})], "nothing was clicked"
    assert bench.page.values["Size"] == "large"


async def test_options_that_the_picture_has_no_room_for_are_counted_and_can_be_typed():
    bench = PageBench([("click", "choice", "Size"), ("type", "size 9"), ("say", "Chosen.")])
    bench.page.sizes = ["small", *(f"size {number}" for number in range(2, 10))]

    loop, _ = await bench.run()

    rows, left_out = rows_of_a_list(Box(10, 10 + ROW * 4, 300, 20), bench.page.sizes, (WIDTH, 300))
    assert (len(rows), left_out) == (6, 3), "the picture is 300 high, and the choice stands in the middle"
    assert told(bench.model.requests[1]).splitlines()[1] == (
        'The list of "Size" is open: click the option you want, or type it. '
        "3 more options have no room in it: type the one you want."
    )
    assert loop.calls == [("web_choose", {"element": "e5", "option": "size 9"})]


async def test_what_is_typed_into_a_choice_is_chosen_too():
    bench = PageBench([("click", "choice", "Size"), ("type", "large"), ("say", "Chosen.")])

    loop, _ = await bench.run()

    assert loop.calls == [("web_choose", {"element": "e5", "option": "large"})]
    assert picture_sent(bench.model.requests[2]) == picture_sent(bench.model.requests[0]), (
        "the list is closed"
    )


@pytest.mark.parametrize(
    "closes, said_then",
    [
        # A second click on the choice closes its list, as in a browser.
        (("click", "choice", "Size"), LIST_CLOSED),
        # A click beside the list closes it and does nothing else: the link that the click was aimed at
        # stood in a picture with the list drawn over the page.
        (("click", "link", "Orders"), LIST_CLOSED),
        (("key", "Escape"), LIST_CLOSED),
        # The keys that move through such a list in a browser are not followed. A real model pressed two
        # of them when a click of its own had gone beside the list.
        (("key", "ArrowUp", "Enter"), f"{LIST_CLOSED} {NO_KEYS_IN_A_LIST}"),
    ],
)
async def test_an_open_list_is_closed_by_whatever_is_not_a_click_on_one_of_its_rows(closes, said_then):
    bench = PageBench([("click", "choice", "Size"), closes, ("say", "Closed.")])

    loop, _ = await bench.run()

    plain = picture_sent(bench.model.requests[0])
    assert told(bench.model.requests[1]).splitlines()[1] == (
        'The list of "Size" is open: click the option you want, or type it.'
    )
    assert told(bench.model.requests[2]).splitlines()[1] == said_then
    assert [picture_sent(request) == plain for request in bench.model.requests] == [True, False, True], (
        "the list is in the picture exactly while it is open"
    )
    assert loop.calls == [] and bench.page.sent == [] and bench.page.values["Size"] == "small"


# ── A picture that is sent larger ────────────────────────────────────────────

LARGER = [
    ("click", "choice", "Size"),
    ("click_option", "Size", "large"),
    ("click", "field", "Name"),
    ("type", "Dana"),
    ("click", "button", "Save"),
    ("say", "Saved."),
]
THE_SAME_CALLS = [
    ("web_choose", {"element": "e5", "option": "large"}),
    ("web_type", {"element": "e3", "text": "Dana"}),
    ("web_click", {"element": "e2"}),
]


async def test_a_picture_is_sent_larger_where_the_environment_says_so_and_every_position_is_the_same_element():
    """A real model read order 1184 as 184 in a picture as large as the window, and read it right in
    one that was one and a half times as large. What it clicks in the larger picture is the element
    that stands there in the picture of the environment, and the row of a list that was drawn there."""
    bench = PageBench(list(LARGER), picture_scale=1.5)

    loop, answer = await bench.run()

    assert bench.translator.scale == 1.5
    assert [size_of(picture_sent(request)) for request in bench.model.requests] == [(600, 450)] * 6
    assert (loop.calls, answer) == (THE_SAME_CALLS, "Saved.")
    rows, _ = rows_of_a_list(Box(10, 10 + ROW * 4, 300, 20), ["small", "large"], (WIDTH, 300))
    chosen = rows[0][1]
    at = (round((chosen.x + 290) * 1.5), round((chosen.y + 12) * 1.5))
    assert pixel(picture_sent(bench.model.requests[1]), *at) == (200, 220, 250), (
        "the list is drawn into the picture before it is made larger: the option that is chosen"
    )


async def test_without_the_setting_a_picture_is_sent_as_the_environment_gave_it():
    bench = PageBench(list(LARGER))

    loop, _ = await bench.run()

    assert bench.use.picture_scale == 1 == bench.translator.scale
    sent = [picture_sent(request) for request in bench.model.requests]
    assert [one == IMAGE for one in sent] == [True, False, True, True, True, True], (
        "byte for byte, but for the one with the open list"
    )
    assert loop.calls == THE_SAME_CALLS


class InPixels(Dialect):
    """A family whose models answer with a place in the pixels of the picture that they were sent, and
    in no measure of their own."""

    name = "pixels"

    def __init__(self) -> None:
        self.sizes: List[Any] = []

    def request(self, moments: Any) -> List[Dict[str, Any]]:
        return [{"role": "user", "content": "the model of this test follows a script"}]

    def read(self, said: str, size: Any) -> Chosen:
        self.sizes.append(size)
        if said.startswith("done"):
            return Chosen(DONE, text="Saved.", name="done")
        x, y = said.split(",")
        return Chosen(CLICK, x=float(x), y=float(y), name="click")


class Says:
    """A model that answers what it was told to answer, one answer after the other."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)

    async def ainvoke(self, messages: Any, config: Any = None) -> Answer:
        return Answer(self.answers.pop(0))


async def test_a_dialect_is_told_how_large_the_picture_was_that_its_model_was_sent():
    """What a dialect is given to read a position by is the size of the picture as it was sent. So a
    family that answers in pixels of that picture needs to know nothing of the setting."""
    bench = PageBench([])
    dialect = InPixels()
    # "Save" stands at 10 to 310 across and 40 to 60 down in the picture of the page. Its middle in a
    # picture one and a half times as large is at 240 and 75.
    translator = Translator(Says("240,75", "done"), bench.use, dialect, scale=1.5)
    await bench.use.attach(bench.agent)
    await bench.use.ready("conversation-1")
    loop = Loop(bench, translator)  # type: ignore[arg-type]

    answer = await loop.say("Save it.")

    assert dialect.sizes == [(600, 450), (600, 450)]
    assert (loop.calls, answer) == ([("web_click", {"element": "e2"})], "Saved.")


@pytest.mark.parametrize("wrong", [0.5, 3.5, 0, "large", True, None])
def test_a_picture_is_sent_as_large_as_the_screen_or_up_to_three_times_larger(wrong):
    with pytest.raises(ValueError, match="picture_scale is how many times larger than the screen"):
        PageBench([], picture_scale=wrong)

    assert PageBench([], picture_scale=3).use.picture_scale == 3.0


async def test_a_double_click_marks_what_a_field_holds_and_is_no_click_on_anything_else():
    bench = PageBench(
        [
            ("double_click", "button", "Save"),
            ("triple_click", "field", "Name"),
            ("type", "Ada"),
            ("say", "Typed."),
        ]
    )

    loop, _ = await bench.run()

    assert (
        told(bench.model.requests[1])
        == f"Current URL: app://form\ndouble_click is not available here: click once.\n{NEXT}"
    )
    assert 'The cursor is in the field "Name".' in told(bench.model.requests[2])
    assert loop.calls == [("web_type", {"element": "e3", "text": "Ada"})], "the button was not clicked"


async def test_what_is_typed_does_not_go_into_a_field_that_cannot_be_typed_into():
    bench = PageBench([("click", "field", "Number"), ("type", "18"), ("type", "18"), ("say", "No.")])

    loop, _ = await bench.run()

    # A click on it is a click, as on anything that is no field to type into. It holds no cursor after it.
    assert loop.calls == [("web_click", {"element": "e4"})]
    assert told(bench.model.requests[2]) == f"Current URL: app://form\n{NO_CURSOR}\n{NEXT}"
    assert bench.page.values == {"Name": "", "Size": "small"}


async def test_what_is_typed_does_not_go_to_a_button_that_holds_the_cursor_of_the_page():
    """A button that was clicked holds the cursor of the page, as a browser has it. Nothing can be typed
    into it, and the application is not asked to try."""
    for held_by in ("e2", "e4"):  # the button, and the field that cannot be typed into
        bench = PageBench([("type", "Ada"), ("say", "No.")])
        bench.page.cursor = held_by

        loop, _ = await bench.run()

        assert loop.calls == [] and bench.page.sent == [], held_by
        assert told(bench.model.requests[1]) == f"Current URL: app://form\n{NO_CURSOR}\n{NEXT}"


async def test_a_key_that_stands_for_an_element_of_the_screen_is_a_click_on_that_element():
    bench = PageBench([("key", "Enter"), ("key", "Tab"), ("say", "Answered.")])
    bench.page.keys = {"enter": "e6"}

    loop, _ = await bench.run()

    assert loop.calls == [("web_click", {"element": "e6"}), ("web_press", {"key": "tab"})]
    assert bench.page.sent[0] == ("click", {"element": "e6"}), "as the key answers a box of a browser"


async def test_going_back_is_the_action_of_the_environment():
    bench = PageBench([("back",), ("say", "Back.")])

    loop, _ = await bench.run()

    assert loop.calls == [("web_back", {})] and bench.page.sent == [("back", {})]


async def test_when_no_call_is_left_no_approval_is_asked_for_either():
    """The last tool said that its action needs approval, and CUGA says that no call is left. The call for
    the approval would not be run: the model is told to end, and what it says is the answer."""
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import (
        TOOL_BUDGET_EXHAUSTED_INSTRUCTION,
    )

    bench = await pictured([*CANCEL_1182, ("say", "The order is not cancelled: I ran out of steps.")])
    loop = Loop(bench)
    assert await loop.say(CANCEL) == "(the user is asked)"
    waiting = bench.use.pending("conversation-1")
    loop.messages.pop()  # the call for the approval was not made: no call was left for it
    sent = [*loop.sent(), HumanMessage(content=TOOL_BUDGET_EXHAUSTED_INSTRUCTION)]

    reply = await bench.translator.ainvoke(sent, config={})

    assert not reply.tool_calls and reply.content == "The order is not cancelled: I ran out of steps."
    assert bench.use.pending("conversation-1") == waiting and bench.app.cancellations == []


async def test_an_action_on_a_screen_that_changed_under_it_is_told_and_chosen_again():
    """The application went on between the picture and the action. The tool refuses, as it refuses every
    model, and says so. The model reads that with the screen as it is now and chooses again."""
    bench = await pictured([("click", "field", "Option"), ("type", "2"), ("say", "Typed.")])
    loop = Loop(bench)
    typed, changed = bench.tools["screen_type"].coroutine, []

    async def after_a_change(**arguments: Any) -> str:
        if not changed:
            changed.append(bench.app.type("Option", "9"))  # the application writes into its own field
        return await typed(**arguments)

    bench.tools["screen_type"].coroutine = after_a_change

    assert await loop.say(STATUS) == "Typed."

    assert [name for name, _ in loop.calls] == ["screen_look", "screen_type", "screen_type"]
    assert told(bench.model.requests[2]) == (
        "Current URL: MENU\nNot done: the screen changed before the action could be taken. Nothing was "
        f"sent. The screen as it is now is shown.\n{NEXT}"
    )
    assert bench.app.screen().fields[0].value == "2" and bench.model.at == 3


async def test_an_answer_in_a_given_form_is_asked_of_the_picture_model_and_the_translator_prints_little():
    class Forms:
        def with_structured_output(self, schema: Any, method: str = "") -> Any:
            return ("formed", schema, method)

    bench = await pictured([])
    translator = bench.use.translator(Forms())

    assert translator.with_structured_output(dict, method="json_mode") == ("formed", dict, "json_mode")
    assert "ComputerUse" not in repr(translator) and "Forms" not in repr(translator)
    assert translator.model_name == "Forms"
