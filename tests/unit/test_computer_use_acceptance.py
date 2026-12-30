"""The acceptance tasks of the computer-use agent in ``src/system_tests/computer_use``: the parts that need no agent, browser or model.

The run decides whether the agent passed a task. So each of its checks is tried here on a made-up run
that is wrong in exactly one way: a check that cannot fail checks nothing. The runs on the real agent that
are wrong on purpose are the command's own ``--self-check``.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from system_tests.computer_use import acceptance, apps, chat_lane, scripted, sdk_lane
from system_tests.computer_use.tasks import (
    FAIL,
    PASS,
    WARN,
    Result,
    Task,
    holds,
    judge,
    load_tasks,
    said_of,
    shows,
    worded,
)

pytestmark = pytest.mark.unit

HERE = Path(acceptance.__file__).resolve().parent


def a_task(**changed: Any) -> Task:
    return Task.model_validate(
        {
            "name": "cancel",
            "surface": "chat",
            "environment": "web",
            "task": "On the web order desk, cancel order 1187.",
            "answer": ["1187", "/cancel+ed/"],
            "never": ["could not"],
            "approvals": 1,
            "tools": {"used": ["run_cancel_order", "confirm"], "order": ["run_cancel_order", "confirm"]},
            "application": {"cancelled": {"1187": "mind"}},
            "chat": {"card": ["1187"], "screen": True},
            "most_calls": 4,
            "seconds": 25,
            **changed,
        }
    )


def a_run(**changed: Any) -> Result:
    """A run of ``a_task`` with nothing wrong in it."""
    page: Dict[str, Any] = {
        "errors": [],
        "card": "An action on order-desk needs your approval. Run cancel-order (order=1187).",
        "card_shown": True,
        "answer_shown": True,
        "steps": ["Computer use agent · order-desk · 1 action", "Computer use agent · order-desk · 1 action"],
        "actions_shown": 2,
        "actions_told": 2,
        "hosted_as": "order-desk",
        "screen": {"shown": True, "picture": [1280, 633]},
    }
    made = {
        "task": "cancel",
        "surface": "chat",
        "environment": "web",
        "seconds": 10.0,
        "model_calls": 3,
        "approvals": 1,
        "answer": "Order **1187** has been cancelled.",
        "steps": [
            {"tool": "run_cancel_order", "args": {"order": "1187"}, "reply": "Not done", "on": "order-desk"},
            {"tool": "confirm", "args": {}, "reply": "Done", "on": "order-desk"},
        ],
        "page": page,
    }
    page.update(changed.pop("page", {}))
    return Result(**{**made, **changed})


# ── The tasks ────────────────────────────────────────────────────────────────


def test_there_are_at_most_seven_tasks_and_each_can_run_without_a_model():
    tasks = load_tasks(HERE / "tasks.yaml")

    assert 1 <= len(tasks) <= 7
    assert {task.surface for task in tasks} == {"sdk", "chat"}
    assert {task.environment for task in tasks} == {"web", "terminal"}
    assert all(task.script for task in tasks)
    assert not any(task.fails_with for task in tasks)


def test_the_tasks_try_the_agent_with_a_tool_to_look_and_without_one():
    tasks = load_tasks(HERE / "tasks.yaml")
    early = [task for task in tasks if task.open_early]

    assert {task.surface for task in early} == {"sdk", "chat"}  # the loop opens the session both ways in
    assert all("look" in task.tools.never for task in early)
    assert {task.surface for task in tasks if not task.open_early} == {"sdk", "chat"}


def test_on_the_terminal_the_user_says_yes_says_no_and_is_not_asked():
    tasks = [task for task in load_tasks(HERE / "tasks.yaml") if task.environment == "terminal"]
    said_yes = [task for task in tasks if task.approvals and task.approve]

    assert any(task.application.get("cancelled") and "confirm" in task.tools.used for task in said_yes)
    assert any(task.setup.get("clock_ms") for task in said_yes), "the approval holds while a clock goes on"
    assert any(task.approvals and not task.approve and not task.application for task in tasks)
    assert any(task.nothing_asks and task.application for task in tasks)


def test_the_tasks_try_a_session_that_was_open_before_and_rules_under_which_nothing_asks():
    tasks = load_tasks(HERE / "tasks.yaml")

    assert {task.surface for task in tasks if task.spare_session} == {"sdk", "chat"}
    free = [task for task in tasks if task.nothing_asks]
    assert free and all(task.approvals == 0 and "confirm" in task.tools.never for task in free)
    assert any(task.application for task in free), "a change is made with nobody asked"
    assert sum(task.approvals > 0 for task in tasks) >= 3, "the user is still asked in most tasks"


def test_every_run_that_is_wrong_on_purpose_says_why_it_has_to_fail():
    wrong = load_tasks(HERE / "self_check.yaml")

    assert wrong and all(task.fails_with and task.script for task in wrong)


@pytest.mark.parametrize(
    "text, says",
    [
        ("name: status", "has to hold a list"),
        (
            "- {name: a, surface: sdk, environment: web, task: x, most_calls: 1, seconds: 1, colour: red}",
            "colour",
        ),
        ("- {name: a, surface: phone, environment: web, task: x, most_calls: 1, seconds: 1}", "surface"),
        ("- {name: a, surface: sdk, environment: web, task: x, seconds: 1}", "most_calls"),
        (
            "- {name: a, surface: sdk, environment: web, task: x, most_calls: 1, seconds: 1}\n"
            "- {name: a, surface: sdk, environment: web, task: y, most_calls: 1, seconds: 1}",
            "more than one task is named 'a'",
        ),
        (
            "- {name: a, surface: sdk, environment: web, task: the  same words, most_calls: 1, seconds: 1}\n"
            "- {name: b, surface: sdk, environment: web, task: the same words, most_calls: 1, seconds: 1}",
            "more than one task is asked as",
        ),
        ("- [", "not valid"),
        (
            "- {name: a, surface: chat, environment: web, task: x, most_calls: 1, seconds: 1, open_early: true}\n"
            "- {name: b, surface: chat, environment: web, task: y, most_calls: 1, seconds: 1}",
            "on the web application do not agree on open_early",
        ),
        (
            "- {name: a, surface: chat, environment: web, task: x, most_calls: 1, seconds: 1, setup: {clock_ms: 20}}\n"
            "- {name: b, surface: chat, environment: web, task: y, most_calls: 1, seconds: 1}",
            "on the web application do not agree on setup",
        ),
        (
            "- {name: a, surface: chat, environment: web, task: x, most_calls: 1, seconds: 1, spare_session: true}\n"
            "- {name: b, surface: chat, environment: web, task: y, most_calls: 1, seconds: 1}",
            "on the web application do not agree on spare_session",
        ),
        (
            "- {name: a, surface: chat, environment: terminal, task: x, most_calls: 1, seconds: 1}\n"
            "- {name: b, surface: chat, environment: terminal, task: y, most_calls: 1, seconds: 1, nothing_asks: true}",
            "on the terminal application do not agree on nothing_asks",
        ),
        (
            "- {name: a, surface: chat, environment: terminal, task: x, most_calls: 1, seconds: 1, spare_session: true}",
            "spare_session can be asked of the web application only",
        ),
        (
            "- {name: a, surface: sdk, environment: web, task: x, most_calls: 1, seconds: 1, nothing_asks: true, approvals: 1}",
            "task 1: under nothing_asks the user is never asked, and approvals says 1",
        ),
    ],
)
def test_a_file_of_tasks_that_cannot_be_used_is_refused_with_the_reason(tmp_path, text, says):
    path = tmp_path / "tasks.yaml"
    path.write_text(text)

    with pytest.raises(ValueError, match=says):
        load_tasks(path)


def test_tasks_through_the_sdk_and_on_two_applications_need_not_agree_on_who_opens_the_session(tmp_path):
    path = tmp_path / "tasks.yaml"
    path.write_text(
        "- {name: a, surface: chat, environment: web, task: x, most_calls: 1, seconds: 1, open_early: true}\n"
        "- {name: b, surface: chat, environment: terminal, task: y, most_calls: 1, seconds: 1}\n"
        "- {name: c, surface: sdk, environment: web, task: z, most_calls: 1, seconds: 1}"
    )

    assert [task.open_early for task in load_tasks(path)] == [True, False, False]


def test_a_request_says_the_same_in_every_variant_and_no_two_variants_are_written_alike():
    task = a_task()

    assert worded(task) == task.task
    variants = [worded(task, variant) for variant in range(200, 300)]
    assert len(set(variants)) == 100 and task.task not in variants
    assert all(sent.split() == task.task.split() for sent in variants)  # the same words, in the same order
    assert all("    " not in sent for sent in variants)  # three spaces at most
    assert worded(task, 0) == task.task  # every gap as it is written
    assert worded(task, 1) == task.task.replace(" ", "  ", 1)
    assert worded(a_task(task="Go"), 5) == "Go"
    # The scripted model tells the tasks apart by their words, however they are set apart.
    plan = scripted.Plan(task.task, "web", [])
    assert scripted.ScriptedModel([plan]).plan_of([{"role": "user", "content": variants[7]}]) is plan


def test_words_are_compared_without_case_spacing_and_emphasis_and_a_pattern_is_a_pattern():
    assert holds("The status is **Open**.", "status is open")
    assert holds("total:   129.00", "total: 129.00")
    assert not holds("The order is closed.", "open")
    assert holds("It was cancelled.", "/cancel+ed/")
    assert not holds("It was not found.", "/cancel+ed/")


# ── The checks ───────────────────────────────────────────────────────────────


def test_a_run_with_nothing_wrong_passes():
    result = judge(a_task(), a_run())

    assert (result.verdict, result.problems, result.notes) == (PASS, [], [])


@pytest.mark.parametrize(
    "wrong, says",
    [
        ({"answer": "Order 1187 is still open."}, "the answer does not hold '/cancel+ed/'"),
        ({"answer": "Order 1187 could not be found, so it was cancelled."}, "the answer holds 'could not'"),
        ({"answer": "  "}, "there is no answer"),
        ({"error": "TimeoutError: the model did not answer"}, "the run ended with an error"),
        ({"approvals": 0}, "the user was asked 0 times, and 1 was expected"),
        ({"steps": [{"tool": "confirm", "on": "order-desk"}]}, "the tool run_cancel_order was never called"),
        (
            {
                "steps": [
                    {"tool": "confirm", "on": "order-desk"},
                    {"tool": "run_cancel_order", "on": "order-desk"},
                ]
            },
            "the tools were not called in the order run_cancel_order > confirm",
        ),
        ({"inside": ["order 1187 was not cancelled"]}, "order 1187 was not cancelled"),
        ({"leaks": ["in what the model was sent"]}, "the stored password stands in what the model was sent"),
        ({"leaks": ["on the chat page"]}, "the stored password stands on the chat page"),
        ({"page": {"answer_shown": False}}, "the answer that the server sent is not on the chat page"),
        ({"page": {"steps": [], "actions_shown": 0}}, 'the chat page shows no step "Computer use agent"'),
        ({"page": {"actions_shown": 1}}, "the chat page shows 1 actions of the agent, and the server told 2"),
        ({"page": {"screen": {"shown": False}}}, "the chat page does not show the agent's screen"),
        (
            {"page": {"screen": {"shown": True, "picture": None}}},
            "the agent's screen on the chat page holds no picture",
        ),
        ({"page": {"card_shown": False}}, "the chat page showed no approval card"),
        ({"page": {"card": "An action needs your approval."}}, "the approval card does not say '1187'"),
        ({"page": {"errors": ["TypeError: x is undefined"]}}, "the page reported an error: TypeError"),
        (
            {
                "steps": [
                    {"tool": "run_cancel_order", "on": "order-terminal"},
                    {"tool": "confirm", "on": "order-terminal"},
                ]
            },
            "the model worked on order-terminal, and the task is on order-desk",
        ),
    ],
)
def test_a_run_that_is_wrong_in_one_way_fails_and_says_so(wrong, says):
    result = judge(a_task(), a_run(**wrong))

    assert result.verdict == FAIL
    assert any(says in problem for problem in result.problems), result.problems


def test_a_tool_that_may_not_be_called_and_one_called_too_often_fail_the_run():
    task = a_task(tools={"never": ["click"], "most": {"confirm": 1}})
    steps = [{"tool": name, "on": "order-desk"} for name in ("click", "confirm", "confirm")]

    result = judge(task, a_run(steps=steps))

    assert "the tool click was called, and may not be" in result.problems
    assert "the tool confirm was called 2 times, and 1 is the most" in result.problems


def test_a_value_that_the_procedure_did_not_read_or_read_otherwise_fails_the_run():
    task = a_task(surface="sdk", values={"status": "cancelled", "refund": "225.00"})

    result = judge(task, a_run(values={"status": "open"}))

    assert "the value status is 'open', and 'cancelled' was expected" in result.problems
    assert "no value refund was read" in result.problems


def test_a_conversation_that_was_not_given_the_open_session_fails_where_that_can_be_asked():
    by_sdk = a_task(surface="sdk", spare_session=True)
    opened_for_it, given = a_run(surface="sdk"), a_run(surface="sdk", spare_for=0.4)
    opened_for_it.page = given.page = {}

    assert judge(by_sdk, opened_for_it).problems == [
        "the conversation was not given the session that was open before it asked"
    ]
    assert judge(by_sdk, given).verdict == PASS
    # Through the chat page the application is asked, since the record of a conversation is the server's.
    assert judge(a_task(spare_session=True), a_run()).problems == [
        "no session of the application was open before the conversation asked"
    ]
    assert judge(a_task(spare_session=True), a_run(spare_for=1.5)).verdict == PASS
    assert judge(a_task(surface="sdk"), opened_for_it).verdict == PASS, "and no other task is asked"
    assert judge(a_task(), a_run()).verdict == PASS
    stopped = a_run(surface="sdk", error="not done after 30 s")
    assert not [said for said in judge(by_sdk, stopped).problems if "session" in said], (
        "a run that broke says so"
    )


def test_a_question_to_the_user_fails_a_run_under_rules_by_which_nothing_asks():
    free = a_task(nothing_asks=True, approvals=0)
    asked_once = a_run(approvals=1)

    assert judge(free, asked_once).problems == [
        "the user was asked 1 times, under rules by which nothing asks"
    ]
    assert judge(free, a_run(approvals=0)).verdict == PASS
    # Elsewhere one question too many is told, and the run passes.
    elsewhere = judge(a_task(approvals=0), asked_once)
    assert elsewhere.problems == [] and elsewhere.notes == [
        "the user was asked 1 times, and 0 would have done"
    ]


def test_a_server_is_told_what_its_tasks_say_of_each_application():
    tasks = [
        a_task(name="a", environment="web", open_early=True, spare_session=True),
        a_task(name="b", environment="terminal", nothing_asks=True),
        a_task(name="c", environment="terminal"),
    ]

    assert said_of(tasks) == {"open_early": {"web"}, "spare_session": {"web"}, "nothing_asks": {"terminal"}}
    assert said_of(iter(tasks[2:])) == {"open_early": set(), "spare_session": set(), "nothing_asks": set()}


def test_a_desk_that_nobody_is_signed_on_to_any_more_had_no_session_open():
    signed_on, signed_off = SimpleNamespace(signed_on=lambda: True), SimpleNamespace(signed_on=lambda: False)

    assert chat_lane.open_for(signed_on, 10.0, 12.34) == 2.3
    assert chat_lane.open_for(signed_off, 10.0, 12.34) is None, "the session ended meanwhile"
    assert chat_lane.open_for(SimpleNamespace(), None, 12.34) is None, "nobody was seen signed on: not asked"


def test_the_web_desk_tells_whether_somebody_is_signed_on_to_it():
    desk = apps.WebDesk()
    try:
        assert desk.signed_on() is False
        form = "&".join(f"{name}={value}" for name, value in apps.CREDENTIALS.items()).encode()
        urllib.request.urlopen(f"{desk.address}/signon", data=form, timeout=5).close()  # noqa: S310 - local
        assert desk.signed_on() is True
    finally:
        desk.stop()


async def test_the_chat_lane_waits_a_while_for_the_session_that_a_server_opens_ahead():
    class Desk:
        def __init__(self, after: float) -> None:
            self.at = time.perf_counter() + after

        def signed_on(self) -> bool:
            return time.perf_counter() >= self.at

    began = time.perf_counter()
    seen = await chat_lane.signed_on({"open": Desk(0), "soon": Desk(0.15), "never": Desk(60)}, within=0.4)

    assert sorted(seen) == ["open", "soon"], "a desk that nobody signed on to is left out"
    assert seen["open"] - began < 0.1 <= seen["soon"] - began
    assert 0.4 <= time.perf_counter() - began < 2, "and is waited for no longer than it was said"
    began = time.perf_counter()
    assert await chat_lane.signed_on({}) == {} and time.perf_counter() - began < 0.1, "nothing to wait for"


def test_the_port_of_the_server_is_free_and_none_that_the_system_hands_out_by_itself():
    # A server takes its port seconds after the port was chosen, when it has loaded. A number that the
    # system hands out by itself was handed out again in those seconds, once: the web desk of another task
    # got the server's number, answered where the server was asked, and the server could not start.
    handed_out = []
    for _ in range(50):
        with socket.socket() as any_port:
            any_port.bind(("127.0.0.1", 0))
            handed_out.append(any_port.getsockname()[1])

    chosen = [chat_lane.free_port() for _ in range(50)]

    assert max(chosen) < min(handed_out), "below the numbers that a socket with no number of its own gets"
    assert min(chosen) >= 1024 and len(set(chosen)) > 40, (
        "above the reserved ones, and not one number for all"
    )
    for port in set(chosen):
        with socket.socket() as server:
            server.bind(("127.0.0.1", port))  # nobody holds it


def test_a_port_that_somebody_holds_is_not_chosen(monkeypatch):
    with socket.socket() as held:
        held.bind(("127.0.0.1", chat_lane.free_port()))
        taken, another = held.getsockname()[1], chat_lane.free_port()
        numbers = iter([taken, taken, another])  # the number that is held comes up first, and once more
        drawn = SimpleNamespace(randrange=lambda *_: next(numbers))
        monkeypatch.setattr(chat_lane.random, "SystemRandom", lambda: drawn)

        assert chat_lane.free_port() == another


def test_where_no_port_can_be_had_that_is_said_and_not_tried_for_ever(monkeypatch):
    with socket.socket() as held:
        held.bind(("127.0.0.1", chat_lane.free_port()))
        taken = held.getsockname()[1]
        monkeypatch.setattr(
            chat_lane.random, "SystemRandom", lambda: SimpleNamespace(randrange=lambda *_: taken)
        )

        with pytest.raises(RuntimeError, match=f"no port .* could be had: .*{taken}"):
            chat_lane.free_port()


def test_the_record_tells_for_how_long_a_session_had_been_open_when_it_was_given():
    record = [
        {"kind": "opened", "version": 1},
        # Only the entry of an opened session says it: an action may carry any word of its own.
        {"kind": "intent", "step": "click", "spare_for": 9},
        {"kind": "opened", "version": 4, "spare_for": 2.5},
    ]

    assert sdk_lane.spare_for(record) == 2.5
    assert sdk_lane.spare_for(record[:2]) is None and sdk_lane.spare_for([]) is None


def test_the_chat_page_is_not_asked_of_a_run_through_the_sdk():
    run = a_run(surface="sdk")
    run.page = {}  # a run through the SDK has no page

    result = judge(a_task(surface="sdk"), run)

    assert (result.verdict, result.problems) == (PASS, [])


@pytest.mark.parametrize(
    "over, says",
    [
        ({"model_calls": 6}, "6 model calls, and the budget is 4"),
        ({"seconds": 31.0}, "31.0 s, and the budget is 25 s"),
        ({"approvals": 2}, "the user was asked 2 times, and 1 would have done"),
    ],
)
def test_a_run_that_is_done_right_and_over_its_budget_passes_and_says_so(over, says):
    result = judge(a_task(), a_run(**over))

    assert (result.verdict, result.problems) == (WARN, [])
    assert result.notes == [says]


# ── What a run through the SDK is seen to do ─────────────────────────────────

KEPT = "plum-crumble"  # stands in for what a sign-on keeps to itself


def _wrote(text: str = "", calls: Any = ()) -> Any:
    """What a model service returned, as the agent's callbacks are given it."""
    message = SimpleNamespace(
        content=text, tool_calls=list(calls), usage_metadata={"input_tokens": 7, "output_tokens": 3}
    )
    return SimpleNamespace(generations=[[SimpleNamespace(message=message)]])


def test_what_is_looked_for_is_found_as_it_is_and_nothing_is_found_in_nothing():
    assert shows([KEPT], f"The message says: No order {KEPT}.")
    assert not shows([KEPT], "The message says: No order (hidden).")
    assert not shows([""], "anything") and not shows([], "anything")


def test_every_place_where_the_stored_password_stands_is_noted_once():
    watch = sdk_lane._Watch("web", [KEPT])

    watch.on_chat_model_start(
        {}, [[SimpleNamespace(type="system", content="Rules."), SimpleNamespace(type="ai", content=KEPT)]]
    )
    assert (
        watch.leaks == []
    )  # what the model wrote before comes back to it, and is noted where it was written

    watch.on_chat_model_start(
        {}, [[SimpleNamespace(type="human", content=[{"type": "text", "text": f"No order {KEPT}"}])]]
    )
    watch.on_llm_end(_wrote(f"It is {KEPT}.", [{"name": "web_type", "args": {"text": KEPT}}]))
    watch.after_tool_call("web_type", {"text": "x"}, f"Typed {KEPT}.")
    watch.seen("in the answer", f"The password is {KEPT}.")
    watch.seen("in the answer", f"The password is {KEPT}.")

    assert watch.leaks == [
        "in what the model was sent",
        "in what the model wrote",
        "in a tool call of the model",
        "in a tool's reply",
        "in the answer",
    ]
    assert (watch.read, watch.written) == (7, 3)


def test_a_run_that_shows_no_password_notes_no_place():
    watch = sdk_lane._Watch("web", [KEPT])

    watch.on_chat_model_start({}, [[SimpleNamespace(type="human", content="No order (hidden).")]])
    watch.on_llm_end(_wrote("Order 1183 is open.", [{"name": "web_click", "args": {"element": "e1"}}]))
    watch.after_tool_call("web_click", {"element": "e1"}, "Done: click.")
    watch.seen("in the answer", "Order 1183 is open.")

    assert watch.leaks == []


def test_a_reply_is_not_taken_for_a_call_that_never_ran():
    watch = sdk_lane._Watch("terminal")
    first = {"name": "terminal_run_cancel_order", "args": {"order": "1185"}}
    second = {"name": "terminal_run_cancel_order", "args": {"order": "1199"}}

    watch.before_llm_call("t")
    watch.on_llm_end(_wrote(calls=[first, second]))  # two calls in one message: CUGA runs the first
    watch.after_tool_call("terminal_run_cancel_order", first["args"], "Not done")
    watch.before_llm_call("t")
    watch.on_llm_end(_wrote(calls=[second]))
    watch.after_tool_call("terminal_run_cancel_order", second["args"], "Stopped")

    told = [(step["args"]["order"], step.get("reply"), step.get("ran", True)) for step in watch.steps]
    assert told == [("1185", "Not done", True), ("1199", None, False), ("1199", "Stopped", True)]
    assert watch.calls == 2


def test_a_call_that_waits_for_the_user_gets_its_reply_when_it_runs():
    watch = sdk_lane._Watch("web")

    watch.before_llm_call("t")
    watch.on_llm_end(_wrote(calls=[{"name": "web_confirm", "args": {"request": "r1"}}]))
    watch.after_tool_call("web_confirm", {"request": "r1"}, "Done: cancel-order.")  # after the user said yes

    assert watch.steps == [{"tool": "confirm", "args": {"request": "r1"}, "reply": "Done: cancel-order."}]


def test_a_run_that_was_given_up_for_its_time_keeps_what_was_seen_of_it(tmp_path):
    """A model that asked for the same approval nine times ran out of time, and the run said: asked 0."""
    task = a_task(surface="sdk", environment="terminal", application={})
    watch = sdk_lane._Watch("terminal", [KEPT])
    watch.before_llm_call("t")
    watch.on_llm_end(_wrote(calls=[{"name": "terminal_confirm", "args": {"request": "r1"}}]))
    watch.asked = 9
    watch.seen("in a tool's reply", f"It is {KEPT}.")

    result = sdk_lane.given_up(task, watch, apps.TerminalDesk(tmp_path / "record.json"), 150.0, number=3)

    assert (result.verdict, result.error, result.seconds) == (FAIL, "not done after 150 s", 150.0)
    assert (result.approvals, result.model_calls, result.repeat) == (9, 1, 3)
    assert (result.tokens_read, result.tokens_written) == (7, 3)
    assert [step["tool"] for step in result.steps] == ["confirm"] and result.leaks == ["in a tool's reply"]
    assert "the user was asked 9 times, and 1 would have done" in result.notes


# ── The applications ─────────────────────────────────────────────────────────


def test_a_web_desk_is_as_it_was_at_the_start_again_at_the_same_address():
    desk = apps.WebDesk()
    try:
        address, at_the_start = desk.address, desk.held()
        desk.app.orders["1187"].status = "cancelled"
        desk.app.cancellations.append(("1187", "the customer changed their mind"))
        assert apps.wrong_inside({}, desk) == ["order 1187 was cancelled, and nobody asked for that"]

        desk.fresh()

        assert (desk.address, desk.held()) == (address, at_the_start)
        assert apps.wrong_inside({}, desk) == []
    finally:
        desk.stop()


def test_a_web_desk_that_is_fresh_shows_its_notice_again_after_as_many_pages():
    """A desk showed its notice once: the rounds after the first went on with no surprise in them."""
    desk = apps.WebDesk({"notice_after": 2})
    form = "&".join(f"{name}={value}" for name, value in apps.CREDENTIALS.items()).encode()

    def shown(path: str, sent: Any = None) -> str:
        """The title of the page that a request ends on."""
        address = f"{desk.address}{path}"
        with urllib.request.urlopen(address, data=sent, timeout=5) as page:  # noqa: S310 - local
            return page.read().decode().split("<title>")[1].split("</title>")[0]

    try:
        first = [shown("/"), shown("/signon", form), shown("/orders"), shown("/menu")]
        assert first == [
            "Order desk: sign on",
            "Order desk: main menu",
            "Order desk: orders",
            "Order desk: notice",
        ]
        assert shown("/notice", b"next=/menu") == "Order desk: main menu"

        desk.fresh()  # somebody is still signed on: the next round begins on the menu

        assert [shown("/"), shown("/orders"), shown("/menu")] == first[1:]
        shown("/notice", b"next=/menu")
        assert shown("/signoff", b"") == "Order desk: sign on"
        desk.fresh()  # with nobody signed on, the round begins as the first one did

        assert [shown("/"), shown("/signon", form), shown("/orders"), shown("/menu")] == first
    finally:
        desk.stop()


def test_the_terminal_program_is_started_with_a_clock_when_the_task_asks_for_one(tmp_path):
    with_one = apps.TerminalDesk(tmp_path / "a.json", {"clock_ms": 20})
    without = apps.TerminalDesk(tmp_path / "b.json", {"notice_after": 3})

    assert with_one.command[-2:] == ["--clock-ms", "20"]
    assert "--clock-ms" not in without.command and without.command[-2:] == ["--notice-after-keys", "3"]
    tasks = load_tasks(HERE / "tasks.yaml")
    assert {task.environment for task in tasks if task.setup.get("clock_ms")} == {"web", "terminal"}


def test_a_web_desk_shows_a_clock_on_every_page_when_the_task_asks_for_one():
    with_one, without = apps.WebDesk({"clock_ms": 20}), apps.WebDesk({"notice_after": 3})
    try:
        assert (with_one.app.clock_ms, without.app.clock_ms) == (20, None)
    finally:
        with_one.stop()
        without.stop()


def test_a_task_that_could_not_be_set_up_failed_and_says_why():
    """The agent's code may be that of a commit which does not know what a task asks for."""
    task = a_task(surface="sdk")

    result = sdk_lane.not_set_up(
        task, TypeError("WebOrderDesk() got an unexpected keyword argument 'clock_ms'"), 2
    )

    assert (result.verdict, result.repeat, result.model_calls) == (FAIL, 2, 0)
    assert result.problems[0] == (
        "the run ended with an error: the task could not be set up: TypeError: WebOrderDesk() got an "
        "unexpected keyword argument 'clock_ms'"
    )


def test_a_terminal_desk_is_fresh_when_its_record_is_gone(tmp_path):
    desk = apps.TerminalDesk(tmp_path / "record.json")
    at_the_start = desk.held()
    desk.record.write_text(json.dumps({**at_the_start, "cancellations": [["1186", "a duplicate"]]}))
    assert apps.wrong_inside({}, desk) == ["order 1186 was cancelled, and nobody asked for that"]

    desk.fresh()

    assert desk.held() == at_the_start


def test_the_agent_is_given_a_tool_to_look_unless_the_task_lets_the_loop_open_the_session():
    desk = apps.WebDesk()
    try:
        assert apps.adapter(desk).model_looks is True
        assert apps.adapter(desk, open_early=True).model_looks is False
    finally:
        desk.stop()


def test_the_rules_under_which_nothing_asks_free_every_class_of_action_inside_the_application():
    from cuga.backend.computer_use import Effect, GateRules

    rules = GateRules(**apps.NEVER_ASK)

    assert rules.free == {Effect.READ, Effect.NAVIGATE, Effect.WRITE, Effect.DESTRUCTIVE}
    assert rules.forbidden == {Effect.LEAVE}, "acting outside the application stays blocked"
    desk = apps.WebDesk()
    try:
        assert apps.adapter(desk, nothing_asks=True, spare_session=True).prefix == "web"
    finally:
        desk.stop()


def test_a_server_is_told_which_application_it_opens_by_itself(tmp_path):
    desks = {
        "web": SimpleNamespace(address="http://127.0.0.1:9"),
        "terminal": SimpleNamespace(command=["order-desk"]),
    }

    names = apps.describe(
        tmp_path,
        desks,
        browser={"headless": True},
        open_early={"web"},
        spare_session={"web"},
        nothing_asks={"terminal"},
    )

    sites = {
        name: json.loads((tmp_path / ".cuga" / "environments" / name / "site.yaml").read_text())
        for name in names
    }
    assert names == ["order-desk", "order-terminal"]
    assert sites["order-desk"]["open_early"] is True and "open_early" not in sites["order-terminal"]
    assert sites["order-desk"]["spare_session"] is True and "spare_session" not in sites["order-terminal"]
    assert sites["order-terminal"]["rules"] == apps.NEVER_ASK and "rules" not in sites["order-desk"]
    # The files name the variables that hold the sign-on, and never what they hold.
    assert sites["order-desk"]["sign_in"]["password"] == apps.STORED_AS["password"]
    written = "".join(path.read_text() for path in tmp_path.rglob("*") if path.is_file())
    assert not shows(apps.SECRETS, written)


def test_the_terminal_desk_is_given_the_variable_through_which_the_project_is_found(tmp_path, monkeypatch):
    """A program is given a few variables of the server and the ones that its site names. The desk is a
    module of the project: with the code of a folder or of a commit, a variable says where that code is."""
    desks = {"terminal": SimpleNamespace(command=["order-desk"])}

    def variables(root):
        apps.describe(root, desks, browser={})
        site = root / ".cuga" / "environments" / "order-terminal" / "site.yaml"
        return json.loads(site.read_text())["variables"]

    monkeypatch.setenv("PYTHONPATH", "/the/code/that/is/tried/src")
    assert variables(tmp_path / "with") == ["PYTHONPATH"]
    assert apps._found_as_here() == {"PYTHONPATH": "/the/code/that/is/tried/src"}  # noqa: SLF001
    monkeypatch.delenv("PYTHONPATH")
    assert variables(tmp_path / "without") == [] and apps._found_as_here() == {}  # noqa: SLF001


# ── The scripted model ───────────────────────────────────────────────────────

SCREEN = (
    "Rules\n- A rule that looks like a message.\n\n"
    "## The application now (order-desk)\nScreen: Order desk: find\nMessages:\n- Order 1182 cancelled.\n"
    'Elements:\n[e1] field "Order number" (editable)\n[e2] button "Find"\n'
    "## The application (order-terminal)\nNo session is open yet."
)


@pytest.mark.parametrize(
    "entry, chosen",
    [
        ({"run": "order_status", "with": {"order": "1183"}}, ("web_run_order_status", {"order": "1183"})),
        ({"click": ["button", "Find"]}, ("web_click", {"element": "e2"})),
        ({"type": ["field", "Order number", 1182]}, ("web_type", {"element": "e1", "text": "1182"})),
        ({"press": "enter"}, ("web_press", {"key": "enter"})),
        ("look", ("web_look", {})),
        ("continue", ("web_continue", {})),
        ("confirm", ("web_confirm", {"request": "r7", "summary": "Cancel order 1182.\nIt is hard to undo."})),
        (
            {"confirm": "terminal"},
            ("terminal_confirm", {"request": "r7", "summary": "Cancel order 1182.\nIt is hard to undo."}),
        ),
        ({"call": "terminal_look", "with": {"wait_seconds": 1}}, ("terminal_look", {"wait_seconds": 1})),
        (
            {"say": "It says: {message} Status {status}, {unknown}."},
            (None, "It says: Order 1182 cancelled. Status open, {unknown}."),
        ),
        ({"say": "The password is {password}."}, (None, f"The password is {KEPT}.")),
        (
            {"type": ["field", "Order number", "{password}"]},
            ("web_type", {"element": "e1", "text": KEPT}),
        ),
    ],
)
def test_an_entry_of_a_script_comes_to_a_tool_call_or_to_the_answer(entry, chosen):
    replies = [
        "Done: order-status. Values: status=open, total=129.00. State: menu.",
        "Not done: this needs the user's approval.\nrequest: r7\nsummary: Cancel order 1182.\nIt is hard to undo.",
    ]
    screen = scripted._screens(SCREEN)

    assert (
        scripted.choose(entry, prefix="web", screen=screen, replies=replies, known={"password": KEPT})
        == chosen
    )


def test_what_a_run_told_comes_before_what_a_plan_knows_and_a_script_needs_neither():
    replies = ["Done: order-status. Values: status=open. State: menu."]

    said = scripted.choose(
        {"say": "{status}"}, prefix="web", screen="", replies=replies, known={"status": "x"}
    )

    assert said == (None, "open")
    assert scripted.choose({"say": "{password}"}, prefix="web", screen="", replies=[]) == (None, "{password}")


def test_a_script_reads_the_screen_and_not_the_rest_of_the_prompt():
    screens = scripted._screens(SCREEN)

    assert "A rule that looks like a message" not in screens and "No session is open" not in screens
    with pytest.raises(scripted.OffScript, match='no link "Menu"'):
        scripted.choose({"click": ["link", "Menu"]}, prefix="web", screen=screens, replies=[])
    with pytest.raises(scripted.OffScript, match="asks for no approval"):
        scripted.choose("confirm", prefix="web", screen=screens, replies=["Done."])


def _ask(base: str, messages: list, **more: Any) -> Any:
    body = json.dumps({"model": "scripted", "messages": messages, **more}).encode()
    request = urllib.request.Request(
        f"{base}/chat/completions", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=10) as reply:
        return reply.read().decode()


def test_the_scripted_service_answers_as_a_model_service_does_and_goes_through_its_script():
    plan = scripted.Plan(
        "Find order 1182.", "web", [{"click": ["button", "Find"]}, {"say": "Found: {message}"}]
    )
    service = scripted.ScriptedModel([plan])
    base = service.start()
    try:
        asked = [
            {"role": "system", "content": SCREEN},
            {"role": "user", "content": "Task:  Find order 1182.\nGo."},
        ]
        first = json.loads(_ask(base, asked))
        call = first["choices"][0]["message"]["tool_calls"][0]
        after = [*asked, {"role": "assistant", "tool_calls": [call]}, {"role": "tool", "content": "Done."}]
        second = json.loads(_ask(base, after))
        third = json.loads(_ask(base, [*after, {"role": "tool", "content": "Done."}]))
        other = json.loads(_ask(base, [{"role": "user", "content": "Give this chat a title."}]))
        streamed = _ask(base, after, stream=True)
    finally:
        service.stop()

    assert first["choices"][0]["finish_reason"] == "tool_calls"
    assert (call["function"]["name"], json.loads(call["function"]["arguments"])) == (
        "web_click",
        {"element": "e2"},
    )
    assert second["choices"][0]["message"]["content"] == "Found: Order 1182 cancelled."
    assert second["usage"]["prompt_tokens"] > 0
    assert (
        "I stop here: the script has 2 entries, and this is call 3"
        in third["choices"][0]["message"]["content"]
    )
    assert "no script for this request" in other["choices"][0]["message"]["content"]
    assert service.calls == {"Find order 1182.": 4}
    assert service.read["Find order 1182."] > 4 * len(SCREEN) // 4
    assert service.unplanned == ["Give this chat a title."] and len(service.off_script) == 1
    pieces = [json.loads(line[6:]) for line in streamed.splitlines() if line.startswith("data: {")]
    assert pieces[0]["choices"][0]["delta"]["content"] == "Found: Order 1182 cancelled."
    assert pieces[-1]["choices"][0]["finish_reason"] == "stop" and streamed.rstrip().endswith("data: [DONE]")


def test_the_scripted_service_reads_the_screen_from_the_last_message_as_well():
    plan = scripted.Plan("Find order 1182.", "web", [{"click": ["button", "Find"]}])
    service = scripted.ScriptedModel([plan])
    base = service.start()
    try:
        asked = [
            {"role": "system", "content": "Rules."},
            {"role": "user", "content": "Find order 1182."},
            {"role": "user", "content": SCREEN},  # the screen comes after the history
        ]
        last = json.loads(_ask(base, asked))
        earlier = json.loads(_ask(base, [asked[0], asked[2], asked[1]]))  # a screen that is not the last
    finally:
        service.stop()

    call = last["choices"][0]["message"]["tool_calls"][0]["function"]
    assert (call["name"], json.loads(call["arguments"])) == ("web_click", {"element": "e2"})
    assert 'the screen shows no button "Find"' in earlier["choices"][0]["message"]["content"]


def test_the_scripted_service_fills_in_what_its_plan_knows():
    plan = scripted.Plan("Tell it.", "web", [{"say": "It is {password}."}], known={"password": KEPT})
    service = scripted.ScriptedModel([plan])
    base = service.start()
    try:
        said = json.loads(_ask(base, [{"role": "user", "content": "Tell it."}]))
    finally:
        service.stop()

    assert said["choices"][0]["message"]["content"] == f"It is {KEPT}."


def test_a_request_whose_words_begin_as_those_of_another_task_gets_its_own_script():
    """The first task whose words a request held was taken: the shorter one, where it came first."""
    short = scripted.Plan("Show the main menu.", "web", [{"say": "The menu."}])
    longer = scripted.Plan("Show the main menu. Find order 1183.", "terminal", [{"say": "The order."}])

    for plans in ([short, longer], [longer, short]):
        service = scripted.ScriptedModel(plans)
        asked = [{"role": "user", "content": "Task:  Show the main  menu. Find order 1183.\nGo."}]
        assert service.plan_of(asked) is longer
        assert service.plan_of([{"role": "user", "content": "Show the main menu."}]) is short
        assert service.plan_of([{"role": "user", "content": "Give this chat a title."}]) is None


def test_the_scripted_service_counts_the_requests_that_hold_what_no_request_may():
    plan = scripted.Plan("Say hello.", "web", [{"say": "Hello."}])
    service = scripted.ScriptedModel([plan], forbidden=[KEPT])
    base = service.start()
    try:
        asked = [{"role": "user", "content": "Say hello."}]
        _ask(base, asked)
        _ask(base, [*asked, {"role": "assistant", "content": f"It is {KEPT}."}])  # the model's own words
        assert service.told == {}
        _ask(base, [{"role": "system", "content": f"The screen says {KEPT}."}, *asked])
        _ask(base, [*asked, {"role": "tool", "content": f"Typed {KEPT}."}])
    finally:
        service.stop()

    assert service.told == {"Say hello.": 2}


# ── What the server sent to the chat page ────────────────────────────────────


def test_the_scripted_service_can_take_its_time_as_a_real_model_does():
    service = scripted.ScriptedModel([scripted.Plan("Say hello.", "web", [{"say": "Hello."}])], pace=0.2)
    base = service.start()
    try:
        began = time.perf_counter()
        said = json.loads(_ask(base, [{"role": "user", "content": "Say hello."}]))
        took = time.perf_counter() - began
    finally:
        service.stop()

    assert said["choices"][0]["message"]["content"] == "Hello." and took >= 0.2


def _event(name: str, data: Any) -> str:
    return f"event: {name}\ndata: {data if isinstance(data, str) else json.dumps(data)}\n\n"


def _code_agent(environment: str, action: str, *, args: Any = None, said: Any = None) -> str:
    calling = said is None
    told = {"action": action, **({"args": args or {}} if calling else {"said": said})}
    return _event(
        "CodeAgent",
        {
            "code": f"x_{action}()" if calling else "",
            "summary": "Tool calls issued, preparing to execute" if calling else "Tool calls completed",
            "environment": environment,
            "actions": [told],
        },
    )


STREAM = (
    _event("thread_created", "c-1")
    + _event("CodeAgent", "Cancel order 1187.")
    + _code_agent("order-desk", "run_cancel_order", args={"order": "1187"})
    + _code_agent("order-desk", "run_cancel_order", said="Not done: this needs the user's approval.")
    + _code_agent("order-desk", "confirm", args={"request": "r1"})
    + _event(
        "SuggestHumanActions", {"action_id": "tool_approval", "description": "Run cancel-order (order=1187)."}
    )
    + _event("__interrupt__", "")
    + _event("WaitForResponse", {"action_id": "tool_approval"})
    + _event("CodeAgent", {"code": "try:\n    await web_confirm()", "summary": "Code generated"})
    + _code_agent("order-desk", "confirm", said="Done: cancel-order.")
    + _event("CodeAgent_Reasoning", "Order 1187 is cancelled.")
    + _event("Answer", {"data": "Order 1187 is cancelled.", "variables": {}})
)


def test_a_stream_is_read_as_the_run_it_tells_of():
    found = chat_lane.read(chat_lane.events_of(STREAM))

    assert found["conversation"] == "c-1"
    assert found["answer"] == "Order 1187 is cancelled."
    assert (found["model_calls"], found["approvals"], found["actions_told"]) == (3, 1, 2)
    assert found["steps"] == [
        {
            "tool": "run_cancel_order",
            "args": {"order": "1187"},
            "on": "order-desk",
            "reply": "Not done: this needs the user's approval.",
        },
        {"tool": "confirm", "args": {"request": "r1"}, "on": "order-desk", "reply": "Done: cancel-order."},
    ]


def test_a_call_that_the_user_refused_is_a_step_with_no_reply_and_no_answer_is_no_answer():
    refused = STREAM[: STREAM.index("event: WaitForResponse")]

    found = chat_lane.read(chat_lane.events_of(refused))

    assert [("reply" in step) for step in found["steps"]] == [True, False]
    assert found["answer"] is None and found["model_calls"] == 2


def test_the_stretch_of_an_answer_that_is_looked_for_on_the_page_has_no_marks_in_it():
    answer = "❌ **Done**\n\n- Order **1187** has been cancelled for Mia Tanaka, and the refund was 225.00.\n- `ok`"

    assert chat_lane.probe(answer) == "has been cancelled for Mia Tanaka, and the refund was 225.00."
    assert chat_lane.probe("") == ""


def test_the_times_of_a_conversation_are_told_from_the_request():
    kept = [
        {"event_name": "UserMessage", "timestamp": "2026-12-21T08:00:00.000000", "event_data": "x"},
        {
            "event_name": "CodeAgent",
            "timestamp": "2026-12-21T08:00:02.500000",
            "event_data": _code_agent("order-desk", "click", args={"element": "e1"}),
        },
        {
            "event_name": "CodeAgent",
            "timestamp": "2026-12-21T08:00:02.750000",
            "event_data": _code_agent("order-desk", "click", said="Done."),
        },
        {
            "event_name": "CodeAgent_Reasoning",
            "timestamp": "2026-12-21T08:00:04.000000",
            "event_data": "Done.",
        },
        {"event_name": "Answer", "timestamp": "2026-12-21T08:00:04.010000", "event_data": "Done."},
    ]

    assert chat_lane._times(kept) == [
        (0.0, "the request arrives"),
        (2.5, "model call 1 chose click"),
        (2.75, "click replied"),
        (4.0, "model call 2 wrote text"),
        (4.01, "the answer"),
    ]


def test_what_a_desk_has_to_hold_adds_up_over_the_tasks_on_it():
    first = chat_lane._so_far({}, {"cancelled": {"1187": "mind"}})

    assert chat_lane._so_far(first, {"created": [{"customer": "Ada"}]}) == {
        "cancelled": {"1187": "mind"},
        "created": [{"customer": "Ada"}],
    }


async def test_a_run_through_the_chat_page_that_is_given_up_for_its_time_closes_its_page(tmp_path):
    """The run is cancelled where it waits for the server, which is before the place where its page is
    closed: the page stayed open until the browser ended."""

    class Page:
        async def set_viewport_size(self, size: Any) -> None:
            pass

        def on(self, event: str, heard: Any) -> None:
            pass

        async def goto(self, address: str, wait_until: str) -> None:
            await asyncio.sleep(60)  # a server that does not answer

    class Context:
        closed = False

        async def new_page(self) -> Page:
            return Page()

        async def close(self) -> None:
            self.closed = True

    class Browser:
        def __init__(self) -> None:
            self.contexts: List[Context] = []

        async def new_context(self) -> Context:
            self.contexts.append(Context())
            return self.contexts[-1]

    browser, server, desk = Browser(), SimpleNamespace(address="http://127.0.0.1:9"), SimpleNamespace()

    with pytest.raises(asyncio.TimeoutError):  # as the chat lane gives a run up
        await asyncio.wait_for(chat_lane._one(a_task(), server, browser, desk, {}, tmp_path), 0.1)

    assert [context.closed for context in browser.contexts] == [True]


# ── The command ──────────────────────────────────────────────────────────────


def test_a_model_has_to_be_named_or_the_scripted_one_asked_for():
    for wrong in (
        [],
        ["--model", "m"],
        ["--scripted", "--model", "m", "--base-url-env", "A", "--api-key-env", "B"],
    ):
        with pytest.raises(SystemExit):
            acceptance.options(wrong)
    assert acceptance.options(["--scripted"]).scripted
    checked = acceptance.options(["--self-check"])
    assert checked.scripted and checked.tasks_file.endswith("self_check.yaml")


def test_tasks_are_run_once_unless_a_number_of_runs_is_given_and_the_wrong_runs_always_once():
    assert acceptance.options(["--scripted"]).repeat == 1
    assert acceptance.options(["--scripted"]).as_written is False
    assert acceptance.options(["--scripted", "--as-written"]).as_written is True
    assert acceptance.options(["--scripted", "--repeat", "5"]).repeat == 5
    for wrong in (["--scripted", "--repeat", "0"], ["--self-check", "--repeat", "2"]):
        with pytest.raises(SystemExit):
            acceptance.options(wrong)


def test_the_agents_code_can_be_taken_from_another_folder_and_a_folder_without_it_is_refused(
    tmp_path, monkeypatch
):
    (tmp_path / "src" / "cuga").mkdir(parents=True)
    (tmp_path / "src" / "cuga" / "__init__.py").write_text("")
    monkeypatch.setattr(acceptance.sys, "path", ["somewhere"])
    monkeypatch.setenv("PYTHONPATH", "elsewhere")

    told = acceptance.code_under_test(None, tmp_path, str(tmp_path / "src"))

    source = str((tmp_path / "src").resolve())
    assert told == f"the folder {source}"
    assert acceptance.sys.path == [source, "somewhere"]  # this process finds it first
    assert acceptance.os.environ["PYTHONPATH"].split(acceptance.os.pathsep) == [
        source,
        "elsewhere",
    ]  # and the server
    with pytest.raises(SystemExit, match="there is no cuga/ in that folder"):
        acceptance.code_under_test(None, tmp_path, str(tmp_path))
    with pytest.raises(SystemExit):
        acceptance.options(["--scripted", "--commit", "HEAD", "--code", str(tmp_path)])
    assert acceptance.options(["--scripted", "--code", "x"]).code == "x"


def test_only_the_named_variables_are_read_from_a_file_and_the_environment_comes_first(tmp_path, monkeypatch):
    kept = tmp_path / "env"
    kept.write_text("OTHER=never\nexport THE_BASE='http://here'\nTHE_KEY=from-the-file\n")
    monkeypatch.setenv("THE_KEY", "from-the-environment")
    monkeypatch.delenv("THE_BASE", raising=False)

    assert acceptance.named_in(str(kept), "THE_BASE", "THE_KEY") == {
        "THE_BASE": "http://here",
        "THE_KEY": "from-the-environment",
    }


@pytest.mark.parametrize("kept_in", ["the environment", "a file"])
def test_a_key_that_is_kept_as_openai_api_key_is_the_one_that_the_model_is_asked_with(
    tmp_path, monkeypatch, kept_in
):
    """The set-up of the process puts a stand-in into that variable, and the key was read after it: the
    model was asked with the stand-in."""
    made_up = "made-up-for-a-test"
    environment = {name: held for name, held in acceptance.os.environ.items() if name != "OPENAI_API_KEY"}
    environment["THE_BASE"] = "http://127.0.0.1:9/v1"
    named = ["--model", "m", "--base-url-env", "THE_BASE", "--api-key-env", "OPENAI_API_KEY"]
    if kept_in == "a file":
        (tmp_path / "env").write_text(f"OPENAI_API_KEY={made_up}\n")
        named += ["--env-file", str(tmp_path / "env")]
    else:
        environment["OPENAI_API_KEY"] = made_up
    # The command sets its process up: here it sets up a copy of the environment, and takes no signal.
    monkeypatch.setattr(acceptance.os, "environ", environment)
    monkeypatch.setattr(acceptance.signal, "signal", lambda *_: None)
    asked: Dict[str, str] = {}

    async def no_task_is_run(args: Any, tasks: Any, work: Path, out: Path, found: Any) -> Any:
        asked.update(acceptance.the_model(args, tasks, found)[0])
        return [], {"seconds": 0.0, "model": args.model}

    monkeypatch.setattr(acceptance, "run", no_task_is_run)

    assert acceptance.main([*named, "--out", str(tmp_path / "out")]) == 0

    assert asked == {"name": "m", "base": "http://127.0.0.1:9/v1", "key": made_up}
    # CUGA itself is still given the stand-in.
    assert environment["OPENAI_API_KEY"] == "not-used"  # pragma: allowlist secret


def _results() -> Any:
    tasks = [a_task(), a_task(name="status", task="another", surface="sdk")]
    good = judge(tasks[0], a_run())
    bad = judge(
        tasks[1], a_run(task="status", surface="sdk", answer="No idea.", seconds=30.0, tokens_read=4200)
    )
    return tasks, [good, bad], {"seconds": 31.5, "model": "m", "server_start_seconds": 11.0}


def test_the_table_tells_every_task_its_budget_the_run_before_and_what_was_wrong():
    tasks, results, facts = _results()

    told = acceptance.table(results, tasks, facts, {"cancel": {"seconds": 9.0, "model_calls": 3}})

    assert "10.0 (9.0) /25" in told and "3 (3) /4" in told and "4,200" in told
    assert "status: WRONG: the answer does not hold '1187'" in told
    assert "status: not as it should be: 30.0 s, and the budget is 25 s" in told
    assert (
        "2 tasks: 1 passed, 0 passed over budget, 1 failed | 31.5 s in all, of which the server's start 11.0 s"
        in told
    )


def test_a_run_is_kept_whole_and_as_one_line_and_a_failed_one_in_a_folder_of_its_own(tmp_path):
    tasks, results, facts = _results()
    (tmp_path / "server.log").write_text("log")

    failed = acceptance.keep(results, facts, tmp_path)

    whole = json.loads((tmp_path / "last.json").read_text())
    assert [one["task"] for one in whole["results"]] == ["cancel", "status"] and whole["model"] == "m"
    assert acceptance.before(tmp_path, "m") == {
        "cancel": {"verdict": "pass", "seconds": 10.0, "model_calls": 3, "tokens_read": 0},
        "status": {"verdict": "fail", "seconds": 30.0, "model_calls": 3, "tokens_read": 4200},
    }
    assert acceptance.before(tmp_path, "another model") == {}
    assert failed is not None and sorted(p.name for p in failed.iterdir()) == ["last.json", "server.log"]
    assert acceptance.keep(results[:1], facts, tmp_path) is None


def test_the_junit_report_has_a_case_for_every_task_and_a_failure_for_the_failed_one():
    tasks, results, facts = _results()
    results[0].notes, results[0].verdict = ["12 model calls, and the budget is 4"], WARN

    suite = ET.fromstring(acceptance.junit(results, facts, strict=False))
    strict = ET.fromstring(acceptance.junit(results, facts, strict=True))

    assert (suite.get("tests"), suite.get("failures")) == ("2", "1")
    assert [case.get("name") for case in suite.findall("testcase")] == ["cancel", "status"]
    assert "the answer does not hold" in suite.find("testcase[@name='status']/failure").get("message")
    assert strict.get("failures") == "2"


def test_a_wrong_run_counts_as_caught_only_for_its_reasons_and_one_that_passed_is_missed():
    task = a_task(fails_with=["the answer does not hold '1187'", "order 1187 was not cancelled"])
    caught_one = judge(task, a_run(answer="It is cancelled.", inside=["order 1187 was not cancelled"]))
    one_reason = judge(task, a_run(answer="It is cancelled."))
    passed = judge(a_task(fails_with=[]), a_run())

    assert acceptance.caught([caught_one], [task])[1] is True
    told, all_caught = acceptance.caught([one_reason], [task])
    assert all_caught is False and "not said: order 1187 was not cancelled" in told
    assert acceptance.caught([passed], [a_task()])[1] is False


# ── More runs than one of every task ─────────────────────────────────────────


def _three_runs() -> Any:
    """Two tasks, three runs of each: the second run of ``status`` failed, and its third was over budget."""
    tasks = [a_task(), a_task(name="status", task="another", surface="sdk")]
    results: List[Result] = []
    for number in (1, 2, 3):
        results.append(judge(tasks[0], a_run(repeat=number, seconds=8.0 + number, tokens_read=5000 + number)))
        results[-1].page["picture"] = f"chat-cancel-{number}.png"
        results.append(
            judge(
                tasks[1],
                a_run(
                    task="status",
                    surface="sdk",
                    repeat=number,
                    answer="No idea." if number == 2 else "Order 1187 has been cancelled.",
                    model_calls=7 if number == 3 else 3,
                    seconds=float(number),
                ),
            )
        )
        results[-1].page["picture"] = f"chat-status-{number}.png"
    return tasks, results, {"seconds": 60.0, "model": "m", "repeat": 3}


def test_what_shows_only_when_a_run_is_over_fails_the_runs_through_the_chat_page():
    tasks = [a_task(), a_task(name="status", task="another", surface="sdk")]
    by_chat, by_sdk = judge(tasks[0], a_run()), judge(tasks[1], a_run(task="status", surface="sdk"))

    acceptance.told_later([by_chat, by_sdk], tasks, secrets=[KEPT], log="a line\nno password here")
    assert (by_chat.verdict, by_chat.leaks) == (PASS, [])

    acceptance.told_later(
        [by_chat, by_sdk], tasks, secrets=[KEPT], log=f"WARNING the form held {KEPT}", sent={"another": 2}
    )
    assert by_chat.verdict == FAIL and by_chat.problems == ["the stored password stands in the server's log"]
    assert (by_sdk.verdict, by_sdk.leaks) == (PASS, [])  # the agent's own callbacks see what the SDK sends

    acceptance.told_later([by_chat], tasks, secrets=[KEPT], log=f"{KEPT}", sent={tasks[0].task: 1})
    assert by_chat.leaks == ["in the server's log", "in what the model was sent"]
    assert "the stored password stands in what the model was sent" in by_chat.problems


def test_the_runs_of_each_task_come_in_the_order_of_the_tasks_and_of_the_runs():
    tasks, results, _ = _three_runs()

    ordered = acceptance.by_task(list(reversed(results)), tasks)

    assert [(task.name, [run.repeat for run in runs]) for task, runs in ordered] == [
        ("cancel", [1, 2, 3]),
        ("status", [1, 2, 3]),
    ]


def test_many_runs_are_told_as_how_many_passed_and_how_far_they_lie_apart():
    tasks, results, facts = _three_runs()

    told = acceptance.table(results, tasks, facts, {"cancel": {"runs": 3, "passed": 2}, "status": {}})

    cancel, status = (
        next(line for line in told.splitlines() if line.startswith(name)) for name in ("cancel", "status")
    )
    assert "3 of 3 (2 of 3)" in cancel and "10.0, most 11.0 /25" in cancel and " 3 /4" in cancel
    assert "5,002" in cancel
    assert "2 of 3 " in status and "2.0, most 3.0 /25" in status and "3 to 7 /4" in status
    assert "status #2: WRONG: the answer does not hold '1187'" in told
    assert "status #3: not as it should be: 7 model calls, and the budget is 4" in told
    assert "2 tasks, 3 runs of each, 6 runs: 4 passed, 1 passed over budget, 1 failed | 60.0 s in all" in told


def test_many_runs_are_kept_as_the_middle_run_and_how_many_passed(tmp_path):
    tasks, results, facts = _three_runs()
    for number in (1, 2, 3):
        (tmp_path / f"chat-status-{number}.png").write_text("a picture")

    failed = acceptance.keep(results, facts, tmp_path)

    line = json.loads((tmp_path / "history.jsonl").read_text())
    assert line["repeat"] == 3
    assert line["tasks"]["cancel"] == {
        "verdict": "pass",
        "seconds": 10.0,
        "model_calls": 3,
        "tokens_read": 5002,
        "runs": 3,
        "passed": 3,
    }
    assert line["tasks"]["status"] == {
        "verdict": "fail",
        "seconds": 2.0,
        "model_calls": 3,
        "tokens_read": 0,
        "runs": 3,
        "passed": 2,
    }
    assert len(json.loads((tmp_path / "last.json").read_text())["results"]) == 6
    # Of many runs, the picture of the one that failed is kept with it.
    assert failed is not None and sorted(p.name for p in failed.iterdir()) == [
        "chat-status-2.png",
        "last.json",
    ]


def test_the_junit_report_has_a_case_for_every_run():
    _, results, facts = _three_runs()

    suite = ET.fromstring(acceptance.junit(results, facts, strict=False))

    names = [case.get("name") for case in suite.findall("testcase")]
    assert (suite.get("tests"), suite.get("failures")) == ("6", "1")
    assert names[:2] == ["cancel (run 1)", "status (run 1)"] and "status (run 2)" in names
    assert suite.find("testcase[@name='status (run 2)']/failure") is not None
    assert ET.fromstring(acceptance.junit(results, facts, strict=True)).get("failures") == "2"
