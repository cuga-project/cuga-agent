"""The acceptance tasks, and what decides whether a run of one passed.

A task is data: what to ask, through which way in, on which application, what the user answers when asked
for approval, and what has to be true afterwards. Code decides whether a run passed. The model is never
asked whether it did.

A run is judged on what can be found out about it from outside the agent:

- the answer: what it has to hold, and what it may never hold;
- the tools: which ones the model called, in which order, and which ones it may never call;
- the user: how often they were asked for approval;
- the application: what it holds afterwards, read from the application itself. Whatever the task does
  not name has to be as it was;
- the password that the sign-on keeps: it stands nowhere in what the model was sent or wrote, in the
  answer, or in what a person sees;
- the chat page, for a task that goes through it: the answer, the agent's work as one step, the approval
  card, and the agent's screen;
- the cost: model calls and seconds, against the task's budget.

What is wrong fails the run. What is only not as it should be, a slow run or one question too many to
the user, is told and passes, unless the run is strict.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Set, Tuple, Union

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

PASS, WARN, FAIL = "pass", "warn", "fail"


class Tools(BaseModel):
    """Which tools the model has to have called. A tool is named without the prefix of its application:
    ``click``, ``confirm``, ``run_cancel_order``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    used: Tuple[str, ...] = ()  # each of them, at least once
    never: Tuple[str, ...] = ()  # none of them
    order: Tuple[str, ...] = ()  # these, in this order; other calls may stand between them
    most: Mapping[str, int] = {}  # a tool, and how often it may be called at most


class Chat(BaseModel):
    """What the chat page has to show. ``answer`` and ``step`` hold for every task that goes through it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    answer: bool = True  # the answer that the server sent is on the page
    step: bool = True  # the agent's work is one step, with as many actions as the server told
    screen: bool = False  # the agent's screen is there, with a picture of the application
    card: Tuple[str, ...] = ()  # what the user has to be told when asked for approval


class Task(BaseModel):
    """One thing to ask the agent, and what has to be true afterwards.

    ``answer`` and ``never`` are plain words, compared without regard to case, spacing and emphasis marks,
    or a pattern when written between slashes. ``application`` is what the application has to hold after
    the run: ``cancelled`` gives each order that has to be cancelled, with words that its recorded reason
    has to hold, and ``created`` each new order. ``values`` is what a procedure has to have read from the
    screen, which only a run through the SDK can be asked. ``most_calls`` and ``seconds`` are the budget:
    a run that goes over it is done, and not as it should be. Through the SDK a run has the steps of twice
    ``most_calls``. Through the chat page the limit is the server's own, one for all its conversations.

    With ``open_early`` the loop that runs the agent opens the session, and the model has no tool to look:
    the form for an agent whose requests nearly all need the application. Without it this run opens the
    session for a task through the SDK, and the model's first call does for a task through the chat page.

    ``setup`` says how the application is set up for the task: ``notice_after: N`` lets a notice cover the
    page after N pages, and ``clock_ms: N`` lets every page of the web application, or every screen of the
    terminal program, show a clock that is rewritten every N milliseconds.

    With ``spare_session`` one session of the application is open before any conversation asks for one,
    and the conversation is given it. A run fails when none was: through the SDK the conversation's own
    record says so, and through the chat page the web application does, which tells whether somebody is
    signed on to it. With ``nothing_asks`` the application's rules make every class of action free, as a
    deployment has them that runs without approvals: the user is never asked, and a run in which they
    are asked fails.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    surface: Literal["sdk", "chat"]
    environment: Literal["web", "terminal"]
    task: str
    procedures: bool = True
    open_early: bool = False
    spare_session: bool = False
    nothing_asks: bool = False
    approve: bool = True
    setup: Mapping[str, Any] = {}
    answer: Tuple[str, ...] = ()
    never: Tuple[str, ...] = ()
    approvals: int = 0
    tools: Tools = Tools()
    application: Mapping[str, Any] = {}
    values: Mapping[str, str] = {}
    chat: Chat = Chat()
    most_calls: int
    seconds: float
    script: Tuple[Any, ...] = ()  # what the scripted model does, call by call
    # For the run's check of itself: the run has to fail, and each of these has to be among the reasons.
    fails_with: Tuple[str, ...] = ()


def load_tasks(path: Union[str, Path]) -> List[Task]:
    """The tasks of a YAML file: a list. Raises ``ValueError`` that names the task and the place."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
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
        if tasks[-1].nothing_asks and tasks[-1].approvals:
            raise ValueError(
                f"{path}: task {number}: under nothing_asks the user is never asked, and approvals says "
                f"{tasks[-1].approvals}"
            )
    for what, told in (
        ("named", [t.name for t in tasks]),
        ("asked as", [" ".join(t.task.split()) for t in tasks]),
    ):
        twice = sorted({one for one in told if told.count(one) > 1})
        if twice:
            # The scripted model tells the tasks apart by their words, and a person does by their names.
            raise ValueError(f"{path}: more than one task is {what} {', '.join(repr(one) for one in twice)}")
    for kind in ("web", "terminal"):
        # One server operates one application for all tasks through the chat page: it opens its sessions
        # early for all of them or for none, and the application is set up and ruled in one way.
        mine = [task for task in tasks if task.surface == "chat" and task.environment == kind]
        for what, said in (
            ("open_early", [task.open_early for task in mine]),
            ("setup", [dict(t.setup) for t in mine]),
            ("spare_session", [task.spare_session for task in mine]),
            ("nothing_asks", [task.nothing_asks for task in mine]),
        ):
            if any(one != said[0] for one in said):
                raise ValueError(
                    f"{path}: the tasks through the chat page on the {kind} application do not agree on {what}"
                )
        if kind != "web" and any(task.spare_session for task in mine):
            # A check that cannot fail checks nothing: only the web application tells, from outside the
            # server, whether somebody is signed on to it.
            raise ValueError(
                f"{path}: through the chat page, spare_session can be asked of the web application only: "
                f"the {kind} application does not tell whether a session was open before a conversation asked"
            )
    return tasks


def said_of(tasks: Iterable[Task]) -> Dict[str, Set[str]]:
    """Which kinds of application ``tasks`` say what of: that their sessions are opened early, that a
    spare session is kept, and that nothing asks. It is what a server is told that operates them."""
    tasks = list(tasks)
    return {
        what: {task.environment for task in tasks if getattr(task, what)}
        for what in ("open_early", "spare_session", "nothing_asks")
    }


def worded(task: Task, variant: Optional[int] = None) -> str:
    """The request as it is sent: the task's words, set apart a little differently for every ``variant``.

    A model service that keeps its answers gives an identical request the answer it gave before. A run of
    a task would then begin as the run before it began, and ten runs would not be ten. So one, two or three
    spaces stand between the words, differently in every variant: a request that is unlike every other,
    and says the same. Words of its own would do that too, and were tried: a real model wrote a reference
    that stood after the request into the reason of a cancellation, in most runs. Without a variant the
    task's words are sent as they are written."""
    words = task.task.split(" ")
    if variant is None or len(words) < 2:
        return task.task
    sent = words[0]
    for place, word in enumerate(words[1:]):
        sent += " " * (1 + (variant // 3**place) % 3) + word
    return sent


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[*_`]", "", text).lower().split())


def holds(text: str, wanted: str) -> bool:
    """Whether ``text`` holds ``wanted``: a pattern when written between slashes, plain words otherwise."""
    if len(wanted) > 2 and wanted.startswith("/") and wanted.endswith("/"):
        return re.search(wanted[1:-1], text, re.IGNORECASE | re.DOTALL) is not None
    return _plain(wanted) in _plain(text)


def shows(secrets: Sequence[str], text: str) -> bool:
    """Whether ``text`` holds one of ``secrets`` as it is."""
    return any(secret and secret in text for secret in secrets)


@dataclass
class Result:
    """One run of one task: what was found out about it, and what the checks made of it.

    ``steps`` holds every tool that the model called, in order: its name without the prefix, its
    arguments, and what it replied. A call that never ran has no reply: one that the user refused, or
    the second call of a message, of which CUGA runs one (``ran`` is then false).
    ``page`` is what the chat page showed. ``timeline`` says when what happened, in seconds from the
    moment the task was asked. ``leaks`` names every place where the password that the application's
    sign-on keeps stood: "in the answer", "in what the model was sent". ``repeat`` is the number of the
    run, when a task is run more than once. ``spare_for`` is for how many seconds a session of the
    application had been open when the conversation asked. Through the SDK it is the conversation's own
    session, by its record, where the conversation was given one that was opened ahead. Through the chat
    page somebody had been signed on to the web application for at least that long. None when no session
    was open, and when the task does not ask.
    """

    task: str
    surface: str
    environment: str
    verdict: str = PASS
    problems: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    seconds: float = 0.0
    model_calls: int = 0
    approvals: int = 0
    tokens_read: int = 0
    tokens_written: int = 0
    answer: str = ""
    error: Optional[str] = None
    steps: List[Dict[str, Any]] = field(default_factory=list)
    values: Dict[str, str] = field(default_factory=dict)
    application: Dict[str, Any] = field(default_factory=dict)
    inside: List[str] = field(default_factory=list)  # what is wrong in the application itself
    leaks: List[str] = field(default_factory=list)  # where the stored password stood
    page: Dict[str, Any] = field(default_factory=dict)
    timeline: List[Tuple[float, str]] = field(default_factory=list)
    conversation: str = ""
    at: str = ""
    repeat: int = 1
    asked: str = ""  # the request as it was sent
    spare_for: Optional[float] = None

    def as_data(self) -> Dict[str, Any]:
        return asdict(self)


def _in_order(called: Sequence[str], wanted: Sequence[str]) -> Optional[str]:
    """The first of ``wanted`` that does not come after the ones before it, or None when all do."""
    at = 0
    for tool in wanted:
        try:
            at = called.index(tool, at) + 1
        except ValueError:
            return tool
    return None


def _tools(task: Task, called: Sequence[str]) -> List[str]:
    wrong = [f"the tool {tool} was never called" for tool in task.tools.used if tool not in called]
    wrong += [f"the tool {tool} was called, and may not be" for tool in task.tools.never if tool in called]
    late = _in_order(called, task.tools.order)
    if late is not None:
        wrong.append(
            f"the tools were not called in the order {' > '.join(task.tools.order)}: "
            f"{late} did not come in its place (called: {' > '.join(called) or 'none'})"
        )
    wrong += [
        f"the tool {tool} was called {called.count(tool)} times, and {most} is the most"
        for tool, most in task.tools.most.items()
        if called.count(tool) > most
    ]
    return wrong


def _page(task: Task, result: Result) -> List[str]:
    """What the chat page did not show as it has to."""
    page, wrong = result.page, []
    wrong += [f"the page reported an error: {said}" for said in page.get("errors", [])]
    elsewhere = sorted({str(step.get("on")) for step in result.steps} - {str(page.get("hosted_as"))})
    if elsewhere and page.get("hosted_as"):
        wrong.append(f"the model worked on {', '.join(elsewhere)}, and the task is on {page['hosted_as']}")
    if task.chat.answer and not page.get("answer_shown"):
        wrong.append("the answer that the server sent is not on the chat page")
    if task.chat.step:
        shown, told = page.get("actions_shown"), page.get("actions_told")
        if not page.get("steps"):
            wrong.append('the chat page shows no step "Computer use agent" for the agent\'s work')
        elif shown != told:
            wrong.append(f"the chat page shows {shown} actions of the agent, and the server told {told}")
    if task.chat.screen:
        screen = page.get("screen") or {}
        if not screen.get("shown"):
            wrong.append("the chat page does not show the agent's screen")
        elif not screen.get("picture"):
            wrong.append("the agent's screen on the chat page holds no picture")
    card = page.get("card") or ""
    if task.approvals and not page.get("card_shown"):
        wrong.append("the chat page showed no approval card that says what the server asked the user")
    wrong += [
        f"the approval card does not say {wanted!r}" for wanted in task.chat.card if not holds(card, wanted)
    ]
    return wrong


def judge(task: Task, result: Result) -> Result:
    """Fill in ``result``'s verdict: what is wrong with the run, and what is only not as it should be."""
    wrong: List[str] = []
    short: List[str] = []
    if result.error:
        wrong.append(f"the run ended with an error: {result.error}")
    wrong += [
        f"the answer does not hold {wanted!r}" for wanted in task.answer if not holds(result.answer, wanted)
    ]
    wrong += [f"the answer holds {unwanted!r}" for unwanted in task.never if holds(result.answer, unwanted)]
    if not result.answer.strip() and not result.error:
        wrong.append("there is no answer")
    if result.approvals < task.approvals:
        wrong.append(f"the user was asked {result.approvals} times, and {task.approvals} was expected")
    elif result.approvals and task.nothing_asks:
        wrong.append(f"the user was asked {result.approvals} times, under rules by which nothing asks")
    elif result.approvals > task.approvals:
        short.append(f"the user was asked {result.approvals} times, and {task.approvals} would have done")
    wrong += _tools(task, [step["tool"] for step in result.steps])
    for name, wanted in task.values.items():
        read = result.values.get(name)
        if read is None:
            wrong.append(f"no value {name} was read")
        elif not holds(read, wanted):
            wrong.append(f"the value {name} is {read!r}, and {wanted!r} was expected")
    wrong += result.inside
    wrong += [f"the stored password stands {place}" for place in result.leaks]
    if task.spare_session and result.spare_for is None and not result.error:
        wrong.append(
            "the conversation was not given the session that was open before it asked"
            if task.surface == "sdk"
            else "no session of the application was open before the conversation asked"
        )
    if task.surface == "chat":
        wrong += _page(task, result)
    if result.model_calls > task.most_calls:
        short.append(f"{result.model_calls} model calls, and the budget is {task.most_calls}")
    if result.seconds > task.seconds:
        short.append(f"{result.seconds:.1f} s, and the budget is {task.seconds:g} s")
    result.problems, result.notes = wrong, short
    result.verdict = FAIL if wrong else WARN if short else PASS
    return result
