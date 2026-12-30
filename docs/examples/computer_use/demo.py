"""The demo itself. ``main.py`` sets the process up and then runs ``run``.

What is real here: the ``CugaAgent`` and its loop, the tools and the instructions
it gets from ``ComputerUse``, the stop for approval, the browser or the
terminal, and the application. The model is real when one is given. Without
one, a stand-in takes its place on the order desks that this example brings,
so that the demo runs with no key.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import re
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, TextIO, Tuple

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cuga.backend.computer_use import Observation, files
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.terminal import SignIn as TerminalSignIn
from cuga.backend.computer_use.terminal import TerminalEnvironment
from cuga.backend.computer_use.testing import order_desk_profile, order_desk_terminal, web_desk_profile
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.picture_stand_in import PictureStandIn, Seen
from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen
from cuga.backend.computer_use.testing.web_desk import WebOrderDesk
from cuga.backend.computer_use.web import Chromium, SignIn, WebEnvironment
from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse, ActionType
from cuga.backend.hooks import AgentHooks

ORDER, REASON = "1182", "the customer asked"
TASK = f"Cancel order {ORDER} because {REASON}."
THREAD = "demo"
CREDENTIALS = {"user": "clerk", "password": "open-sesame"}  # pragma: allowlist secret
WIDTH = 86  # of what is told, so that it fits a terminal beside a browser window

# What the stand-in does when it takes every step itself: an action, and the element it is aimed at.
WEB_STEPS: List[tuple] = [
    ("click", "link", "Find an order"),
    ("type", "field", "Order number", ORDER),
    ("click", "button", "Find"),
    ("click", "link", "Cancel this order"),
    ("type", "field", "Reason", REASON),
    ("type", "field", "Confirm", "YES"),
    ("click", "button", "Cancel the order"),
]
TEXT_STEPS: List[tuple] = [
    ("type", "field", "Option", "2"),
    ("press", "enter"),
    ("type", "field", "Order number", ORDER),
    ("press", "enter"),
    ("type", "field", "Command", "C"),
    ("press", "enter"),
    ("type", "field", "Reason", REASON),
    ("type", "field", "Confirm", "YES"),
    ("press", "enter"),
]


class CannotRun(RuntimeError):
    """The demo cannot run as it was asked to: no browser, no model for a task of your own, files that are wrong."""


# ── Telling the run ──────────────────────────────────────────────────────────


class Show:
    """Tells the run in the terminal, and counts what happened."""

    def __init__(self, pause: float, terminal: Optional[TextIO] = None) -> None:
        self.pause = pause
        self.begin()
        # What is printed while a tool runs is taken as the tool's output, so the terminal is kept from the start.
        self._terminal = terminal or sys.stdout

    def begin(self) -> None:
        """A task begins: what is counted is counted for this task."""
        self.model_calls = self.actions = self.approvals = 0
        self.waited = 0.0  # seconds that the person took to answer
        self.paused = 0.0  # seconds that the demo waited after actions, so that a person can follow

    def say(self, text: str = "") -> None:
        print(text, file=self._terminal, flush=True)

    def wrapped(self, label: str, text: Any) -> None:
        # An address or a path stays in one piece.
        whole = {"break_on_hyphens": False, "break_long_words": False}
        lines = textwrap.wrap(" ".join(str(text).split()), WIDTH - len(label) - 1, **whole) or [""]
        self.say(f"{label} {lines[0]}")
        for line in lines[1:]:
            self.say(" " * (len(label) + 1) + line)

    def reply(self, text: Any) -> None:
        self.wrapped("      reply:", _cut(" ".join(str(text).split()), 170))

    async def action(self, what: str, moved: str = "", picture: str = "") -> None:
        self.say(f"      · {_cut(what, 60):<46} {'→ ' + moved if moved else ''}".rstrip())
        if picture:
            self.say(textwrap.indent(picture, "          "))
        await asyncio.sleep(self.pause)
        self.paused += self.pause

    async def ask(self, summary: str, picture: str, yes: bool) -> bool:
        self.approvals += 1
        if picture:
            self.say(textwrap.indent(picture, "          "))
        self.say()
        title = "  ┌─ The agent has stopped. It needs your approval "
        self.say(title + "─" * (WIDTH - len(title)))
        for line in textwrap.wrap(summary, WIDTH - 4, break_on_hyphens=False):
            self.say(f"  │ {line}")
        self.say("  └" + "─" * (WIDTH - 3))
        if yes:
            self.say("  Approved (--yes).")
            return True
        started = time.perf_counter()
        try:
            answer = await asyncio.to_thread(input, "\a  Approve? [y/N] ")
        except EOFError:
            answer = ""
        self.waited += time.perf_counter() - started
        approved = answer.strip().lower() in ("y", "yes")
        self.say("  Approved." if approved else "  Not approved.")
        return approved


class Narrator(AgentHooks):
    """Says what the model chose on each call, and what the tool said back."""

    def __init__(self, show: Show) -> None:
        self._show = show
        self.told_already: Optional[str] = None  # a call that was told when the run stopped before it

    def before_llm_call(self, thread_id: Optional[str]) -> Any:
        self._show.model_calls += 1
        return None

    def call(self, tool: str, args: Any) -> None:
        given = ", ".join(f"{name}={_cut(value)!r}" for name, value in dict(args or {}).items())
        self._show.say(f"\n[model call {self._show.model_calls}] {tool}({given})")

    def before_tool_call(self, tool: str, args: Any) -> Any:
        if tool != self.told_already:
            self.call(tool, args)
        self.told_already = None
        return None

    def after_tool_call(self, tool: str, args: Any, result: Any) -> Any:
        self._show.reply(result)
        return None


class Tokens(BaseCallbackHandler):
    """Adds up the tokens that the model service reports. The stand-in reports none."""

    def __init__(self) -> None:
        self.read = self.written = 0

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        with contextlib.suppress(AttributeError, IndexError, TypeError):
            used = response.generations[0][0].message.usage_metadata or {}
            self.read += used.get("input_tokens", 0)
            self.written += used.get("output_tokens", 0)


def _cut(value: Any, limit: int = 48) -> Any:
    return value[:limit] + "…" if isinstance(value, str) and len(value) > limit else value


def _count(number: int, thing: str) -> str:
    return f"{number} {thing}{'' if number == 1 else 's'}"


def told(action: Any, before: Observation) -> str:
    """One action in words. ``masked`` names a stored secret and never gives its value."""
    given = action.masked()["args"]
    element = before.element(str(given.get("element", "")))
    target = f'{element.role} "{element.name}"' if element else "an element"
    if action.name == "type":
        text = given.get("text")
        typed = f"the stored secret {text['secret']}" if isinstance(text, dict) else f'"{text}"'
        return f"type {typed} into {target}"
    if action.name == "press":
        return f"press {given.get('key')}"
    if action.name == "choose":
        return f'choose "{given.get("option")}" in {target}'
    if action.name == "back":
        return "go back"
    return f"{action.name} {target}"


class Watched:
    """Any environment, with every action that reaches the application told, and followed by a pause so that
    a person can keep up. It changes nothing in what the agent does. ``drawn`` draws the application in
    characters where there is no window to look at."""

    def __init__(self, inner: Any, show: Show, drawn: Optional[Callable[[Any], str]] = None) -> None:
        self._inner, self._show, self._drawn = inner, show, drawn

    def __getattr__(self, name: str) -> Any:
        # Also what an environment gives a model that reads pictures: its picture, and what is at a point.
        return getattr(self._inner, name)

    def drawing(self) -> str:
        return self._drawn(self._inner) if self._drawn else ""

    async def open(self) -> Observation:
        seen = await self._inner.open()
        await self._show.action("open a session", seen.title, self.drawing())
        return seen

    async def act(self, action: Any, *, expected_version: int) -> Observation:
        before = await self._inner.observe()
        after = await self._inner.act(action, expected_version=expected_version)
        self._show.actions += 1
        moved = after.title if after.title != before.title else ""
        await self._show.action(told(action, before), moved, "" if action.name == "type" else self.drawing())
        return after


def framed(lines: List[str], width: int = 62) -> str:
    edge = "─" * (width + 2)
    return "\n".join([f"┌{edge}┐", *(f"│ {line[:width]:<{width}} │" for line in lines), f"└{edge}┘"])


def drawn(screen: Any) -> str:
    """A screen of the text application, drawn in a frame."""
    rows = [screen.title.ljust(62 - len(screen.code)) + screen.code, ""]
    rows += [f"  {key}  {label}" for key, label in (*screen.options, *screen.rows)]
    rows += [f"  {line}" for line in screen.lines]
    for item in screen.fields:
        value = "*" * len(item.value) if item.hidden else item.value
        rows.append(f"  {item.name + ':':<14}{value}{'_' if item.editable else ''}")
    return framed([*rows, "", f"  {screen.message}"])


def as_on_a_terminal(environment: Any) -> str:
    """What the terminal shows, down to its last line that holds something."""
    lines = environment.lines()
    last = max((n for n, line in enumerate(lines) if line.strip()), default=0)
    return framed(lines[: last + 1], width=72)


# ── The stand-in for the model ───────────────────────────────────────────────

Step = Callable[[str, str], Any]


class StandIn(BaseChatModel):
    """Stands in for the model. It follows a fixed plan and calls no model service.

    It is given what a model is given, and it reads the ids of the elements from the screen in its prompt,
    so everything below it is what runs with a real model. When a reply is not what its plan expects, it
    stops and says so.
    """

    plan: List[Any]

    @property
    def _llm_type(self) -> str:
        return "stand-in"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self.bind()  # the plan names the tools itself

    def _generate(self, messages: List[Any], stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
        shown = str(messages[-1].content)  # the screens are the last message of every call, after the history
        screen = shown[shown.rfind("## The application") :]
        replies = [m.content for m in messages if isinstance(m, ToolMessage)]
        last = replies[-1] if len(messages) > 1 and isinstance(messages[-2], ToolMessage) else ""
        try:
            chosen = self.plan[len(replies)](screen, last)
        except (AttributeError, IndexError, KeyError):
            chosen = f"I stop here: my plan did not expect this. The last reply was: {last or '(none)'}"
        if isinstance(chosen, str):
            said = AIMessage(content=chosen)
        else:
            name, arguments = chosen
            call = {"name": name, "args": arguments, "id": f"call_{len(replies) + 1}", "type": "tool_call"}
            said = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=said)])


def plan_for(way: str, prefix: str, steps: List[tuple], dismiss: tuple) -> List[Step]:
    """What the stand-in does, call by call."""

    def acting(step: tuple) -> Step:
        def choose(screen: str, last: str) -> Tuple[str, dict]:
            action, *rest = step
            if action == "press":
                return f"{prefix}_press", {"key": rest[0]}
            role, name, *text = rest
            found = re.search(rf'\[(e\d+)\] {role} "{re.escape(name)}"', screen).group(1)
            return f"{prefix}_{action}", {"element": found, **({"text": text[0]} if text else {})}

        return choose

    def run_the_procedure(screen: str, last: str) -> Tuple[str, dict]:
        return f"{prefix}_run_cancel_order", {"order": ORDER, "reason": REASON}

    def go_on(screen: str, last: str) -> Tuple[str, dict]:
        return f"{prefix}_continue", {}

    def confirm(screen: str, last: str) -> Tuple[str, dict]:
        asked = dict(line.split(": ", 1) for line in last.splitlines() if ": " in line)
        return f"{prefix}_confirm", {"request": asked["request"], "summary": asked["summary"]}

    def answer(screen: str, last: str) -> str:
        values = re.search(r"Values: (.+?)\. State:", last)
        if values:
            return f"Order {ORDER} is cancelled. The procedure read: {values.group(1)}."
        return "Done. The application says: " + re.search(r"^- (.+)$", screen, re.M).group(1)

    if way in ("steps", "pictures"):
        return [*(acting(step) for step in steps), confirm, answer]
    if way == "procedure":
        return [run_the_procedure, confirm, answer]
    return [run_the_procedure, acting(dismiss), confirm, go_on, confirm, answer]


# ── What the agent operates ──────────────────────────────────────────────────


async def _nothing() -> None:
    return None


@dataclass
class Stage:
    """One application with the agent's adapter on it, and what the demo needs around them."""

    use: ComputerUse
    where: str
    close: Callable[[], Awaitable[None]] = _nothing
    plan: Optional[List[Step]] = None  # what the stand-in does: only the order desks of this example have one
    model: Any = None  # a stand-in of the stage's own, where the way needs a model of another kind
    picture: Callable[[], str] = lambda: ""  # the application now, where there is no window to look at
    checked: Callable[[str], List[str]] = lambda thread: []  # what the application itself holds after a task
    cancellations: Callable[[], Optional[List[Tuple[str, str]]]] = lambda: None
    folder: Optional[Path] = None  # where a drafted procedure is written


def _procedures(data: Any, way: str) -> List[Any]:
    known = (data.CANCEL_ORDER, data.ORDER_STATUS, data.NEW_ORDER)
    return [] if way in ("steps", "pictures") else [data.procedure(one) for one in known]


def by_pictures(steps: List[tuple]) -> List[Any]:
    """What a stand-in for a model that reads pictures does for the same steps. Such a model names no
    element: it clicks where the element is, and what it types goes into the field it clicked last."""
    script: List[Any] = []
    for action, role, name, *text in steps:
        script.append(("click", role, name))
        script += [("type", text[0])] if action == "type" else []
    script.append(lambda picture: ("say", "Done. The application says: " + picture.observation.messages[0]))
    return script


def _only_a_browser(args: Any) -> None:
    if args.way == "pictures":
        raise CannotRun("only a browser gives pictures of its screen: --way pictures goes with the web desk")


def _cancelled(made: List[Tuple[str, str]], source: str) -> str:
    told_apart = [f'order {number}, reason "{reason}"' for number, reason in made]
    return f"{source} {_count(len(made), 'cancellation')}{': ' + '; '.join(told_apart) if made else ''}."


def _checked(app: Any, args: Any) -> Callable[[str], List[str]]:
    """What the application itself holds after a task. The line about the order is for the task of this demo."""

    def lines(thread: str) -> List[str]:
        about = (
            []
            if args.task
            else [f"Checked in the application itself: order {ORDER} is {app.orders[ORDER].status}."]
        )
        return [*about, _cancelled(app.cancellations, "Checked in the application itself: it recorded")]

    return lines


async def a_browser(headless: bool) -> Tuple[Chromium, Dict[str, Any]]:
    """Playwright's own Chromium, or else the Chrome that is installed on this machine. Returns the browser
    and how it was started."""
    problem = ""
    for launch in ({}, {"channel": "chrome"}):
        browser = Chromium(headless=headless, **launch)
        try:
            await (await browser.new_context()).close()
            return browser, launch
        except Exception as exc:  # noqa: BLE001 - the next browser is tried, and the last reason is told
            problem = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            await browser.aclose()
    raise CannotRun(f"no browser could be started ({problem}). Run once: uv run playwright install chromium")


async def desk_on_the_web(args: Any, show: Show) -> Stage:
    app = WebOrderDesk(notice_after_pages=4 if args.way == "surprise" else None)
    app.start()
    try:
        browser, _how = await a_browser(args.headless)
    except BaseException:
        app.stop()
        raise

    def session() -> Any:
        sign_in = SignIn(sign_out="Sign off")
        made = WebEnvironment(
            browser, app.address + "/", credentials=CREDENTIALS.__getitem__, sign_in=sign_in
        )
        return Watched(made, show)

    async def close() -> None:
        await browser.aclose()
        app.stop()

    data = web_desk_profile
    # With pictures, the environment is set for a model that reads them: that is the whole setting. The
    # stand-in for such a model cannot read a picture, so it is told where each element is in it.
    seen = Seen()
    pictures = (
        {"picture_model": "fara", "picture_scale": getattr(args, "picture_scale", 1.0), "wrap": seen.wrap}
        if args.way == "pictures"
        else {}
    )
    use = ComputerUse(
        environment=session, profile=data.profile(), procedures=_procedures(data, args.way), **pictures
    )
    window = "a browser with no window" if args.headless else "a browser window"
    return Stage(
        use,
        f"a web order desk at {app.address}, in {window}",
        close,
        plan_for(args.way, use.prefix, WEB_STEPS, ("click", "button", "Continue")),
        model=PictureStandIn(by_pictures(WEB_STEPS), seen) if pictures else None,
        checked=_checked(app, args),
        cancellations=lambda: list(app.cancellations),
    )


async def desk_on_text_screens(args: Any, show: Show) -> Stage:
    _only_a_browser(args)
    app = OrderDesk(notice_after_keys=3 if args.way == "surprise" else None)

    def session() -> Any:
        made = InMemoryTextScreen(app, credentials=CREDENTIALS.__getitem__)
        return Watched(made, show, lambda _environment: drawn(app.screen()))

    data = order_desk_profile
    use = ComputerUse(environment=session, profile=data.profile(), procedures=_procedures(data, args.way))
    return Stage(
        use,
        "an order desk on text screens, in this process",
        plan=plan_for(args.way, use.prefix, TEXT_STEPS, ("press", "enter")),
        picture=lambda: drawn(app.screen()),
        checked=_checked(app, args),
        cancellations=lambda: list(app.cancellations),
    )


async def desk_on_a_terminal(args: Any, show: Show) -> Stage:
    """The same desk as a program of its own, on a terminal of its own. Only characters pass between it and
    the agent, so what it changed is read from the record that the program keeps."""
    _only_a_browser(args)
    if sys.platform == "win32":
        raise CannotRun("this system has no pseudo-terminals: use --screen text")
    kept = Path(tempfile.mkdtemp(prefix="order-desk-")) / "changes.json"
    command = [sys.executable, "-m", order_desk_terminal.__name__, "--record", str(kept)]
    if args.way == "surprise":
        command += ["--notice-after-keys", "3"]
    made: List[Any] = []

    def session() -> Any:
        environment = TerminalEnvironment(
            command,
            layout=order_desk_terminal.LAYOUT,
            credentials=CREDENTIALS.__getitem__,
            sign_in=TerminalSignIn(),
            # The desk is a module of this project, and a program is not given the variables of the process
            # that starts it: where this process finds the project through a variable, the desk needs it.
            variables=["PYTHONPATH"],
        )
        made.append(environment)
        return Watched(environment, show, as_on_a_terminal)

    def cancellations() -> List[Tuple[str, str]]:
        changes = json.loads(kept.read_text()) if kept.exists() else {"cancellations": []}
        return [(number, reason) for number, reason in changes["cancellations"]]

    def now() -> str:
        opened = [environment for environment in made if environment.was_opened]
        return as_on_a_terminal(opened[-1]) if opened else ""

    data = order_desk_profile
    profile = data.profile().model_copy(update={"kind": "terminal"})
    use = ComputerUse(environment=session, profile=profile, procedures=_procedures(data, args.way))
    return Stage(
        use,
        "an order desk that runs as a program on a terminal of its own",
        plan=plan_for(args.way, use.prefix, TEXT_STEPS, ("press", "enter")),
        picture=now,
        checked=lambda thread: [_cancelled(cancellations(), "Read from the program's own record: it made")],
        cancellations=cancellations,
    )


async def a_site_of_your_own(args: Any, show: Show) -> Stage:
    """An application that is described in files: its address, its profile and its procedures."""
    folder = files.folder_of(args.site)
    if folder is None:
        raise CannotRun(
            f"there is no folder {args.site}, and no environment of that name under .cuga/environments"
        )
    problems = files.check(folder)
    if problems:
        raise CannotRun("the files cannot be used:\n" + "\n".join(f"  {problem}" for problem in problems))
    loaded = files.load(folder)
    settings: Dict[str, Any] = {}
    picture = None
    if loaded.site.kind == "web":
        browser, how = await a_browser(args.headless)
        await browser.aclose()
        settings = {"headless": args.headless, **({"browser": how} if how else {})}
        if args.headless and args.pause is None:
            show.pause = 0.0  # there is no window to follow
    elif loaded.site.kind == "terminal":
        picture = as_on_a_terminal
    made: List[Any] = []

    def watched(environment: Any) -> Any:
        made.append(environment)
        return Watched(environment, show, picture)

    use = ComputerUse.from_folder(
        folder,
        credentials=files.from_environment_variables(),
        settings=settings,
        wrap=watched,
        **({"procedures": []} if args.way == "steps" else {}),
    )

    def checked(thread: str) -> List[str]:
        view = use.stepper.view(use.key(thread))
        return [f'The application now shows "{view[0].title}", at {view[0].address}.'] if view else []

    def now() -> str:
        opened = [environment for environment in made if getattr(environment, "was_opened", False)]
        return picture(opened[-1]) if picture and opened else ""

    with contextlib.suppress(ValueError):
        folder = folder.resolve().relative_to(Path.cwd())  # shorter to read; the files are found either way
    where = f"{loaded.name}, a {loaded.site.kind} application described in {folder}"
    return Stage(use, where, picture=now, checked=checked, folder=folder)


# ── The run ──────────────────────────────────────────────────────────────────


@dataclass
class Outcome:
    answer: str
    error: Optional[str]
    cancellations: Optional[
        List[Tuple[str, str]]
    ]  # what the application recorded, where the demo can look into it
    model_calls: int
    actions: int
    approvals: int


def approval(approved: bool) -> ActionResponse:
    return ActionResponse(
        action_id="tool_approval",
        response_type=ActionType.CONFIRMATION,
        confirmed=approved,
        timestamp=datetime.datetime.now().isoformat(),
    )


async def run(args: Any, model: Any = None, terminal: Optional[TextIO] = None) -> Outcome:
    """Run the task, or the tasks one after another in one process. ``model`` is for a caller that brings a
    model of its own, and ``terminal`` for one that wants what is told somewhere else than on the screen."""
    watched = bool(args.site) or args.screen != "web" or not args.headless
    show = Show(args.pause if args.pause is not None else (0.8 if watched else 0.0), terminal)
    builders = {"web": desk_on_the_web, "text": desk_on_text_screens, "terminal": desk_on_a_terminal}
    stage = await (a_site_of_your_own if args.site else builders[args.screen])(args, show)
    use, agent = stage.use, None
    try:
        stand_in = model is None and not args.real_model
        if stand_in and (stage.plan is None or args.task):
            raise CannotRun("the stand-in knows one task, on this example's own order desks: give a model")
        if stand_in:
            model = stage.model or StandIn(plan=stage.plan)
        narrator, tokens = Narrator(show), Tokens()
        agent = await use.create_agent(
            hooks=[narrator],
            callbacks=[tokens],
            filesystem_sync=False,
            **({"model": model} if model is not None else {}),
        )

        show.wrapped("Application ", stage.where)
        show.wrapped(
            "Model       ",
            "a stand-in for a model that reads pictures: it follows a fixed plan in the words of Fara, and "
            "clicks at positions in a picture of the page. No model service is called."
            if stand_in and stage.model is not None
            else "a stand-in that follows a fixed plan. No model service is called."
            if stand_in
            else "the model that CUGA is configured with"
            if args.real_model
            else getattr(model, "model_name", None) or "the one the caller brought",
        )
        show.wrapped("Procedures  ", ", ".join(use.runner.procedures) or "none: the model takes every step")
        began = getattr(args, "began", None)
        if began is not None:
            show.wrapped("Start-up    ", f"{time.perf_counter() - began:.1f} s, once for this process")

        async def one(task: str, thread: str) -> Outcome:
            """One task, in a conversation of its own."""
            show.begin()
            read_before, written_before = tokens.read, tokens.written
            show.say()
            show.wrapped("Task:", task)
            config = {"configurable": {"thread_id": thread}}

            def limit(*, goes_on: bool = False) -> Dict[str, Any]:
                # The demo's limit is in model calls, for the whole task. CUGA's is in steps, and it counts
                # anew each time a run starts or goes on: a model call is a step, and so is the tool call
                # after it. What comes at a step over the limit is thrown away, an answer too. So each time
                # the run is handed what is left, and the last model call that is left is the last step
                # within the limit. A run that goes on after an approval has counted two steps before its
                # next model call: the approval, and the tool call that waited for it. A reply that
                # takes no action is one step alone, so a run with such replies makes more calls than
                # the limit names: it is a limit of steps, and CUGA has no other.
                left = args.most_calls - show.model_calls
                return {"configurable": {"cuga_lite_max_steps": max(1, 2 * left - 1 + (2 if goes_on else 0))}}

            stopped = None
            started = time.perf_counter()
            # The task needs the application, so its session is opened now: the first prompt then holds the
            # screen, and the model's first call is an action. Otherwise that call would only open the session.
            await use.open(thread)
            result = await agent.invoke(task, thread_id=thread, config=limit())
            while (await agent.graph.aget_state(config)).next == ("WaitForResponse",):
                if show.model_calls >= args.most_calls:
                    stopped = f"the run was not done after {args.most_calls} model calls, which is its limit"
                    break
                # The model has called the confirm tool, and CUGA stopped the run before that tool ran.
                request = use.pending(thread)
                if request:
                    narrator.call(use.confirm_tool, {"request": request.id})
                    narrator.told_already = use.confirm_tool
                    show.say("      CUGA stops the run here, before this tool runs.")
                asked = request.summary if request else result.answer
                approved = await show.ask(asked, stage.picture(), args.yes)
                result = await agent.invoke(
                    None, thread_id=thread, config=limit(goes_on=True), action_response=approval(approved)
                )
                if not approved:
                    # CUGA ends a run that the user refused, and calls no tool. The host passes the refusal
                    # on, so that it is on record.
                    await use.deny(thread, by="the user at the terminal")
            # What the agent took: not the time a person took to answer, and not the demo's own pauses.
            seconds = time.perf_counter() - started - show.waited - show.paused
            error = result.error or stopped

            show.say()
            show.wrapped("Answer:", result.answer)
            if error:
                show.wrapped("Error:", error)
            show.say()
            for line in stage.checked(thread):
                show.wrapped(line.split(" ", 1)[0], line.split(" ", 1)[1])
            read = use.values(thread)
            if read:
                show.wrapped("Read by code:", ", ".join(f"{name}={value}" for name, value in read.items()))
            took_in, took_out = tokens.read - read_before, tokens.written - written_before
            show.say(
                f"{_count(show.model_calls, 'model call')} · {_count(show.actions, 'action')} on the application "
                f"· {_count(show.approvals, 'approval')} asked · {seconds:.1f} s"
                + (
                    f" (and {show.paused:.1f} s that the demo paused for you to follow)"
                    if show.paused
                    else ""
                )
                + (f" · tokens read {took_in:,}, written {took_out:,}" if took_in else "")
            )
            if args.draft:
                _draft(args, stage, show, thread)
            return Outcome(
                answer=result.answer,
                error=error,
                cancellations=stage.cancellations(),
                model_calls=show.model_calls,
                actions=show.actions,
                approvals=show.approvals,
            )

        # The agent, the browser and everything that was loaded stay for the next task: only the first one
        # pays for the start. Every task is a conversation of its own, with a session of its own.
        tasks = list(args.task or [TASK])
        can_ask = not stand_in and not args.yes and sys.stdin.isatty()
        window = (bool(args.site) or args.screen == "web") and not args.headless
        done: List[Outcome] = []
        while tasks:
            thread = f"{THREAD}-{len(done) + 1}"
            done.append(await one(tasks.pop(0), thread))
            if not tasks and can_ask:
                with contextlib.suppress(EOFError):
                    more = await asyncio.to_thread(
                        input, "\nAnother task for the same agent (Enter to end): "
                    )
                    tasks += [more.strip()] if more.strip() else []
            elif not tasks and window and not args.yes:
                with contextlib.suppress(EOFError):
                    await asyncio.to_thread(input, "\nPress Enter to close the session. ")
            await use.close(thread)
        last = done[-1]
        last.error = next((outcome.error for outcome in done if outcome.error), None)
        return last
    finally:
        await use.aclose()
        if agent is not None:
            await agent.aclose()
        await stage.close()


def _draft(args: Any, stage: Stage, show: Show, thread: str) -> None:
    """Write a procedure from what the model did in this run, for a person to read before it is used."""
    parameters = dict(pair.split("=", 1) for pair in args.parameter or [])
    draft = stage.use.draft(thread, name=args.draft, parameters=parameters)
    show.say()
    if not draft.procedure["steps"]:
        show.say("Nothing to draft: the model took no action of its own in this run.")
        return
    folder = stage.folder or Path(tempfile.mkdtemp(prefix="drafted-"))
    written = files.write_draft(draft, folder)
    show.wrapped("Drafted:", f"{_count(len(draft.procedure['steps']), 'step')}, written to {written}")
    for note in draft.notes:
        show.wrapped("  note:", note)
