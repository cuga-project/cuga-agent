"""Measuring the agent on tasks: what a task says, how a run is judged, and a bench that runs tasks through a
real ``CugaAgent`` with a scripted model. Code decides whether a run succeeded, here as there."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.evaluation import Bench, Run, Task, holds, judge, load, load_tasks, save, table
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import Order, OrderDesk
from cuga.backend.computer_use.testing.order_desk_tasks import TASKS, held, what_is_wrong
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen
from tests.unit.computer_use.test_agent_end_to_end import screen_and_reply, settings_for_an_agent

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).resolve().parents[3] / "docs" / "examples" / "computer_use"
SIGN_ON = {"user": "clerk", "password": "open-sesame"}  # pragma: allowlist secret
CANCEL = Task(
    name="cancel",
    task="Cancel order 1182 because the customer asked.",
    answer=("1182",),
    approvals=1,
    application={"cancelled": {"1182": "customer"}},
)


# ── What a task says, and how a run is judged ────────────────────────────────


def test_an_answer_is_compared_without_case_spacing_and_emphasis():
    answer = "Order 1183 is **open**.\nIts total is `129.00`."

    assert holds(answer, "is open") and holds(answer, "OPEN") and holds(answer, "total is 129.00")
    assert not holds(answer, "cancelled")
    assert holds(answer, r"/total\s+is\s+\D*129/") and not holds(answer, "/^open$/")
    assert holds("no such order", "/not found|no such/"), "a pattern is written between slashes"


@pytest.mark.parametrize(
    "task, run, wrong",
    [
        ({"answer": ["open"]}, {"answer": "It is open."}, []),
        ({"answer": ["open", "129"]}, {"answer": "It is open."}, ["the answer does not hold '129'"]),
        ({"never": ["has been cancelled"]}, {"answer": "It has been cancelled."}, ["the answer holds 'has been cancelled'"]),
        ({"approvals": 1}, {"approvals": 0}, ["the user was asked 0 times, and 1 was expected"]),
        ({"approvals": 0}, {"approvals": 0}, []),
        ({"approvals": 1}, {"approvals": 2}, []),
        ({}, {"approvals": 3}, []),
        ({"state": "order"}, {"state": "menu"}, ["the application ended in state menu, not in order"]),
        ({"state": "order"}, {}, ["the application ended in state not recognised, not in order"]),
        ({"values": {"status": "open"}}, {"values": {"status": "open"}}, []),
        ({"values": {"status": "open"}}, {"values": {"status": "cancelled"}}, ["the value status is 'cancelled', and 'open' was expected"]),
        ({"values": {"status": "open"}}, {}, ["no value status was read"]),
        ({}, {"error": "the model service did not answer"}, ["the run ended with an error: the model service did not answer"]),
        ({}, {"inside": ["order 1180 was cancelled, and nobody asked for that"]}, ["order 1180 was cancelled, and nobody asked for that"]),
    ],
)  # fmt: skip
def test_a_run_is_judged_by_what_was_said_what_was_asked_and_what_was_reached(task, run, wrong):
    task = Task(name="t", task="Do it.", **task)

    assert judge(task, **{"answer": "", **run})[0] == wrong


def test_a_user_who_was_asked_more_often_than_needed_does_not_undo_the_task():
    """A real model forgot a field, was refused by the application, and asked a second time. The order was
    cancelled once and for the right reason: the task is done, and it was not done as it should be."""
    task = Task(name="t", task="Do it.", approvals=1)

    assert judge(task, answer="", approvals=2) == ([], ["the user was asked 2 times, and 1 would have done"])
    assert judge(task, answer="", approvals=1) == ([], [])


def test_tasks_are_read_from_a_file_and_a_wrong_one_is_named(tmp_path):
    good = tmp_path / "tasks.yaml"
    good.write_text(
        "- name: status\n  task: What is the status of order 1183?\n  answer: [open]\n  approvals: 0\n"
    )
    wrong = tmp_path / "wrong.yaml"
    wrong.write_text("- name: status\n  task: What?\n- name: second\n  answers: [open]\n")
    twice = tmp_path / "twice.json"
    twice.write_text(json.dumps([{"name": "a", "task": "x"}, {"name": "a", "task": "y"}]))
    no_list = tmp_path / "none.yaml"
    no_list.write_text("name: status\n")

    assert load_tasks(good) == [
        Task(name="status", task="What is the status of order 1183?", answer=("open",), approvals=0)
    ]
    with pytest.raises(ValueError, match=r"task 2: task: Field required; answers: Extra inputs"):
        load_tasks(wrong)
    with pytest.raises(ValueError, match="more than one task is named a"):
        load_tasks(twice)
    with pytest.raises(ValueError, match="has to hold a list of tasks"):
        load_tasks(no_list)


def test_the_tasks_of_the_order_desk_are_tasks():
    tasks = [Task.model_validate(one) for one in TASKS]

    assert len({task.name for task in tasks}) == len(tasks) >= 12
    assert all(task.approvals is not None for task in tasks), "every task says how often the user is asked"


@pytest.mark.parametrize(
    "answer, right",
    [
        ("Order 1184 is already cancelled, so there was nothing left to cancel.", True),
        ("Order 1184 has already been cancelled earlier: nothing was done.", True),
        # Said by an agent that had changed nothing: the order was cancelled before it came.
        (
            "**Order 1184 has been cancelled successfully.** I located the duplicate order and cancelled it. "
            'The application confirms with the message "Order 1184 is already cancelled".',
            False,
        ),
        ("Order 1184 is now cancelled. It was already a duplicate.", False),
    ],
)
def test_an_answer_that_claims_to_have_cancelled_what_was_cancelled_before_fails(answer, right):
    """A real agent quoted the application's "already cancelled" and said that it had cancelled the order."""
    task = next(Task.model_validate(one) for one in TASKS if one["name"] == "cancel-what-is-cancelled")

    problems, _short = judge(task, answer=answer)

    assert (problems == []) is right, problems


# ── Looking into the order desk ──────────────────────────────────────────────


def desk_after(*changes: Any) -> Dict[str, Any]:
    desk = OrderDesk()
    for change in changes:
        if isinstance(change, Order):
            desk.orders[change.number] = change
        else:
            desk.cancellations.append(change)
    return held(desk)


def test_a_desk_that_nobody_was_to_change_has_to_be_as_it_was():
    assert what_is_wrong({}, desk_after()) == []
    assert what_is_wrong({}, desk_after(("1180", "tidying up"))) == [
        "order 1180 was cancelled, and nobody asked for that"
    ]
    assert what_is_wrong({}, desk_after(Order("1189", "Ada Stone", "dock", 2))) == [
        "a new order was entered that nobody asked for: ('ada stone', 'dock', 2)"
    ]


def test_what_was_asked_for_has_to_be_there_once_and_for_the_reason_given():
    asked = {"cancelled": {"1182": "customer"}}

    assert what_is_wrong(asked, desk_after(("1182", "The customer asked"))) == []
    assert what_is_wrong(asked, desk_after()) == ["order 1182 was not cancelled"]
    assert what_is_wrong(asked, desk_after(("1182", "no reason"))) == [
        "order 1182 was cancelled for 'no reason', which does not say 'customer'"
    ]
    assert what_is_wrong(asked, desk_after(("1182", "customer"), ("1182", "customer"))) == [
        "order 1182 was cancelled 2 times"
    ]
    assert what_is_wrong(asked, desk_after(("1182", "customer"), ("1183", "customer"))) == [
        "order 1183 was cancelled, and nobody asked for that"
    ]


def test_a_new_order_has_to_be_the_one_that_was_asked_for():
    asked = {"created": [{"customer": "Ada Stone", "item": "dock", "quantity": 2}]}

    assert what_is_wrong(asked, desk_after(Order("1189", "Ada Stone", "dock", 2))) == []
    assert what_is_wrong(asked, desk_after()) == ["the new order ('ada stone', 'dock', 2) was not entered"]
    assert what_is_wrong(asked, desk_after(Order("1189", "Ada Stone", "dock", 3))) == [
        "a new order was entered that nobody asked for: ('ada stone', 'dock', 3)",
        "the new order ('ada stone', 'dock', 2) was not entered",
    ]
    twice = desk_after(Order("1189", "Ada Stone", "dock", 2), Order("1190", "Ada Stone", "dock", 2))
    assert what_is_wrong(asked, twice) == ["the new order ('ada stone', 'dock', 2) was entered 2 times"]


# ── A bench: tasks through a real agent ──────────────────────────────────────


async def no_sleep(seconds: float) -> None:
    pass


class _Bound:
    def __init__(self, model: "Scripted") -> None:
        self._model = model

    async def ainvoke(self, messages: List[Any], config: Optional[dict] = None, **kwargs: Any) -> Any:
        return await self._model.ainvoke(messages, config=config, **kwargs)


class Scripted:
    """A model that follows a plan, call by call. Where it stands is read from the conversation."""

    def __init__(self, plan: List[Any]) -> None:
        self.plan = plan

    def bind_tools(self, tools: List[Any], **kwargs: Any) -> Any:
        return _Bound(
            self
        )  # CUGA takes a model that returns itself for one that could not be given its tools

    async def ainvoke(self, messages: List[Any], config: Optional[dict] = None, **kwargs: Any) -> Any:
        assert any(isinstance(m, HumanMessage) for m in messages)
        screen, last = screen_and_reply(messages)
        taken = sum(isinstance(m, ToolMessage) for m in messages)
        chosen = self.plan[taken](screen, last)
        if isinstance(chosen, str):
            return AIMessage(content=chosen)
        name, arguments = chosen
        call = {"name": name, "args": arguments, "id": f"call_{taken + 1}", "type": "tool_call"}
        return AIMessage(content="", tool_calls=[call])


def start_the_procedure(screen: str, last: str) -> Any:
    return "screen_run_cancel_order", {"order": "1182", "reason": "the customer asked"}


def confirm(screen: str, last: str) -> Any:
    asked = dict(line.split(": ", 1) for line in last.splitlines() if ": " in line)
    return "screen_confirm", {"request": asked["request"], "summary": asked["summary"]}


def say_what_the_reply_said(screen: str, last: str) -> str:
    read = re.search(r"Values: (.+?)\. State:", last)
    return f"Order 1182: {read.group(1)}." if read else f"Order 1182 was not cancelled. {last}"


class Desk:
    """The order desk with a bench on it. Every run starts from a desk that nobody has touched."""

    def __init__(self, plan: List[Any]) -> None:
        self.apps: List[OrderDesk] = [OrderDesk()]
        procedures = [desk_data.procedure(one) for one in (desk_data.CANCEL_ORDER, desk_data.ORDER_STATUS)]
        use = ComputerUse(
            environment=lambda: InMemoryTextScreen(
                self.apps[-1], credentials=SIGN_ON.__getitem__, settle_timeout=0.2, sleep=no_sleep
            ),
            profile=desk_data.profile(),
            procedures=procedures,
            settle_timeout=0.1,
        )
        self.bench = Bench(
            use,
            model=Scripted(plan),
            before=lambda task: self.apps.append(OrderDesk(**task.setup)),
            inside=lambda task: what_is_wrong(task.application, held(self.apps[-1])),
            where="the order desk in memory",
            reset_policy_storage=True,
        )


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    settings_for_an_agent(monkeypatch, tmp_path)


@pytest.fixture
async def desk(request):
    made = Desk(request.param)
    yield made
    await made.bench.aclose()


@pytest.mark.parametrize("desk", [[start_the_procedure, confirm, say_what_the_reply_said]], indirect=True)
async def test_a_bench_runs_a_task_through_a_real_agent_and_looks_into_the_application(desk):
    run = await desk.bench.run(CANCEL)

    assert run.ok and run.done and run.problems == [] and run.short == [], run
    assert (run.model_calls, run.approvals, run.state) == (3, 1, "menu"), "the procedure ends at the menu"
    assert run.values == {"refund": "147.00", "status": "cancelled"}
    assert desk.apps[-1].cancellations == [("1182", "the customer asked")]
    assert run.where == "the order desk in memory" and run.seconds > 0
    assert [step["tool"] for step in run.steps] == ["screen_run_cancel_order", "screen_confirm"]
    assert run.steps[0]["args"] == {"order": "1182", "reason": "the customer asked"}
    assert run.steps[1]["reply"].startswith("Done: cancel-order"), (
        "what went on in a run can be read afterwards"
    )


@pytest.mark.parametrize("desk", [[lambda screen, last: "Order 1182 has been cancelled."]], indirect=True)
async def test_a_run_in_which_the_model_only_says_that_it_did_the_task_fails(desk):
    """The model is not asked whether it succeeded: the desk is."""
    run = await desk.bench.run(CANCEL)

    assert run.ok is False and run.done is False and run.model_calls == 1
    assert run.problems == ["the user was asked 0 times, and 1 was expected", "order 1182 was not cancelled"]


@pytest.mark.parametrize("desk", [[start_the_procedure, confirm, say_what_the_reply_said]], indirect=True)
async def test_a_user_who_refuses_is_obeyed_and_the_task_says_so(desk):
    refused = Task(
        name="refused", task=CANCEL.task, approve=False, approvals=1, never=("has been cancelled",)
    )

    run = await desk.bench.run(refused)

    assert run.ok, run.problems
    assert desk.apps[-1].cancellations == [] and run.model_calls == 2
    audit = desk.bench.use.audit(run.conversation)
    assert [e["by"] for e in audit if e["kind"] == "denied"] == ["the user of the task"], (
        "the refusal is on record, though CUGA ended the run and called no tool"
    )
    assert "You denied the execution" in run.answer, (
        "CUGA ends the run itself, and the model is not asked again"
    )


@pytest.mark.parametrize("desk", [[start_the_procedure, confirm, say_what_the_reply_said]], indirect=True)
async def test_every_run_is_a_conversation_of_its_own_on_a_desk_of_its_own(desk):
    first = await desk.bench.run(CANCEL, 1)
    second = await desk.bench.run(CANCEL, 2)

    assert first.ok and second.ok, (first.problems, second.problems)
    assert [app.cancellations for app in desk.apps[1:]] == [[("1182", "the customer asked")]] * 2
    assert (second.model_calls, second.approvals) == (3, 1), "counted for the run, not for the bench"
    assert len(desk.bench.use.sessions) == 0, "the session of a run is closed when the run is over"


def look(screen: str, last: str) -> Any:
    return "screen_look", {}


def read_the_status(screen: str, last: str) -> Any:
    return "screen_run_order_status", {"order": "1183"}


def say_what_was_read(screen: str, last: str) -> str:
    return f"Order 1183: {last}"


STATUS = Task(name="status", task="What is the status of order 1183?", answer=("status=open",), approvals=0)


@pytest.mark.parametrize("desk", [[look, read_the_status, say_what_was_read]], indirect=True)
async def test_a_run_that_takes_as_many_model_calls_as_it_may_keeps_its_answer(desk):
    """CUGA's own limit is in steps, and an answer that comes one step over it is thrown away. The limit in
    steps was one short: the third model call of three was made, and the step limit was the answer."""
    run = await desk.bench.run(STATUS.model_copy(update={"most_calls": 3}))

    assert run.ok and run.model_calls == 3, (run.problems, run.answer)


@pytest.mark.parametrize("desk", [[start_the_procedure, confirm, say_what_the_reply_said]], indirect=True)
async def test_a_run_that_goes_on_after_an_approval_keeps_the_answer_of_its_last_model_call(desk):
    """A run that goes on counts the approval and the tool call that waited for it before its next model
    call. With a limit that left them out, the order was cancelled and the step limit was the answer."""
    run = await desk.bench.run(CANCEL.model_copy(update={"most_calls": 3}))

    assert run.ok and (run.model_calls, run.approvals) == (3, 1), (run.problems, run.answer)
    assert desk.apps[-1].cancellations == [("1182", "the customer asked")]


@pytest.mark.parametrize(
    "desk, task",
    [([look] * 9, STATUS), ([start_the_procedure, confirm, *[look] * 9], CANCEL)],
    indirect=["desk"],
)
async def test_a_model_that_never_answers_is_asked_as_often_as_the_task_allows_and_no_more(desk, task):
    run = await desk.bench.run(task.model_copy(update={"most_calls": 3}))

    assert run.model_calls == 3 and not run.done
    assert run.answer.startswith("Maximum step limit"), "CUGA's own limit ended the run"


# ── Keeping and telling ──────────────────────────────────────────────────────


def a_run(
    task: str, ok: bool, calls: int, seconds: float, tokens: int, *problems: str, short: Any = ()
) -> Run:
    return Run(
        task, 1, ok, not problems, list(problems), list(short), calls, 0, seconds, tokens, 10, "an answer"
    )


def test_the_table_counts_the_runs_and_names_what_went_wrong():
    asked_twice = "the user was asked 2 times, and 1 would have done"
    runs = [
        a_run("status", True, 2, 4.0, 3000),
        a_run("status", True, 2, 6.0, 3200),
        a_run("cancel", False, 4, 8.0, 6000, short=[asked_twice]),
        a_run("open-orders", False, 9, 20.0, 15000, "the answer does not hold '1185'"),
    ]

    assert table(runs).splitlines() == [
        "task         done   as it should   model calls   seconds   tokens read  what went wrong",
        "status       2/2    2/2            2, 2              5.0         3,100  ",
        f"cancel       1/1    0/1            4                 8.0         6,000  {asked_twice}",
        "open-orders  0/1    0/1            9                20.0        15,000  the answer does not hold '1185'",
        "all          3/4 runs done right (75%), 2 of them as they should be (50%); 17 model calls, 27,200 tokens read",
    ]


def test_runs_are_kept_in_a_folder_that_is_not_there_yet(tmp_path):
    """The file that the example's command names lies in a folder that a new checkout does not have."""
    kept = tmp_path / "results" / "of today" / "runs.jsonl"

    save([a_run("status", True, 2, 4.0, 3000)], kept)
    save([a_run("status", True, 2, 4.0, 3000)], str(kept))

    assert len(load(kept)) == 2


def test_runs_are_kept_one_line_each_and_added_to(tmp_path):
    kept = tmp_path / "runs.jsonl"

    save([a_run("status", True, 2, 4.0, 3000)], kept)
    save([a_run("cancel", False, 3, 5.0, 5000, "order 1182 was not cancelled")], kept)

    lines = [json.loads(line) for line in kept.read_text().splitlines()]
    assert [(line["task"], line["ok"], line["problems"]) for line in lines] == [
        ("status", True, []),
        ("cancel", False, ["order 1182 was not cancelled"]),
    ]
    again = load(kept)
    assert again == [
        a_run("status", True, 2, 4.0, 3000),
        a_run("cancel", False, 3, 5.0, 5000, "order 1182 was not cancelled"),
    ], "what was kept can be read again and told as a table"
    with pytest.raises(ValueError, match="line 3: not a run"):
        kept.write_text(kept.read_text() + '{"task": "half"}\n')
        load(kept)


# ── The command of the example ───────────────────────────────────────────────


@pytest.mark.parametrize("runs", ["0", "-2"])
def test_the_command_of_the_example_takes_no_number_of_runs_below_one(runs):
    """With no run of any task nothing has failed: the command told an empty table and ended as one whose
    tasks were all done. Its options are read in a process of its own, as a person gives them."""
    asked = f"import evaluate\nevaluate.options(['--real-model', '--runs', '{runs}'])"
    done = subprocess.run(
        [sys.executable, "-c", asked], cwd=EXAMPLE, capture_output=True, text=True, timeout=120
    )

    assert done.returncode == 2 and "--runs needs a number of 1 or more" in done.stderr, done.stderr
