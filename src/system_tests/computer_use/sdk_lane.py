"""The tasks that go through the SDK: a ``CugaAgent`` that is given the application as an environment.

Every task gets an application, an agent and a conversation of its own, and the tasks run at the same
time in this process. What a run did is taken from the agent's hooks and from what the model service
reported, and what it changed is read from the application itself.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import random
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from langchain_core.callbacks import BaseCallbackHandler

from cuga.backend.hooks import AgentHooks
from system_tests.computer_use import apps
from system_tests.computer_use.tasks import Result, Task, judge, shows, worded

_KEPT = 600  # characters of a tool's reply that are kept with a run


def _said(content: Any) -> str:
    """What a message holds, as text. A message can come in parts."""
    return content if isinstance(content, str) else json.dumps(content, default=str, ensure_ascii=False)


class _Watch(AgentHooks, BaseCallbackHandler):
    """What one agent did: the model calls, the tools that the model called and what they replied, the
    tokens that the model service reported, and every place where the stored password stood."""

    def __init__(self, prefix: str, secrets: Sequence[str] = ()) -> None:
        self.prefix = prefix + "_"
        self.secrets = tuple(secrets)
        self.calls = self.read = self.written = 0
        self.asked = 0  # how often the user was asked for approval: the run counts it here as it goes
        self.steps: List[Dict[str, Any]] = []
        self.leaks: List[str] = []
        self.timeline: List[Any] = []
        self.began = time.perf_counter()

    def _at(self, what: str) -> None:
        self.timeline.append((round(time.perf_counter() - self.began, 2), what))

    def _short(self, tool: str) -> str:
        return tool[len(self.prefix) :] if tool.startswith(self.prefix) else tool

    def seen(self, place: str, text: str) -> None:
        """Note ``place`` when ``text`` holds the stored password."""
        if place not in self.leaks and shows(self.secrets, text):
            self.leaks.append(place)

    def before_llm_call(self, thread_id: Optional[str]) -> Any:
        # A call that has no reply when the model is asked again never ran: CUGA runs one tool of a
        # message, and a model can ask for two. Its reply would otherwise be taken for the next one's.
        for step in self.steps:
            if "reply" not in step:
                step["ran"] = False
        self.calls += 1
        self._at(f"model call {self.calls}")
        return None

    def on_chat_model_start(self, serialized: Any, messages: Any, **kwargs: Any) -> None:
        # What the agent sends the model: its instructions, the screens and the tools' replies. What the
        # model wrote before comes back in the same list, and is noted where it was written.
        for message in (messages or [[]])[0]:
            if getattr(message, "type", "") != "ai":
                self.seen("in what the model was sent", _said(getattr(message, "content", "")))

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        try:
            message = response.generations[0][0].message
        except (AttributeError, IndexError, TypeError):
            return
        used = getattr(message, "usage_metadata", None) or {}
        self.read += used.get("input_tokens", 0)
        self.written += used.get("output_tokens", 0)
        self.seen("in what the model wrote", _said(getattr(message, "content", "")))
        for call in getattr(message, "tool_calls", None) or []:
            # What the model asked for. A call that the user refuses never runs, and is still one.
            self.steps.append({"tool": self._short(call["name"]), "args": dict(call.get("args") or {})})
            self.seen("in a tool call of the model", _said(dict(call.get("args") or {})))
            self._at(f"the model calls {self._short(call['name'])}")

    def after_tool_call(self, tool: str, args: Any, result: Any) -> Any:
        short = self._short(tool)
        self._at(f"{short} replied")
        self.seen("in a tool's reply", str(result))
        for step in self.steps:
            if step["tool"] == short and "reply" not in step and step.get("ran", True):
                step["reply"] = str(result)[:_KEPT]
                break
        else:
            self.steps.append({"tool": short, "args": dict(args or {}), "reply": str(result)[:_KEPT]})
        return None


async def _one(
    task: Task, agent: Any, use: Any, desk: Any, watch: _Watch, number: int, variant: Optional[int] = None
) -> Result:
    from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType

    thread = f"{task.name}-{uuid.uuid4().hex[:8]}"
    asked_as = worded(task, variant)
    config = {"configurable": {"thread_id": thread}}
    most = 2 * task.most_calls  # a run has the steps of twice its budget: see the README on what that bounds

    def limit(*, goes_on: bool = False) -> Dict[str, Any]:
        # CUGA counts steps, and anew each time a run starts or goes on. A model call is a step, and so is
        # the tool call after it. What comes at a step over the limit is thrown away, an answer too. So the
        # last model call that the run has left is the last step within the limit. A run that goes on after
        # an approval has counted two steps before its next model call: the approval, and the tool call
        # that waited for it.
        left = most - watch.calls
        return {"configurable": {"cuga_lite_max_steps": max(1, 2 * left - 1 + (2 if goes_on else 0))}}

    answer, error = "", None
    watch.began = started = time.perf_counter()
    try:
        if getattr(use, "model_looks", True):
            await use.open(thread)  # the task needs the application: the first prompt holds its screen
            watch._at("the session is open")
        # Otherwise the loop that runs the agent opens it, which is what the task is there to try.
        result = await agent.invoke(asked_as, thread_id=thread, config=limit())
        while (await agent.graph.aget_state(config)).next == ("WaitForResponse",):
            if watch.calls >= most:
                error = f"not done after {most} model calls"
                break
            watch.asked += 1
            watch._at(f"the user is asked, and says {'yes' if task.approve else 'no'}")
            said = ActionResponse(
                action_id="tool_approval",
                response_type=ActionType.CONFIRMATION,
                confirmed=task.approve,
                timestamp=datetime.datetime.now().isoformat(),
            )
            result = await agent.invoke(
                None, thread_id=thread, config=limit(goes_on=True), action_response=said
            )
            if not task.approve:
                # CUGA ends a run that the user refused, and calls no tool: the host says what the user said.
                await use.deny(thread, by="the user of the task")
        answer, error = result.answer or "", error or result.error
    except Exception as problem:  # noqa: BLE001 - a run that breaks is a run that failed, and the others go on
        error = f"{type(problem).__name__}: {problem}"
    seconds = time.perf_counter() - started
    watch._at("the answer")
    watch.seen("in the answer", answer)
    values = dict(use.values(thread))
    made = Result(
        spare_for=spare_for(use.audit(thread)),
        task=task.name,
        surface=task.surface,
        environment=task.environment,
        seconds=round(seconds, 2),
        model_calls=watch.calls,
        approvals=watch.asked,
        tokens_read=watch.read,
        tokens_written=watch.written,
        answer=answer,
        error=error,
        steps=list(watch.steps),
        values=values,
        application=desk.held(),
        inside=apps.wrong_inside(task.application, desk),
        leaks=list(watch.leaks),
        timeline=list(watch.timeline),
        conversation=thread,
        at=datetime.datetime.now().isoformat(timespec="seconds"),
        repeat=number,
        asked=asked_as,
    )
    try:
        await use.close(thread)
    except Exception:  # noqa: BLE001, S110 - the run is judged by what it did, not by how its session ended
        pass
    return judge(task, made)


def spare_for(record: Sequence[Mapping[str, Any]]) -> Optional[float]:
    """For how many seconds the session of a conversation had been open when the conversation was given
    it, by the conversation's own record. None when its session was opened for it."""
    for entry in record:
        if entry.get("kind") == "opened" and entry.get("spare_for") is not None:
            return float(entry["spare_for"])
    return None


def not_set_up(task: Task, problem: BaseException, number: int = 1) -> Result:
    """A task whose application or agent could not be made: it failed before it was asked."""
    said = str(problem).splitlines()[0] if str(problem) else ""
    return judge(
        task,
        Result(
            task=task.name,
            surface=task.surface,
            environment=task.environment,
            error=f"the task could not be set up: {type(problem).__name__}: {said}",
            repeat=number,
        ),
    )


def given_up(task: Task, watch: _Watch, desk: Any, timeout: float, number: int = 1) -> Result:
    """A run that was not done in its time, with what was seen of it until then."""
    return judge(
        task,
        Result(
            task=task.name,
            surface=task.surface,
            environment=task.environment,
            seconds=timeout,
            model_calls=watch.calls,
            approvals=watch.asked,
            tokens_read=watch.read,
            tokens_written=watch.written,
            steps=list(watch.steps),
            timeline=list(watch.timeline),
            error=f"not done after {timeout:g} s",
            application=desk.held(),
            inside=apps.wrong_inside(task.application, desk),
            leaks=list(watch.leaks),
            repeat=number,
        ),
    )


async def _round(
    tasks: Sequence[Task],
    number: int,
    *,
    model: Any,
    work: Path,
    browser: Any,
    timeout: float,
    told: Callable[[Result], None],
    variant: Optional[int] = None,
) -> List[Result]:
    """Run ``tasks`` once, at the same time, each on an application and an agent of its own."""
    made: List[Any] = []
    never_began: List[Result] = []
    try:
        for task in tasks:
            # One after another: every agent adds its approval policy to the same store. A task whose
            # application or agent cannot be made failed, and the others are still run: the agent's code
            # may be that of a commit which does not know what the task asks for.
            desk = None
            try:
                desk = apps.desk(task.environment, work / f"terminal-{task.name}-{number}.json", task.setup)
                use = apps.adapter(
                    desk,
                    browser=browser,
                    procedures=task.procedures,
                    open_early=task.open_early,
                    spare_session=task.spare_session,
                    nothing_asks=task.nothing_asks,
                )
                watch = _Watch(use.prefix, apps.SECRETS)
                agent = await use.create_agent(
                    hooks=[watch], callbacks=[watch], filesystem_sync=False, model=model
                )
            except Exception as problem:  # noqa: BLE001 - told as the reason why this task failed
                if desk is not None:
                    desk.stop()
                never_began.append(not_set_up(task, problem, number))
                told(never_began[-1])
                continue
            made.append((task, agent, use, desk, watch))

        async def bounded(task: Task, agent: Any, use: Any, desk: Any, watch: _Watch) -> Result:
            try:
                result = await asyncio.wait_for(_one(task, agent, use, desk, watch, number, variant), timeout)
            except asyncio.TimeoutError:
                result = given_up(task, watch, desk, timeout, number)
            told(result)
            return result

        done = [*never_began, *(await asyncio.gather(*(bounded(*one) for one in made)))]
        by_name = {result.task: result for result in done}
        return [by_name[task.name] for task in tasks]
    finally:
        for _task, agent, _use, desk, _watch in made:
            try:
                await agent.aclose()
            except Exception:  # noqa: BLE001, S110 - the next one is still closed
                pass
            desk.stop()


async def run(
    tasks: Sequence[Task],
    *,
    model: Any,
    work: Path,
    browser: Any,
    timeout: float,
    told: Callable[[Result], None] = lambda result: None,
    repeat: int = 1,
    unique: bool = True,
) -> List[Result]:
    """Run ``tasks`` at the same time, each on an application and an agent of its own, and all of that
    ``repeat`` times, one round after another. ``browser`` is the one that the web sessions share.
    ``told`` is called with every result as it comes. With ``unique`` every request is worded a little
    differently, so that no model service answers it from what it kept."""
    results: List[Result] = []
    first = random.SystemRandom().randrange(3**12)  # no round of this run words a request as another does
    for number in range(1, repeat + 1):
        try:
            results += await _round(
                tasks,
                number,
                model=model,
                work=work,
                browser=browser,
                timeout=timeout,
                told=told,
                variant=first + number if unique else None,
            )
        except Exception as problem:  # noqa: BLE001 - a round that broke failed, and the next one is still run
            why = f"{type(problem).__name__}: {str(problem).splitlines()[0] if str(problem) else ''}"
            for task in tasks:
                broken = Result(
                    task=task.name,
                    surface=task.surface,
                    environment=task.environment,
                    error=why,
                    repeat=number,
                )
                results.append(judge(task, broken))
                told(results[-1])
    return results
