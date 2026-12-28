"""A question that a page asks in a box of the browser's own, in a real browser.

The page stands still while such a box is open: the click that opened it does not
end, and the page cannot be read. The environment holds the box open and shows it
as the screen of that moment, with its answers as elements. Yes is a change, and
goes through the gate like any other. No changes nothing.

The application is the page of questions of the web order desk.
"""

from __future__ import annotations

import asyncio
import gc
import time
from typing import Any, Dict

import pytest

from cuga.backend.computer_use import (
    Action,
    Effect,
    GateRules,
    InvalidAction,
    Secret,
    SessionClosed,
    StaleObservation,
    render,
)
from cuga.backend.computer_use.stepper import ACTED, APPROVAL_NEEDED, BLOCKED
from cuga.backend.computer_use.web import QUESTION_ADDRESS, QUESTION_TITLE, SignIn

from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.draft import draft_procedure
from cuga.backend.computer_use.profile import Profile
from tests.unit.computer_use.test_agent_end_to_end import ScriptedModel, approval, settings_for_an_agent

from .conftest import CREDENTIALS, element
from .test_web_pictures import Watcher
from .test_web_agent_end_to_end import clicking, confirming, look
from .test_web_both_ways import desk

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="module")]

ASKS_TO_DELETE = 'The page "Order desk: questions" asks: "Delete customer 7?"'


def click(observation, role, name) -> Action:
    return Action("click", {"element": element(observation, role, name)})


async def do(environment, observation, action):
    return await environment.act(action, expected_version=observation.version)


async def asked(web, button="Delete", **options):
    """A session on the page of questions, the page as it was read, and the question that ``button`` opens."""
    app = web.app()
    environment = web.environment(app, path="/asks", sign_in=None, **options)
    page = await environment.open()
    question = await do(environment, page, click(page, "button", button))
    return app, environment, page, question


def shown(observation):
    return [(e.role, e.name, e.value, e.editable) for e in observation.elements]


# ── The question is a screen ─────────────────────────────────────────────────


async def test_a_question_in_a_box_of_the_browsers_own_is_a_screen_with_its_answers(web):
    app, _environment, page, question = await asked(web)

    assert (question.title, question.address) == (QUESTION_TITLE, QUESTION_ADDRESS)
    assert question.messages == (ASKS_TO_DELETE,), "the question, and the page that asks it"
    assert shown(question) == [("answer", "OK", "", False), ("answer", "Cancel", "", False)]
    assert question.body == "Delete customer 7?", (
        "what the box says, as a person who approves an answer reads it"
    )
    assert question.stable, "the page stands still until it is answered"
    assert question.version == page.version + 1, "a question is another screen"
    assert app.answered == [], "nothing is answered for anybody"


async def test_yes_lets_the_page_go_on_once(web):
    app, environment, _page, question = await asked(web)

    yes = click(question, "answer", "OK")
    after = await do(environment, question, yes)

    assert app.answered == [("deleted", "")] and environment.sent[-1] == yes
    assert after.title == "Order desk: questions" and "Done: deleted" in after.body
    assert after.messages == ('The page asked: "Delete customer 7?" It was answered yes.',)
    assert after.version > question.version


async def test_no_changes_nothing_and_the_next_reading_says_so(web):
    app, environment, page, question = await asked(web)

    after = await do(environment, question, click(question, "answer", "Cancel"))

    assert app.answered == [] and "Nothing was done yet." in after.body
    assert after.messages == ('The page asked: "Delete customer 7?" It was answered no.',)
    assert element(after, "button", "Delete") == element(page, "button", "Delete"), "the page keeps its ids"

    then = await do(environment, after, click(after, "button", "Count"))

    assert then.messages == (), "what was asked before is not told again"
    assert "Counted" in then.body, "and the next action is waited for like any other"


async def test_the_page_of_the_older_kind_can_be_told_yes(web):
    app = web.app()
    environment = web.environment(app, path="/classic", sign_in=None)
    page = await environment.open()

    question = await do(environment, page, click(page, "button", "Delete"))
    after = await do(environment, question, click(question, "answer", "OK"))

    assert question.messages == ('The page "Order desk: customer" asks: "Delete this customer?"',)
    assert app.deleted == 1 and "The customer was deleted" in after.body


async def test_the_ids_of_the_answers_were_never_used_in_the_session(web):
    _app, environment, page, question = await asked(web)
    before = {e.id for e in page.elements}

    again = await do(environment, question, click(question, "answer", "Cancel"))
    second = await do(environment, again, click(again, "button", "Delete"))

    answers = {e.id for e in question.elements}
    assert not answers & before
    assert not {e.id for e in second.elements} & (answers | before), "another question, other ids"


# ── It is shown at once, and nothing waits for a page that stands still ──────


async def test_a_question_is_shown_at_once_and_no_wait_uses_up_its_limit(web):
    app = web.app()
    environment = web.environment(app, path="/asks", sign_in=None, settle_timeout=5.0)
    page = await environment.open()

    began = time.monotonic()
    question = await do(environment, page, click(page, "button", "Delete"))
    opened = time.monotonic() - began
    began = time.monotonic()
    looked = await environment.observe()
    waited = await environment.wait(timeout=3.0)
    reading = time.monotonic() - began

    assert opened < 1.5, f"the action came back after {opened:.2f} s"
    assert reading < 0.5, f"looking and waiting took {reading:.2f} s on a page that stands still"
    assert looked == question and waited == question


async def test_the_click_that_opened_a_question_is_no_failure_when_its_own_limit_passes(web):
    """The click does not end before the box is answered, and it has a limit of its own. A person may take
    minutes to approve an answer."""
    loop, forgotten = asyncio.get_running_loop(), []
    before = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: forgotten.append(context.get("message")))
    try:
        app, environment, _page, question = await asked(web, action_timeout=0.3)
        await asyncio.sleep(0.8)
        after = await do(environment, question, click(question, "answer", "OK"))
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(before)

    assert app.answered == [("deleted", "")] and "Done: deleted" in after.body
    assert forgotten == [], "the click ended at its own limit, and that was taken note of"


# ── Only the question can be answered ────────────────────────────────────────


async def test_while_a_question_is_open_nothing_else_can_be_done(web):
    app, environment, page, question = await asked(web)

    for action in (
        Action("press", {"key": "enter"}),
        Action("press", {"key": "escape"}),
        Action("back", {}),
        Action("click", {"element": element(page, "button", "Count")}),
        Action("type", {"element": element(question, "answer", "OK"), "text": "yes"}),
    ):
        with pytest.raises(InvalidAction, match="answer"):
            await do(environment, question, action)

    assert app.answered == [] and await environment.observe() == question, "nothing was sent or answered"


async def test_an_answer_that_names_an_old_version_is_refused(web):
    app, environment, page, question = await asked(web)

    with pytest.raises(StaleObservation):
        await environment.act(click(question, "answer", "OK"), expected_version=page.version)

    assert app.answered == [] and await environment.observe() == question


async def test_a_question_that_opens_by_itself_makes_a_waiting_action_stale(web):
    """The page asks a moment after a click, with nobody acting. An action that was chosen on the page as
    it was is refused, nothing is sent, and the question is the screen."""
    app, environment, _page, later = await asked(web, button="Ask me later")
    assert later.title == "Order desk: questions", "the question has not come yet"
    await asyncio.sleep(0.8)

    began = time.monotonic()
    with pytest.raises(StaleObservation):
        await do(environment, later, click(later, "button", "Count"))
    refused = time.monotonic() - began

    question = await environment.observe()
    assert question.messages == ('The page "Order desk: questions" asks: "Are you still there?"',)
    assert refused < 1.0 and app.answered == []
    after = await do(environment, question, click(question, "answer", "OK"))
    assert app.answered == [("stayed", "")] and "Done: stayed" in after.body


# ── More than a yes or a no ──────────────────────────────────────────────────


async def test_a_box_that_asks_for_words_has_a_field_that_holds_what_it_offers(web):
    app, environment, _page, question = await asked(web, button="Rename")

    assert question.messages == ('The page "Order desk: questions" asks: "New name for customer 7?"',)
    assert shown(question) == [
        ("field", "Answer", "Ada", True),
        ("answer", "OK", "", False),
        ("answer", "Cancel", "", False),
    ]

    typed = await do(
        environment,
        question,
        Action("type", {"element": element(question, "field", "Answer"), "text": "Grace"}),
    )

    assert shown(typed)[0] == ("field", "Answer", "Grace", True) and typed.version == question.version + 1
    assert app.answered == [] and environment.sent[-1].name == "type", "typing answers nothing"
    with pytest.raises(InvalidAction, match="answer"):
        await do(environment, typed, click(typed, "field", "Answer"))

    after = await do(environment, typed, click(typed, "answer", "OK"))

    assert app.answered == [("renamed", "Grace")]
    assert after.messages == ('The page asked: "New name for customer 7?" It was answered "Grace".',)


async def test_a_box_that_asks_for_words_takes_what_it_offers_and_can_be_told_no(web):
    app, environment, _page, question = await asked(web, button="Rename")
    again = await do(environment, question, click(question, "answer", "Cancel"))
    assert app.answered == [] and again.messages == (
        'The page asked: "New name for customer 7?" It was answered no.',
    )

    question = await do(environment, again, click(again, "button", "Rename"))
    await do(environment, question, click(question, "answer", "OK"))

    assert app.answered == [("renamed", "Ada")]


async def test_a_stored_secret_that_answers_a_box_is_shown_nowhere(web):
    app, environment, _page, question = await asked(web, button="Unlock")

    typed = await do(
        environment,
        question,
        Action("type", {"element": element(question, "field", "Answer"), "text": Secret("note")}),
    )
    after = await do(environment, typed, click(typed, "answer", "OK"))

    secret = CREDENTIALS["note"]
    assert app.answered == [("unlocked", secret)], "the application was given the value"
    for observation in (typed, after):
        assert secret not in render(observation).text and secret not in observation.address
    assert "(hidden)" in after.body and "(hidden)" in after.messages[0]


async def test_no_picture_is_given_from_the_moment_a_secret_is_typed_as_an_answer(web):
    """The page draws the word it was given the moment the box is answered, before anything has read
    the page. So the pictures stop when the word is typed, and come back when a reading finds it nowhere."""
    environment = web.environment(web.app(), path="/asks", sign_in=None)
    page = await environment.open()
    watcher = Watcher(environment.pictures())
    try:
        # Somebody watches before the page asks. A page that asks stands still, and on some systems a
        # browser draws no picture of it for one who begins to watch only then.
        await watcher.until(1)
        question = await do(environment, page, click(page, "button", "Unlock"))
        held = await watcher.quiet()

        typed = await do(
            environment,
            question,
            Action("type", {"element": element(question, "field", "Answer"), "text": Secret("note")}),
        )
        after = await do(environment, typed, click(typed, "answer", "OK"))
        await asyncio.sleep(1.0)

        assert "(hidden)" in after.body, "the page shows the word"
        assert len(watcher.got) == held, "the page was drawn with the word on it, and no picture was given"

        await do(environment, after, click(after, "button", "Sign off"))

        await watcher.until(held + 1)  # the page as it is now, with the word nowhere
    finally:
        await watcher.stop()


async def test_what_the_page_said_before_it_asked_is_told_with_the_question(web):
    app, environment, _page, question = await asked(web, button="Empty")

    assert question.messages == (
        'The page said: "This cannot be undone"',
        'The page "Order desk: questions" asks: "Delete everything?"',
    )

    after = await do(environment, question, click(question, "answer", "Cancel"))

    assert (
        after.messages == ('The page asked: "Delete everything?" It was answered no.',) and app.answered == []
    )


async def test_what_a_page_says_and_asks_after_an_answer_is_told_in_the_order_it_came(web):
    app, environment, _page, first = await asked(web, button="Archive")

    second = await do(environment, first, click(first, "answer", "OK"))

    assert second.messages == (
        'The page asked: "Archive customer 7?" It was answered yes.',
        'The page said: "An archived customer cannot be changed"',
        'The page "Order desk: questions" asks: "Archive the orders of customer 7 too?"',
    )
    await do(environment, second, click(second, "answer", "OK"))
    assert app.answered == [("archived", "")]


async def test_what_a_page_says_while_its_answer_is_on_the_way_back_is_told_after_the_answer(web):
    """The page goes on the moment it is answered, and what it says next can be taken in before the answer
    has come back to whoever gave it. The answer still stands first: that is the order things happened in."""
    _app, environment, _page, first = await asked(web, button="Archive")
    asking = environment._asking  # noqa: SLF001
    box = asking.box

    class ComesBackLate:
        """Answers the box, and comes back only when what the page said next has been taken in."""

        async def accept(self, *words):
            await box.accept(*words)
            await asyncio.sleep(0.4)

        dismiss = box.dismiss

    asking.box = ComesBackLate()

    second = await do(environment, first, click(first, "answer", "OK"))

    assert second.messages[:2] == (
        'The page asked: "Archive customer 7?" It was answered yes.',
        'The page said: "An archived customer cannot be changed"',
    )


async def test_a_second_question_right_after_the_first_is_asked_as_well(web):
    app, environment, _page, first = await asked(web, button="Close the year")

    second = await do(environment, first, click(first, "answer", "OK"))

    assert second.messages == (
        'The page asked: "Close the year?" It was answered yes.',
        'The page "Order desk: questions" asks: "Really close the year?"',
    )
    assert second.version > first.version and app.answered == []

    after = await do(environment, second, click(second, "answer", "OK"))

    assert app.answered == [("closed", "")] and "Done: closed" in after.body


# ── Where nobody is there to answer ──────────────────────────────────────────


async def test_a_question_while_a_session_is_opened_is_answered_no_and_told(web):
    environment = web.environment(web.app(), path="/asks?first=1", sign_in=None)

    page = await environment.open()

    assert page.title == "Order desk: questions" and "A new visit." in page.body
    assert page.messages == ('The page asked: "Restore the last visit?" It was answered no.',)


async def test_a_question_at_sign_off_is_answered_no_and_the_session_is_closed(web):
    app = web.app()
    environment = web.environment(app, path="/asks", sign_in=SignIn(sign_out="Leave"), action_timeout=6.0)
    await environment.open()

    began = time.monotonic()
    await environment.close()

    # A box that was held open would keep the click that opened it waiting for all of its six seconds.
    assert time.monotonic() - began < 3.0 and app.answered == []
    with pytest.raises(SessionClosed):
        await environment.observe()


async def test_a_session_is_closed_with_a_question_open(web):
    app, environment, _page, question = await asked(web)

    began = time.monotonic()
    await environment.close()

    assert time.monotonic() - began < 2.0 and app.answered == []
    with pytest.raises(SessionClosed):
        await do(environment, question, click(question, "answer", "OK"))


async def test_a_session_with_a_question_open_declines_it_and_still_signs_off(web):
    app = web.app()
    environment = web.environment(app, path="/asks", sign_in=SignIn(sign_out="Sign off"))
    page = await environment.open()
    await do(environment, page, click(page, "button", "Delete"))

    await environment.close()

    assert app.answered == [("signed-off", "")], "the question was declined, and then the session signed off"


# ── Questions that come at other moments ─────────────────────────────────────


async def test_a_question_from_a_page_that_has_just_come_names_the_page_by_its_address(web):
    """The page that asks was never read: it asks while it is loaded. So it is named by where it is."""
    app, environment, page, _question = await asked(web)
    page = await do(environment, _question, click(_question, "answer", "Cancel"))

    question = await do(environment, page, click(page, "link", "Come back later"))

    assert question.messages == (f'The page at {app.address}/asks?first=1 asks: "Restore the last visit?"',)
    after = await do(environment, question, click(question, "answer", "OK"))
    assert "The last visit was restored." in after.body


async def _asks_now(environment) -> None:
    """The page opens a box at once, by itself, as a timer of its own would."""
    await environment._page.evaluate("() => { setTimeout(() => confirm('Now?'), 0); }")  # noqa: SLF001
    await asyncio.sleep(0.3)


async def test_a_question_that_opens_while_the_page_is_read_for_an_action_makes_the_action_stale(web):
    _app, environment, page, question = await asked(web)
    page = await do(environment, question, click(question, "answer", "Cancel"))
    read = environment._read  # noqa: SLF001

    async def reads_as_the_page_asks(limit=None):
        environment._read = read  # noqa: SLF001 - this once
        await _asks_now(environment)
        return await read(limit)

    environment._read = reads_as_the_page_asks  # noqa: SLF001

    with pytest.raises(StaleObservation):
        await do(environment, page, click(page, "button", "Count"))

    assert (await environment.observe()).body == "Now?"


@pytest.mark.parametrize("action", ["a click", "a key"])
async def test_a_question_that_opens_while_an_action_is_made_ready_makes_the_action_stale(web, action):
    """Nothing is sent to a page that has begun to ask, whether the action still has to find its element
    or is ready to go: a key that is sent to a page that asks goes nobody knows where."""
    _app, environment, page, question = await asked(web, action_timeout=0.5)
    page = await do(environment, question, click(question, "answer", "Cancel"))
    sent, prepare = list(environment.sent), environment._prepare  # noqa: SLF001

    async def asks_while_it_is_made_ready(chosen, current):
        await _asks_now(environment)
        return await prepare(chosen, current)

    environment._prepare = asks_while_it_is_made_ready  # noqa: SLF001
    chosen = click(page, "button", "Count") if action == "a click" else Action("press", {"key": "tab"})

    with pytest.raises(StaleObservation):
        await do(environment, page, chosen)

    assert environment.sent == sent, "nothing was sent"
    assert (await environment.observe()).body == "Now?"


async def test_a_page_with_a_clock_is_another_screen_after_its_question_whatever_it_shows(web):
    """A page whose clock goes on is the same screen from one reading to the next. A question is another
    screen, and so is the page after it, also when it shows what it showed before the question."""
    app = web.app(clock_ms=40)
    environment = web.environment(app, path="/asks", sign_in=None)
    page = await environment.open()
    for _ in range(50):
        if page.changing:
            break
        await asyncio.sleep(0.1)
        page = await environment.observe()
    assert page.changing, "the clock is known as a part that changes by itself"

    first = await do(environment, page, click(page, "button", "Delete"))
    declined = await do(environment, first, click(first, "answer", "Cancel"))
    second = await do(environment, declined, click(declined, "button", "Delete"))
    again = await do(environment, second, click(second, "answer", "Cancel"))

    assert again.messages == declined.messages and again.changing, "the page shows what it showed before"
    assert again.version > second.version and again.digest != second.digest
    assert app.answered == []
    await asyncio.sleep(0.3)
    assert (await environment.observe()).version == again.version, (
        "and from then on its clock is its clock again"
    )


async def test_what_a_cancelled_action_does_to_the_page_it_has_done_when_the_cancellation_comes_back(web):
    """The button lies under a layer for a while, and the click waits for the layer to go. Whoever asked
    for the click gives up meanwhile. The browser's driver has the click all the same and cannot be told
    to drop it: so the action is seen out before the cancellation comes back. Nothing is clicked later,
    when everybody has moved on."""
    app = web.app()
    environment = web.environment(app, path="/covered?for=1800", sign_in=None, action_timeout=8.0)
    page = await environment.open()

    acting = asyncio.ensure_future(do(environment, page, click(page, "button", "Save")))
    await asyncio.sleep(0.25)
    acting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acting
    await asyncio.sleep(0.5)  # what the click sent is on its way to the server
    by_then = app.saved
    await asyncio.sleep(2.2)  # longer than the layer stays

    assert app.saved == by_then, "nothing is clicked after the action has come back"


async def test_a_cancelled_action_that_can_never_be_taken_comes_back_within_its_own_limit(web):
    app = web.app()
    environment = web.environment(app, path="/covered", sign_in=None, action_timeout=0.6)
    page = await environment.open()

    acting = asyncio.ensure_future(do(environment, page, click(page, "button", "Save")))
    await asyncio.sleep(0.1)
    began = time.monotonic()
    acting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acting

    assert time.monotonic() - began < 2.0 and app.saved == 0


async def test_a_session_that_is_opened_again_after_it_was_cut_with_a_question_open_starts_without_it(web):
    _app, environment, _page, question = await asked(web)
    environment.drop()

    again = await environment.open()

    assert again.title == "Order desk: questions" and again.version != question.version
    assert await environment.observe() == again


# ── The gate ─────────────────────────────────────────────────────────────────

# The page of questions as a state, and nothing about the questions it asks.
PAGE_ONLY: Dict[str, Any] = {
    "name": "web-order-desk",
    "kind": "web",
    "signatures": [{"state": "questions", "address": {"pattern": "https?://[^/]+/asks(\\?.*)?"}}],
    "effects": [
        {"state": "questions", "action": "click", "target": {"role": "button"}, "effect": "navigate"},
    ],
}


async def test_yes_asks_the_person_and_the_summary_quotes_the_question(web):
    made = desk(web, profile=PAGE_ONLY, procedures=[], path="/asks", sign_in=None)
    await made.stepper.look(made.key)

    opened = await made.click("button", "Delete")
    needed = await made.click("answer", "OK")

    assert opened.outcome == ACTED and opened.state is None, "a question is no state of the page that asks it"
    assert f"Messages: {ASKS_TO_DELETE}." in opened.text
    assert needed.outcome == APPROVAL_NEEDED and needed.effect is Effect.WRITE
    assert needed.request.summary == (
        f'On "{QUESTION_TITLE}" (a state that is not recognised): click on "OK". '
        "The screen says: Delete customer 7? It may change data."
    )
    assert made.app.answered == []

    done = await made.stepper.confirm(made.key, needed.request.id, by="the user")

    assert done.outcome == ACTED and made.app.answered == [("deleted", "")]


async def test_no_asks_nobody(web):
    made = desk(web, profile=PAGE_ONLY, procedures=[], path="/asks", sign_in=None)
    await made.stepper.look(made.key)
    await made.click("button", "Delete")

    refused = await made.click("answer", "Cancel")

    assert refused.outcome == ACTED and refused.effect is Effect.READ and made.app.answered == []


async def test_a_run_that_may_only_read_can_say_no_and_cannot_say_yes(web):
    made = desk(
        web, rules=GateRules(read_only=True), profile=PAGE_ONLY, procedures=[], path="/asks", sign_in=None
    )
    await made.stepper.look(made.key)
    await made.click("button", "Delete")

    blocked = await made.click("answer", "OK")
    left = await made.click("answer", "Cancel")

    assert blocked.outcome == BLOCKED and left.outcome == ACTED and made.app.answered == []


# ── A procedure ──────────────────────────────────────────────────────────────

# A deployment that knows the question its application asks before it deletes.
KNOWS_THE_QUESTION: Dict[str, Any] = {
    **PAGE_ONLY,
    "signatures": [
        *PAGE_ONLY["signatures"],
        {
            "state": "asks_to_delete",
            "address": QUESTION_ADDRESS,
            "message": {"pattern": 'The page ".*" asks: "Delete customer [0-9]+\\?"'},
        },
    ],
    "effects": [
        *PAGE_ONLY["effects"],
        {
            "state": "asks_to_delete",
            "action": "click",
            "target": {"role": "answer", "name": "OK"},
            "effect": "destructive",
        },
    ],
}


def _deletes(button: str) -> Dict[str, Any]:
    return {
        "name": "delete-customer",
        "description": "Delete the customer.",
        "params": {},
        "effects": ["read", "navigate", "destructive"],
        "steps": [
            {
                "id": "ask",
                "expect": "questions",
                "action": {"name": "click", "target": {"role": "button", "name": button}},
                "then": "asks_to_delete",
            },
            {
                "id": "say-yes",
                "expect": "asks_to_delete",
                "action": {"name": "click", "target": {"role": "answer", "name": "OK"}},
                "then": "questions",
                "checks": [{"message": {"pattern": ".*It was answered yes\\."}}],
            },
        ],
    }


async def test_a_procedure_answers_the_question_it_expects_in_a_step_of_its_own(web):
    made = desk(
        web,
        rules=GateRules(procedure_approval="never"),
        profile=KNOWS_THE_QUESTION,
        procedures=[_deletes("Delete")],
        path="/asks",
        sign_in=None,
    )

    report = await made.runner.start(made.key, "delete-customer", {})

    assert report.done, report
    assert made.app.answered == [("deleted", "")]
    assert made.steps(report.result.run) == ["ask", "say-yes"]


async def test_a_procedure_stops_at_a_question_it_does_not_expect(web):
    """The same steps on a button that asks something else. The question is no state that the procedure
    knows: it stops there, answers nothing, and the question is left for whoever takes over."""
    made = desk(
        web,
        rules=GateRules(procedure_approval="never"),
        profile=KNOWS_THE_QUESTION,
        procedures=[_deletes("Empty")],
        path="/asks",
        sign_in=None,
    )

    report = await made.runner.start(made.key, "delete-customer", {})

    assert report.outcome == "unexpected_state" and made.app.answered == []
    assert made.steps(report.result.run) == ["ask"]
    left = made.page()
    assert left.messages[-1] == 'The page "Order desk: questions" asks: "Delete everything?"'


# ── From a recorded run to a procedure ───────────────────────────────────────


async def test_a_run_that_answered_a_question_drafts_a_procedure_that_answers_that_question_only(web):
    """Nothing is known about the application. A run is taken step by step, and a person approves each
    step. The procedure that is drafted from it knows the question by what it asked: it deletes by code
    on another desk, and a question that asks something else is no state it knows."""
    nothing_known = {"name": "web-order-desk", "kind": "web", "signatures": []}
    recorded = desk(web, profile=nothing_known, procedures=[], path="/asks", sign_in=None)
    await recorded.stepper.look(recorded.key)
    for role, name in (("button", "Delete"), ("answer", "OK")):
        result = await recorded.click(role, name)
        result = await recorded.stepper.confirm(recorded.key, result.request.id, by="dana")
        assert result.acted, result.text

    draft = draft_procedure(
        recorded.journal.entries(recorded.stepper.record(recorded.key).run), name="delete-customer"
    )

    assert draft.signatures == [
        {"state": "asks", "address": {"pattern": r"https?://[^/]+/asks(\?.*)?"}},
        {
            "state": "about-question",
            "address": QUESTION_ADDRESS,
            "message": {
                "pattern": r'The\ page\ "Order\ desk:\ questions"\ asks:\ "Delete\ customer\ [0-9]+\?"'
            },
        },
    ]
    drafted = {"name": "web-order-desk", "kind": "web", "signatures": draft.signatures}
    again = desk(
        web,
        rules=GateRules(procedure_approval="never"),
        profile=drafted,
        procedures=[draft.procedure],
        path="/asks",
        sign_in=None,
    )

    done = await again.runner.start(again.key, "delete-customer", {})

    assert done.done, done.text
    assert again.app.answered == [("deleted", "")] and recorded.app.answered == [("deleted", "")]
    _app, _environment, _page, other = await asked(web, button="Empty")
    assert Profile.model_validate(drafted).recognise(other).state is None, (
        "another question is another screen"
    )


# ── Through a real agent ─────────────────────────────────────────────────────


def reporting_the_result(screen: str, last: str) -> str:
    return next(line for line in screen.splitlines() if line.startswith(("Done:", "Nothing was done")))


class Asked:
    """A real ``CugaAgent`` with a scripted model on the page of questions, in a real browser."""

    def __init__(self, web, plan, **options: Any) -> None:
        self.app = web.app()
        self.model = ScriptedModel({"customer 7": plan})
        self.use = ComputerUse(
            environment=lambda: web.environment(self.app, path="/asks", sign_in=None),
            profile=Profile.model_validate(PAGE_ONLY),
            **options,
        )
        self.agent: Any = None

    async def __aenter__(self) -> "Asked":
        self.agent = await self.use.create_agent(
            model=self.model, reset_policy_storage=True, filesystem_sync=False
        )
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.use.aclose()
        await self.agent.aclose()

    async def waits(self, thread: str) -> bool:
        state = await self.agent.graph.aget_state({"configurable": {"thread_id": thread}})
        return state.next == ("WaitForResponse",)


async def test_an_agent_says_yes_to_a_question_once_its_user_has_agreed(web, monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)
    plan = [look, clicking("button", "Delete"), clicking("answer", "OK"), confirming, reporting_the_result]

    async with Asked(web, plan) as bench:
        paused = await bench.agent.invoke("Delete customer 7.", thread_id="deletes")

        assert await bench.waits("deletes") and bench.app.answered == [], "nothing is answered meanwhile"
        assert "Delete customer 7?" in paused.answer, "the user is shown what the page asks"
        assert bench.use.pending("deletes").summary == (
            f'On "{QUESTION_TITLE}" (a state that is not recognised): click on "OK". '
            "The screen says: Delete customer 7? It may change data."
        )

        done = await bench.agent.invoke(None, thread_id="deletes", action_response=approval(True))

    assert bench.app.answered == [("deleted", "")] and done.answer == "Done: deleted"
    assert len(bench.model.seen) == 5, "one model call for the answer to the question, and no more"


async def test_an_agent_says_no_to_a_question_with_nobody_asked(web, monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)
    plan = [look, clicking("button", "Delete"), clicking("answer", "Cancel"), reporting_the_result]

    async with Asked(web, plan) as bench:
        done = await bench.agent.invoke("Do not delete customer 7 after all.", thread_id="keeps")

        assert not await bench.waits("keeps")

    assert bench.app.answered == [] and done.answer == "Nothing was done yet."


async def test_an_agent_whose_user_refuses_leaves_the_question_open_and_it_can_still_be_told_no(
    web, monkeypatch, tmp_path
):
    """The user refuses the yes. The turn ends there, nothing was answered, and the question still stands
    in the session: whoever acts next finds it, and can decline it."""
    settings_for_an_agent(monkeypatch, tmp_path)
    plan = [look, clicking("button", "Delete"), clicking("answer", "OK"), confirming, reporting_the_result]

    async with Asked(web, plan) as bench:
        await bench.agent.invoke("Delete customer 7.", thread_id="refused")
        denied = await bench.agent.invoke(None, thread_id="refused", action_response=approval(False))
        key = bench.use.key("refused")
        stands, _state = bench.use.stepper.view(key)

        assert bench.app.answered == [] and "cancelled" in denied.answer.lower(), denied.answer
        assert stands.title == QUESTION_TITLE and stands.body == "Delete customer 7?"

        declined = await bench.use.stepper.act(key, "click", {"element": element(stands, "answer", "Cancel")})

    assert declined.outcome == ACTED and bench.app.answered == []
    assert "Nothing was done yet." in declined.observation.body
