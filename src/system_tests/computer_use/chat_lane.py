"""The tasks that go through the chat page: a CUGA server that operates the two desks, and its own chat page
in a browser, used as a person uses it.

The server is a process of its own, started once for all tasks. A task opens the chat page, types the
request, and answers the approval card with its button. What the run did is read from what the server
sent to the page, what the page showed is read from the page, and what was changed is read from the
application itself.

Tasks on the two desks run at the same time, as two conversations of one server. Tasks on the same desk
run one after another: the web desk has one sign-on for everybody.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import random
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from system_tests.computer_use import apps
from system_tests.computer_use.tasks import Result, Task, judge, shows, worded

_KEPT = 600  # characters of a tool's reply that are kept with a run
_ISSUED = "Tool calls issued, preparing to execute"  # what the server says of a model call that chose tools
_APPROVE, _REFUSE = "Approve & Execute", "Cancel"  # the two buttons of the approval card


# Below the numbers that a system hands out by itself, to a socket that asks for any port and to one that
# connects: from 32768 on one system, from 49152 on another.
_PORTS = (20000, 30000)


def free_port() -> int:
    """A port for a server that takes it seconds from now, when it has loaded: free now, and none that the
    system hands out by itself. Such a number was handed out again in those seconds, once: the web desk of
    another task got the number of the server, answered where the server was asked, and the server could
    not start. Two runs at the same moment may still choose one number: once in ten thousand."""
    numbers = random.SystemRandom()
    for _ in range(100):
        port = numbers.randrange(*_PORTS)
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as problem:
                refused = f"{port}: {problem}"  # somebody holds it
                continue
            return port
    raise RuntimeError(f"no port from {_PORTS[0]} to {_PORTS[1]} could be had: {refused}")


class Server:
    """A CUGA server of the run's own: its own port, folder, database and log. It hosts the environments
    that the folders under ``work`` describe, and asks the model service it is given."""

    def __init__(
        self, work: Path, *, environments: Sequence[str], model: Mapping[str, str], most_steps: int
    ) -> None:
        self.work, self.port = work, free_port()
        self.address = f"http://127.0.0.1:{self.port}"
        self.log = work / "server.log"
        self._environment = {
            **os.environ,
            "ENV_FILE": os.devnull,  # the server reads no .env file: the model is given here
            "AGENT_SETTING_CONFIG": "settings.openai.toml",
            "MODEL_NAME": model["name"],
            "OPENAI_BASE_URL": model["base"],
            "OPENAI_API_KEY": model["key"],
            "DYNACONF_COMPUTER_USE__ENVIRONMENTS": "@json " + json.dumps(list(environments)),
            "DYNACONF_STORAGE__LOCAL_DB_PATH": str(work / "server.db"),  # a database of its own
            "DYNACONF_EVOLVE__ENABLED": "false",
            "DYNACONF_ADVANCED_FEATURES__REGISTRY": "false",  # no tool registry: the agent has the two desks
            # Asking the model service how much a model can read holds the first request up for two seconds.
            "DYNACONF_ADVANCED_FEATURES__CONTEXT_WINDOW_DISCOVERY": "false",
            "DYNACONF_ADVANCED_FEATURES__CUGA_LITE_MAX_STEPS": str(most_steps),
            "DYNACONF_SERVER_PORTS__DEMO": str(self.port),
            # A CUGA server opens its manage page in the browser each time it starts: every run left a tab.
            "CUGA_TEST_ENV": "true",
            **{stored: apps.CREDENTIALS[name] for name, stored in apps.STORED_AS.items()},
            # CUGA's own log names the model service's address at the levels below a warning.
            "LOGURU_LEVEL": "WARNING",
        }
        self._process: Optional[subprocess.Popen] = None
        self.began = 0.0

    def start(self) -> None:
        self.began = time.perf_counter()
        out = open(self.log, "w", encoding="utf-8")  # noqa: SIM115 - open while the server runs
        self._process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "cuga.backend.server.main:app", "--host", "127.0.0.1"]
            + ["--port", str(self.port)],
            cwd=self.work,  # the server finds the folders under .cuga/environments of where it starts
            env=self._environment,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # a group of its own: its browsers are stopped with it
        )

    def _answers(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.address}/api/ui/config", timeout=2) as reply:
                return reply.status == 200
        except OSError:
            return False

    async def ready(self, within: float = 120.0) -> float:
        """Wait until the server answers. Returns how long its start took. Raises when it does not come up."""
        while not await asyncio.to_thread(self._answers):
            if self._process is None or self._process.poll() is not None:
                raise RuntimeError(f"the server stopped while it started. Its log: {self.log}")
            if time.perf_counter() - self.began > within:
                raise RuntimeError(f"the server did not answer within {within:g} s. Its log: {self.log}")
            await asyncio.sleep(0.2)
        return time.perf_counter() - self.began

    def kept(self, conversation: str) -> List[Dict[str, Any]]:
        """Every event of a conversation as the server kept it, each with the time it was sent."""
        address = f"{self.address}/api/conversation-stream-events/{conversation}"
        with urllib.request.urlopen(address, timeout=10) as reply:
            return json.loads(reply.read()).get("events", [])

    def stop(self) -> None:
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGINT)  # the server closes its sessions as it shuts down
            process.wait(timeout=8)
        except (subprocess.TimeoutExpired, ProcessLookupError, PermissionError):
            pass
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait(timeout=10)


def events_of(text: str) -> List[Tuple[str, str]]:
    """The events of a stream as the server sent them: the name of each, and what it carries."""
    events: List[Tuple[str, str]] = []
    name: Optional[str] = None
    data: List[str] = []
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data.append(line[6:])
        elif line.startswith("data:"):
            data.append(line[5:])
        elif not line and name is not None:
            events.append((name, "\n".join(data)))
            name, data = None, []
    if name is not None:
        events.append((name, "\n".join(data)))
    return events


def _told(data: str) -> Dict[str, Any]:
    try:
        found = json.loads(data)
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def read(events: Sequence[Tuple[str, str]]) -> Dict[str, Any]:
    """What a conversation's events say of its run: the tools that the model called and what they replied,
    the model calls, how often the user was asked, the answer, and the conversation's id."""
    steps: List[Dict[str, Any]] = []
    calls = asked = replied = 0
    answer: Optional[str] = None
    conversation, environments = "", set()
    for name, data in events:
        if name == "thread_created":
            conversation = data.strip()
        elif name == "CodeAgent":
            told = _told(data)
            if told.get("summary") == _ISSUED:
                calls += 1
            for action in told.get("actions") or []:
                environments.add(told.get("environment"))
                on = told.get("environment")
                if "said" in action:
                    replied += 1
                    waiting = [
                        step for step in steps if step["tool"] == action["action"] and "reply" not in step
                    ]
                    if not waiting:  # a reply whose call was not told: it is kept all the same
                        steps.append({"tool": action["action"], "args": {}, "on": on})
                        waiting = [steps[-1]]
                    waiting[0]["reply"] = str(action["said"])[:_KEPT]
                else:
                    steps.append({"tool": action["action"], "args": dict(action.get("args") or {}), "on": on})
        elif name == "CodeAgent_Reasoning":
            calls += 1  # a model call that chose no tool: it wrote text
        elif name == "SuggestHumanActions" and _told(data).get("action_id") == "tool_approval":
            asked += 1
        elif name == "Answer":
            told = _told(data)
            answer = str(told["data"]) if "data" in told else data
    return {
        "steps": steps,
        "model_calls": calls,
        "approvals": asked,
        "answer": answer,
        "conversation": conversation,
        "actions_told": replied,
        "environments": sorted(one for one in environments if one),
    }


def probe(answer: str) -> str:
    """A stretch of an answer that reads the same on the page as in what the server sent: its longest run
    of words with no mark of emphasis, list or table in it."""
    runs = [" ".join(run.split()) for run in re.split(r"[*_`#|>\[\]()~\n❌✅]+|(?:^|\s)[-•]\s", answer)]
    return max(runs, key=len, default="")[:80].strip()


async def _card(page: Any, answered: int, asked: str, within: float = 20.0) -> Tuple[Any, bool]:
    """The button of the approval card that has come up, and whether the page shows what the server asked
    the user: ``asked``. ``answered`` cards are on the page already. The card's words stand in another part
    of the page than its buttons, so they are looked for on the page as a whole."""
    approve = page.get_by_role("button", name=_APPROVE)
    until = time.perf_counter() + within
    while await approve.count() <= answered:
        if time.perf_counter() > until:
            return None, False
        await asyncio.sleep(0.05)
    told = False
    wanted = probe(asked)
    if wanted:
        try:
            await page.get_by_text(wanted, exact=False).last.wait_for(state="visible", timeout=5000)
            told = True
        except Exception:  # noqa: BLE001 - not there is what is recorded
            told = False
    return approve.nth(answered), told


async def _shown(page: Any, environment: str) -> Dict[str, Any]:
    """What the page shows of the agent's work when the run is over: the steps, and the agent's screen."""
    for _ in range(4):  # the steps of every answer, opened
        closed = page.get_by_role("button", name=re.compile(r"^Show (details|reasoning)"))
        if not await closed.count():
            break
        try:
            await closed.first.click(timeout=2000)
        except Exception:  # noqa: BLE001 - a button that went away opened its steps by itself
            break
    titles = page.get_by_text(re.compile(r"^Computer use agent · "))
    steps = [" ".join((await titles.nth(at).inner_text()).split()) for at in range(await titles.count())]
    counted = [re.search(rf"· {re.escape(environment)} · (\d+) actions?$", title) for title in steps]
    screen: Dict[str, Any] = {"shown": False}
    view = page.get_by_label("The agent's screen")
    if await view.count():
        screen = {"shown": True, "says": " ".join((await view.first.inner_text()).split())}
        picture = view.first.locator("img")
        if await picture.count():
            size = await picture.first.evaluate("img => [img.naturalWidth, img.naturalHeight]")
            screen["picture"] = size if size and size[0] > 0 and size[1] > 0 else None
    return {
        "steps": steps,
        "actions_shown": sum(int(found.group(1)) for found in counted if found),
        "screen": screen,
    }


async def _one(
    task: Task,
    server: Server,
    browser: Any,
    desk: Any,
    expected: Mapping[str, Any],
    shots: Path,
    number: int = 1,
    picture: Optional[str] = None,
    variant: Optional[int] = None,
    open_since: Optional[float] = None,
) -> Result:
    """Ask ``task`` in the chat page of a new conversation, answer its approval cards, and read what came.
    ``number`` is the number of the run, and ``picture`` the name of the file its page is kept in. With
    a ``variant`` the request is worded as no other is. ``open_since`` is when somebody was seen signed on
    to the application before anybody asked, by ``time.perf_counter``."""
    picture = picture or f"chat-{task.name}.png"
    asked_as = worded(task, variant)
    context = await browser.new_context()
    page = await context.new_page()
    await page.set_viewport_size({"width": 1440, "height": 1000})  # wide enough for the agent's screen
    errors: List[str] = []
    page.on("pageerror", lambda problem: errors.append(str(problem)[:300]))
    streams: List[Any] = []
    page.on("response", lambda reply: streams.append(reply) if reply.url.endswith("/stream") else None)
    events: List[Tuple[str, str]] = []
    sent: List[str] = []  # every reply of the server as it came, for what may never stand in one
    leaks: List[str] = []
    timeline: List[Tuple[float, str]] = []
    error: Optional[str] = None
    cards: List[str] = []  # what the server asked the user, card by card
    card_told = True  # every card on the page said what the server asked
    most = 2 * task.most_calls
    opening = 0.0
    started = time.perf_counter()
    spare_for = open_for(desk, open_since, started)

    def at(what: str) -> None:
        timeline.append((round(time.perf_counter() - started, 2), what))

    async def next_stream(number: int, within: float) -> Optional[List[Tuple[str, str]]]:
        until = time.perf_counter() + within
        while len(streams) < number:
            if time.perf_counter() > until:
                return None
            await asyncio.sleep(0.05)
        reply = streams[number - 1]
        text = await reply.text()  # comes when the server has ended the stream
        sent.append(text)
        if reply.status != 200:
            raise RuntimeError(f"the server answered {reply.status}: {text[:200]}")
        return events_of(text)

    try:
        await page.goto(f"{server.address}/chat", wait_until="domcontentloaded")
        box = page.get_by_role("textbox").first
        await box.wait_for(state="visible", timeout=30000)
        await box.fill(asked_as)
        opening = round(time.perf_counter() - started, 2)
        started = time.perf_counter()
        await box.press("Enter")
        at("the request is sent")
        turn = 0  # the replies of the server so far: one to the request, and one to every answered card
        while True:
            turn += 1
            new = await next_stream(turn, within=120)
            if new is None:
                error = "the chat page sent nothing to the server"
                break
            events += new
            at(f"the server ended its reply {turn}")
            asks = [_told(d) for n, d in new if n == "SuggestHumanActions"]
            asks = [one for one in asks if one.get("action_id") == "tool_approval"]
            if not asks:
                break
            if read(events)["model_calls"] >= most:
                error = f"not done after {most} model calls"
                break
            asked = str(asks[-1].get("description") or "")
            button, told_on_page = await _card(page, len(cards), asked)
            cards.append(asked)
            if button is None:
                error = "the server asked for approval, and the chat page showed no approval card"
                break
            card_told = card_told and told_on_page
            at("the approval card is shown")
            if task.approve:
                await button.click()
            else:
                await page.get_by_role("button", name=_REFUSE, exact=True).nth(len(cards) - 1).click()
            at(f"the card is answered with {'yes' if task.approve else 'no'}")
    except Exception as problem:  # noqa: BLE001 - a run that breaks is a run that failed, and the others go on
        error = f"{type(problem).__name__}: {str(problem).splitlines()[0] if str(problem) else ''}"
    except asyncio.CancelledError:
        # A run that is given up for its time is cancelled while it waits here, and never comes to where its
        # page is closed below. Left open, the page keeps its line to the server until the browser ends.
        # Nothing gives this closing up, so it has a time of its own.
        try:
            await asyncio.wait_for(context.close(), timeout=10)
        except Exception:  # noqa: BLE001, S110 - a page that cannot be closed is left to the browser's end
            pass
        raise
    found = read(events)
    answer = found["answer"] or ""
    if shows(apps.SECRETS, answer):
        leaks.append("in the answer")
    if any(shows(apps.SECRETS, text) for text in sent):
        leaks.append("in what the server sent to the page")
    page_shows: Dict[str, Any] = {
        "errors": errors,
        "card": " | ".join(cards),
        "card_shown": bool(cards) and card_told and error is None,
        "actions_told": found["actions_told"],
        "hosted_as": apps.HOSTED[task.environment],
    }
    try:
        wanted = probe(answer)
        line = page.get_by_text(wanted, exact=False).last if wanted else None
        if line is not None:
            try:
                await line.wait_for(state="visible", timeout=5000)
                page_shows["answer_shown"] = True
            except Exception:  # noqa: BLE001 - not there is what is recorded
                page_shows["answer_shown"] = False
        at("the answer is on the page" if page_shows.get("answer_shown") else "the answer is not on the page")
        seconds = time.perf_counter() - started
        # From here on the run reads the page: its own seconds, which no budget of the task counts.
        reading = time.perf_counter()
        took: Dict[str, float] = {"opening the page": opening}
        page_shows.update(await _shown(page, apps.HOSTED[task.environment]))
        for secret in apps.SECRETS:
            if "on the chat page" not in leaks and await page.get_by_text(secret).count():
                leaks.append("on the chat page")
        took["steps and screen"] = round(time.perf_counter() - reading, 2)
        if page_shows.get("answer_shown"):
            # The picture shows how the conversation ended.
            await line.scroll_into_view_if_needed(timeout=2000)
        await page.screenshot(path=str(shots / picture))
        page_shows["picture"] = picture
        took["picture"] = round(time.perf_counter() - reading - took["steps and screen"], 2)
        page_shows["reading_took"] = took
    except Exception as problem:  # noqa: BLE001 - what the page could not be asked is told as an error of the page
        seconds = time.perf_counter() - started
        errors.append(
            f"the page could not be read: {type(problem).__name__}: {str(problem).splitlines()[0][:200]}"
        )
    finally:
        closing = time.perf_counter()
        await context.close()
        page_shows.setdefault("reading_took", {})["closing the page"] = round(
            time.perf_counter() - closing, 2
        )
    if found["conversation"]:
        asking = time.perf_counter()
        try:
            kept = await asyncio.to_thread(server.kept, found["conversation"])
            timeline = _times(kept) or timeline
            if shows(apps.SECRETS, json.dumps(kept, ensure_ascii=False)):
                leaks.append("in what the server kept of the conversation")
        except Exception:  # noqa: BLE001, S110 - the times seen from the page stand in for the server's
            pass
        page_shows["reading_took"]["the server's times"] = round(time.perf_counter() - asking, 2)
    if answer == "" and error is None:
        error = "the server sent no answer"
    return judge(
        task,
        Result(
            task=task.name,
            surface=task.surface,
            environment=task.environment,
            seconds=round(seconds, 2),
            model_calls=found["model_calls"],
            approvals=found["approvals"],
            answer=answer,
            error=error,
            steps=found["steps"],
            application=desk.held(),
            inside=apps.wrong_inside(expected, desk),
            leaks=leaks,
            page=page_shows,
            timeline=timeline,
            conversation=found["conversation"],
            at=datetime.datetime.now().isoformat(timespec="seconds"),
            repeat=number,
            asked=asked_as,
            spare_for=spare_for,
        ),
    )


def _times(kept: Sequence[Mapping[str, Any]]) -> List[Tuple[float, str]]:
    """When what happened in a conversation, by the server's own clock, in seconds from the request."""
    timeline: List[Tuple[float, str]] = []
    began: Optional[datetime.datetime] = None
    calls = 0
    for event in kept:
        try:
            when = datetime.datetime.fromisoformat(str(event.get("timestamp")))
        except ValueError:
            continue
        began = began or when
        name, told = event.get("event_name"), {}
        text = str(event.get("event_data") or "")
        if "data: " in text:  # kept as it was sent
            text = "\n".join(line[6:] for line in text.splitlines() if line.startswith("data: "))
        told = _told(text)
        what: Optional[str] = None
        if name == "UserMessage":
            what = "the request arrives"
        elif name == "CodeAgent" and told.get("summary") == _ISSUED:
            calls += 1
            named = ", ".join(a.get("action", "?") for a in told.get("actions") or []) or "a tool"
            what = f"model call {calls} chose {named}"
        elif name == "CodeAgent" and any("said" in a for a in told.get("actions") or []):
            what = ", ".join(a.get("action", "?") for a in told["actions"]) + " replied"
        elif name == "CodeAgent_Reasoning":
            calls += 1
            what = f"model call {calls} wrote text"
        elif name == "SuggestHumanActions":
            what = "the user is asked"
        elif name == "WaitForResponse":
            what = "the user's answer arrives"
        elif name == "Answer":
            what = "the answer"
        if what:
            timeline.append((round((when - began).total_seconds(), 2), what))
    return timeline


async def signed_on(desks: Mapping[str, Any], within: float = 10.0) -> Dict[str, float]:
    """When somebody was seen signed on to each of ``desks``, by ``time.perf_counter``. A server that keeps
    a spare session of an application signs on to it as it starts, before anybody asks. This waits for
    that, ``within`` seconds at most: the first conversation then finds the session open, as one does that
    comes later. A desk that nobody signed on to is left out."""
    seen: Dict[str, float] = {}
    until = time.perf_counter() + within
    while True:
        seen.update(
            {
                kind: time.perf_counter()
                for kind, desk in desks.items()
                if kind not in seen and desk.signed_on()
            }
        )
        if len(seen) == len(desks) or time.perf_counter() >= until:
            return seen
        await asyncio.sleep(0.05)


def open_for(desk: Any, since: Optional[float], now: float) -> Optional[float]:
    """For at least how many seconds somebody had been signed on to ``desk`` at ``now``, when they were
    seen signed on at ``since``. None when nobody was seen then, and when nobody is signed on any more."""
    return round(now - since, 1) if since is not None and desk.signed_on() else None


def _so_far(before: Mapping[str, Any], more: Mapping[str, Any]) -> Dict[str, Any]:
    """What a desk has to hold after one more task on it."""
    return {
        "cancelled": {**(before.get("cancelled") or {}), **(more.get("cancelled") or {})},
        "created": [*(before.get("created") or []), *(more.get("created") or [])],
    }


async def run(
    tasks: Sequence[Task],
    *,
    server: Server,
    desks: Mapping[str, Any],
    browser: Any,
    shots: Path,
    timeout: float,
    told: Callable[[Result], None] = lambda result: None,
    repeat: int = 1,
    unique: bool = True,
) -> List[Result]:
    """Run ``tasks`` through the chat page of ``server``, and all of them ``repeat`` times, one round after
    another. ``desks`` are the applications it operates, by kind. ``browser`` is the one the chat page is
    opened in. ``told`` is called with every result. With ``unique`` every request is worded a little
    differently, so that no model service answers it from what it kept."""
    first = random.SystemRandom().randrange(3**12)  # no round of this run words a request as another does

    async def on_one_desk(kind: str, mine: Sequence[Task], number: int) -> List[Result]:
        results: List[Result] = []
        expected: Dict[str, Any] = {}
        for task in mine:
            desk = desks[kind]
            if kind == "terminal":
                # Every conversation starts the program anew: what it changed is what this task changed.
                desk.fresh()
                expected = dict(task.application)
            else:
                expected = _so_far(expected, task.application)
            picture = f"chat-{task.name}.png" if repeat == 1 else f"chat-{task.name}-{number}.png"
            try:
                result = await asyncio.wait_for(
                    _one(
                        task,
                        server,
                        browser,
                        desk,
                        expected,
                        shots,
                        number,
                        picture,
                        first + number if unique else None,
                        open_since.get(kind),
                    ),
                    timeout,
                )
            except asyncio.TimeoutError:
                result = judge(
                    task,
                    Result(
                        task=task.name,
                        surface=task.surface,
                        environment=task.environment,
                        seconds=timeout,
                        error=f"not done after {timeout:g} s",
                        application=desk.held(),
                        inside=apps.wrong_inside(expected, desk),
                        repeat=number,
                    ),
                )
            told(result)
            results.append(result)
        return results

    kinds = sorted({task.environment for task in tasks})
    # Where a spare session is kept, the server has reached the application before the first request.
    open_since = await signed_on(
        {task.environment: desks[task.environment] for task in tasks if task.spare_session}
    )
    every: List[Result] = []
    for number in range(1, repeat + 1):
        if number > 1:
            for desk in desks.values():
                desk.fresh()  # the same tasks again: each desk as it was at the start
        by_kind = await asyncio.gather(
            *(on_one_desk(kind, [t for t in tasks if t.environment == kind], number) for kind in kinds)
        )
        done = {result.task: result for results in by_kind for result in results}
        every += [done[task.name] for task in tasks]
    return every
