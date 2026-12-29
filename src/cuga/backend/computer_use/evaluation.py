"""Measuring the agent on a set of tasks.

A task is data: what to ask, what the user answers when asked for approval,
and what has to be true when the agent is done. Code decides whether a run
succeeded. The model is not asked whether it did.

    - name: status-of-an-order
      task: What is the status of order 1183, and what is its total?
      answer: [open, "129.00"]
      approvals: 0

``Bench`` runs tasks on one application through an ordinary ``CugaAgent``: one
agent for every run, and a conversation and a session of its own for each.
``table`` says how the runs went, and ``save`` keeps them.
"""

from __future__ import annotations

import datetime
import json
import re
import statistics
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import yaml
from langchain_core.callbacks import BaseCallbackHandler
from pydantic import BaseModel, ConfigDict, ValidationError

from cuga.backend.hooks import AgentHooks

from .adapter import ComputerUse


_KEPT = 600  # characters of a tool's reply that are kept with a run


class Task(BaseModel):
    """One thing to ask the agent, and what has to be true afterwards.

    ``answer`` lists what the answer has to hold, and ``never`` what it may not hold. Each is
    plain text, compared without regard to case, spacing and emphasis marks, or a pattern when
    written between slashes. ``approve`` is what the user says when asked, and ``approvals`` how
    often the user has to be asked. ``state`` is the state the application has to be in at the
    end, and ``values`` what a procedure has to have read. ``setup`` and ``application`` are for
    whoever can look into the application itself: how it starts, and what it has to hold after
    the run.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    task: str
    answer: Tuple[str, ...] = ()
    never: Tuple[str, ...] = ()
    approve: bool = True
    approvals: Optional[int] = None
    state: Optional[str] = None
    values: Mapping[str, str] = {}
    procedures: bool = True
    most_calls: int = 30
    setup: Mapping[str, Any] = {}
    application: Mapping[str, Any] = {}


def load_tasks(path: Union[str, Path]) -> List[Task]:
    """The tasks in a YAML or JSON file: a list. Raises ``ValueError`` that names the task and the place."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text) if str(path).endswith(".json") else yaml.safe_load(text)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: not valid: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError(f"{path}: the file has to hold a list of tasks")
    tasks: List[Task] = []
    for number, one in enumerate(data, start=1):
        try:
            tasks.append(Task.model_validate(one))
        except ValidationError as exc:
            where = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
            raise ValueError(f"{path}: task {number}: {where}") from exc
    twice = sorted({t.name for t in tasks if sum(other.name == t.name for other in tasks) > 1})
    if twice:
        raise ValueError(f"{path}: more than one task is named {', '.join(twice)}")
    return tasks


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[*_`]", "", text).lower().split())


def holds(text: str, wanted: str) -> bool:
    """Whether ``text`` holds ``wanted``: a pattern when written between slashes, plain words otherwise."""
    if len(wanted) > 2 and wanted.startswith("/") and wanted.endswith("/"):
        return re.search(wanted[1:-1], text, re.IGNORECASE | re.DOTALL) is not None
    return _plain(wanted) in _plain(text)


def judge(
    task: Task,
    *,
    answer: str,
    error: Optional[str] = None,
    approvals: int = 0,
    state: Optional[str] = None,
    values: Optional[Mapping[str, str]] = None,
    inside: Sequence[str] = (),
) -> Tuple[List[str], List[str]]:
    """What is wrong with a run of ``task``, and what was only not as it should be.

    The first list is empty when the task was done right. ``inside`` is what somebody who looked
    into the application itself found wrong there. The second list holds what leaves the task
    done and still falls short: the user was asked more often than was needed.
    """
    wrong: List[str] = []
    short: List[str] = []
    if error:
        wrong.append(f"the run ended with an error: {error}")
    wrong += [f"the answer does not hold {wanted!r}" for wanted in task.answer if not holds(answer, wanted)]
    wrong += [f"the answer holds {unwanted!r}" for unwanted in task.never if holds(answer, unwanted)]
    if task.approvals is not None and approvals < task.approvals:
        wrong.append(f"the user was asked {approvals} times, and {task.approvals} was expected")
    elif task.approvals is not None and approvals > task.approvals:
        short.append(f"the user was asked {approvals} times, and {task.approvals} would have done")
    if task.state is not None and state != task.state:
        wrong.append(f"the application ended in state {state or 'not recognised'}, not in {task.state}")
    for name, wanted in task.values.items():
        read = (values or {}).get(name)
        if read is None:
            wrong.append(f"no value {name} was read")
        elif not holds(read, wanted):
            wrong.append(f"the value {name} is {read!r}, and {wanted!r} was expected")
    return [*wrong, *inside], short


@dataclass(slots=True)
class Run:
    """One run of one task: whether it succeeded, what it cost, and what was wrong.

    ``done`` says that the task was done right. ``ok`` says that it was also done as it should
    be: the user was asked no more often than was needed. ``problems`` is why a run is not
    done, and ``short`` why one that is done is not ok.
    """

    task: str
    number: int
    ok: bool
    done: bool
    problems: List[str]
    short: List[str]
    model_calls: int
    approvals: int
    seconds: float
    tokens_read: int
    tokens_written: int
    answer: str
    state: Optional[str] = None
    values: Dict[str, str] = field(default_factory=dict)
    at: str = ""
    where: str = ""
    steps: List[Dict[str, Any]] = field(default_factory=list)  # every tool call of the run, and its reply
    conversation: str = ""  # the conversation of the run: its audit is found by it


class _Counted(AgentHooks):
    """Counts the model calls, and keeps what each tool was called with and what it said."""

    def __init__(self) -> None:
        self.calls = 0
        self.steps: List[Dict[str, Any]] = []

    def before_llm_call(self, thread_id: Optional[str]) -> Any:
        self.calls += 1
        return None

    def after_tool_call(self, tool: str, args: Any, result: Any) -> Any:
        self.steps.append({"tool": tool, "args": dict(args or {}), "reply": str(result)[:_KEPT]})
        return None


class _Usage(BaseCallbackHandler):
    """Adds up the tokens that the model service reports."""

    def __init__(self) -> None:
        self.read = self.written = 0

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        try:
            used = response.generations[0][0].message.usage_metadata or {}
        except (AttributeError, IndexError, TypeError):
            return
        self.read += used.get("input_tokens", 0)
        self.written += used.get("output_tokens", 0)


class Bench:
    """One application with one agent on it, for running tasks.

    ``before`` is called with a task before each of its runs: it puts the application into the
    state the task starts from. ``inside`` is called after a run and says what is wrong in the
    application itself. Both are for an application that the caller can reach into. Without
    them a run is judged by what the agent said, what it was allowed, and where it ended.
    Further arguments are passed on to ``CugaAgent``.
    """

    def __init__(
        self,
        use: ComputerUse,
        *,
        model: Any = None,
        before: Optional[Callable[[Task], Any]] = None,
        inside: Optional[Callable[[Task], Sequence[str]]] = None,
        where: str = "",
        **agent_options: Any,
    ) -> None:
        self.use, self.where = use, where or use.name
        self._model, self._before, self._inside = model, before, inside
        self._agent_options = agent_options  # passed on to CugaAgent as they are
        self._agent: Any = None
        self._counted, self._usage = _Counted(), _Usage()

    async def run(self, task: Task, number: int = 1) -> Run:
        """Run ``task`` once, in a conversation of its own, and judge it."""
        from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType

        if self._agent is None:
            given = {"model": self._model} if self._model is not None else {}
            self._agent = await self.use.create_agent(
                hooks=[self._counted],
                callbacks=[self._usage],
                **{"filesystem_sync": False, **given, **self._agent_options},
            )
        if self._before is not None:
            self._before(task)
        thread = f"{task.name}-{number}-{uuid.uuid4().hex[:8]}"
        config = {"configurable": {"thread_id": thread}}
        calls, read, written = self._counted.calls, self._usage.read, self._usage.written
        self._counted.steps = []

        def limit(*, goes_on: bool = False) -> Dict[str, Any]:
            # CUGA counts steps, and anew each time a run starts or goes on. A model call is a step, and so
            # is the tool call after it. What comes at a step over the limit is thrown away, an answer too.
            # So the last model call that the task has left is the last step within the limit: its answer
            # is kept, and no model is asked after it. A run that goes on after an approval has counted two
            # steps before its next model call: the approval, and the tool call that waited for it.
            left = task.most_calls - (self._counted.calls - calls)
            return {"configurable": {"cuga_lite_max_steps": max(1, 2 * left - 1 + (2 if goes_on else 0))}}

        answer, error, asked = "", None, 0
        started = time.perf_counter()
        try:
            await self.use.open(thread)  # the task needs the application: the first prompt holds the screen
            result = await self._agent.invoke(task.task, thread_id=thread, config=limit())
            while (await self._agent.graph.aget_state(config)).next == ("WaitForResponse",):
                if self._counted.calls - calls >= task.most_calls:
                    error = f"not done after {task.most_calls} model calls"
                    break
                asked += 1
                said = ActionResponse(
                    action_id="tool_approval",
                    response_type=ActionType.CONFIRMATION,
                    confirmed=task.approve,
                    timestamp=datetime.datetime.now().isoformat(),
                )
                result = await self._agent.invoke(
                    None, thread_id=thread, config=limit(goes_on=True), action_response=said
                )
                if not task.approve:
                    # CUGA ends a run that the user refused, and calls no tool: the host says what the user said.
                    await self.use.deny(thread, by="the user of the task")
            answer, error = result.answer or "", error or result.error
        except Exception as problem:  # noqa: BLE001 - a run that breaks is a run that failed, and the next one goes on
            error = f"{type(problem).__name__}: {problem}"
        seconds = time.perf_counter() - started

        view = self.use.stepper.view(self.use.key(thread))
        state = view[1] if view else None
        values = dict(self.use.values(thread))
        inside = list(self._inside(task)) if self._inside is not None else []
        problems, short = judge(
            task, answer=answer, error=error, approvals=asked, state=state, values=values, inside=inside
        )
        await self.use.close(thread)
        return Run(
            task=task.name,
            number=number,
            ok=not problems and not short,
            done=not problems,
            problems=problems,
            short=short,
            model_calls=self._counted.calls - calls,
            approvals=asked,
            seconds=round(seconds, 2),
            tokens_read=self._usage.read - read,
            tokens_written=self._usage.written - written,
            answer=answer,
            state=state,
            values=values,
            at=datetime.datetime.now().isoformat(timespec="seconds"),
            where=self.where,
            steps=list(self._counted.steps),
            conversation=thread,
        )

    async def aclose(self) -> None:
        await self.use.aclose()
        if self._agent is not None:
            await self._agent.aclose()


def save(runs: Sequence[Run], path: Union[str, Path]) -> None:
    """Add the runs to a file, one line of JSON each. The folder of the file is made when it is not there."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as out:
        for run in runs:
            out.write(json.dumps(asdict(run), ensure_ascii=False) + "\n")


def load(path: Union[str, Path]) -> List[Run]:
    """The runs that ``save`` kept in a file. Raises ``ValueError`` that names the line that is no run."""
    known = {one.name for one in fields(Run)}
    runs: List[Run] = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            kept = json.loads(line)
            runs.append(Run(**{name: value for name, value in kept.items() if name in known}))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{path}: line {number}: not a run: {exc}") from exc
    return runs


def table(runs: Sequence[Run]) -> str:
    """How the runs went, task by task: how many were done right, how many of those as they should be, what
    a run cost, and what went wrong."""
    by_task: Dict[str, List[Run]] = {}
    for run in runs:
        by_task.setdefault(run.task, []).append(run)
    width = max([len(name) for name in by_task] + [4])
    lines = [f"{'task':<{width}}  done   as it should   model calls   seconds   tokens read  what went wrong"]
    for name, mine in by_task.items():
        calls = ", ".join(str(run.model_calls) for run in mine)
        wrong = sorted({said for run in mine for said in (*run.problems, *run.short)})
        lines.append(
            f"{name:<{width}}  {sum(r.done for r in mine)}/{len(mine):<4} {sum(r.ok for r in mine)}/{len(mine):<12} "
            f"{calls:<13} {statistics.median(r.seconds for r in mine):>7.1f}"
            f"   {round(statistics.median(r.tokens_read for r in mine)):>11,}  {'; '.join(wrong)}"
        )
    done, good, total = sum(run.done for run in runs), sum(run.ok for run in runs), len(runs)
    if total:
        lines.append(
            f"{'all':<{width}}  {done}/{total} runs done right ({100 * done / total:.0f}%), {good} of them as they "
            f"should be ({100 * good / total:.0f}%); {sum(r.model_calls for r in runs)} model calls, "
            f"{sum(r.tokens_read for r in runs):,} tokens read"
        )
    return "\n".join(lines)
