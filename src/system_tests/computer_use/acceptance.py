"""The acceptance tasks of the computer-use agent: seven tasks, asked from end to end, and judged by code.

    python -m system_tests.computer_use --model NAME --base-url-env VARIABLE --api-key-env VARIABLE
    python -m system_tests.computer_use --scripted         no model and no key: a scripted model service
    python -m system_tests.computer_use --self-check       runs that are wrong on purpose: each has to fail

Four tasks go through the SDK and two through a CUGA server and its chat page, all at the same time. A
run is judged on its answer, the tools the model called, how often the user was asked, what the
application itself holds afterwards, whether the password that the sign-on keeps stayed where it is, what
the chat page showed, and what it cost. The command ends with 0 when no run failed.

    --tasks a,b        only these tasks          --surface sdk|chat   only this way in
    --repeat N         every task N times, one round after another: how many of the runs pass
    --as-written       send the tasks' words as they are written, and not set apart differently every time
    --commit REF       the agent's code as that commit has it, and not as the working folder does
    --code FOLDER      the agent's code as that folder has it: the src of another checkout, or of a copy
    --strict           a task that is over its budget fails as well
    --window           show the browsers         --keep               keep the work folder and the server's log
    --out FOLDER       where the results go (default: results/ beside this file)
    --junit FILE       the results as a JUnit report, for a CI system
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import io
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from xml.sax.saxutils import escape, quoteattr

from system_tests.computer_use.scripted import Plan, ScriptedModel
from system_tests.computer_use.tasks import FAIL, PASS, WARN, Result, Task, judge, load_tasks, said_of, shows

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
PREFIX = {"web": "web", "terminal": "terminal"}  # of the tools that act on each kind of application
SAID = {PASS: "pass", WARN: "pass*", FAIL: "FAIL"}


def options(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m system_tests.computer_use",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--tasks-file", default=str(HERE / "tasks.yaml"), help="the tasks (default: tasks.yaml here)"
    )
    parser.add_argument("--tasks", default=None, help="names of the tasks to run, with commas (default: all)")
    parser.add_argument(
        "--surface", choices=["sdk", "chat"], default=None, help="only the tasks of this way in"
    )
    parser.add_argument(
        "--commit",
        default=None,
        metavar="REF",
        help="run the agent's code (src/cuga) as this commit has it, and not as the working folder does",
    )
    parser.add_argument(
        "--code",
        default=None,
        metavar="FOLDER",
        help="run the agent's code as this folder has it: the src folder of another checkout or of a copy "
        "that is being changed, which holds cuga/",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        metavar="N",
        help="run every task N times, one round after another, and tell how many of the runs passed",
    )
    parser.add_argument(
        "--as-written",
        action="store_true",
        help="send every task's words as they are written. Otherwise the spaces between them differ from "
        "request to request, so that a model service which keeps its answers cannot give one that it gave before",
    )
    parser.add_argument("--strict", action="store_true", help="a task that is over its budget fails as well")
    parser.add_argument("--window", action="store_true", help="show the browsers")
    parser.add_argument("--keep", action="store_true", help="keep the work folder and the server's log")
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds after which a task is given up")
    parser.add_argument("--out", default=str(HERE / "results"), help="the folder the results are kept in")
    parser.add_argument("--junit", default=None, metavar="FILE", help="write the results as a JUnit report")
    model = parser.add_argument_group("the model")
    model.add_argument(
        "--scripted", action="store_true", help="no model: a model service that follows the scripts"
    )
    model.add_argument(
        "--pace",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="with --scripted: every answer of the scripted model takes this long, as a real model's does",
    )
    model.add_argument(
        "--self-check",
        action="store_true",
        help="check the checks: run self_check.yaml with the scripted model, where every run has to fail",
    )
    model.add_argument(
        "--model", default=None, help="the name of a model at a service that speaks the OpenAI protocol"
    )
    model.add_argument(
        "--base-url-env", default=None, help="the variable that holds the address of that service"
    )
    model.add_argument("--api-key-env", default=None, help="the variable that holds its key")
    model.add_argument(
        "--env-file", default=None, help="a file to read those two variables from, and nothing else"
    )
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat needs a number of runs, 1 or more")
    if args.commit and args.code:
        parser.error("--commit and --code both say which code of the agent runs: give one of them")
    if args.self_check:
        if args.model:
            parser.error("--self-check runs with the scripted model")
        if args.repeat > 1:
            parser.error("--self-check runs every wrong run once")
        args.scripted, args.tasks_file = True, str(HERE / "self_check.yaml")
    if bool(args.model) == bool(args.scripted):
        parser.error("give a model: --scripted, or --model with --base-url-env and --api-key-env")
    if args.model and not (args.base_url_env and args.api_key_env):
        parser.error("--model needs --base-url-env and --api-key-env")
    return args


def prepare(work: Path) -> None:
    """Set this process up. CUGA reads its settings once, when it is imported, so this runs before that."""
    os.environ["DYNACONF_STORAGE__LOCAL_DB_PATH"] = str(work / "cuga.db")  # never your cuga.db
    os.environ["CUGA_DBS_DIR"] = str(work / "dbs")
    os.environ["DYNACONF_EVOLVE__ENABLED"] = "false"
    os.environ["DYNACONF_ADVANCED_FEATURES__CONTEXT_WINDOW_DISCOVERY"] = "false"
    os.environ.setdefault("LOGURU_LEVEL", "ERROR")  # CUGA's own log would bury what the run tells
    # The model is handed over as it is: CUGA needs no key of its own, and reads no .env file.
    os.environ["ENV_FILE"] = os.devnull
    os.environ["AGENT_SETTING_CONFIG"] = "settings.openai.toml"
    os.environ["OPENAI_API_KEY"] = "not-used"  # pragma: allowlist secret - a stand-in, never sent anywhere


def _git(*arguments: str) -> str:
    done = subprocess.run(["git", *arguments], cwd=REPO, capture_output=True, text=True, timeout=60)  # noqa: S603, S607
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git {arguments[0]} failed")
    return done.stdout.strip()


def _in_front(source: Path) -> None:
    """Let ``source`` be where this process and the server it starts find ``cuga`` first."""
    sys.path.insert(0, str(source))
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(source), os.environ.get("PYTHONPATH")]))


def code_under_test(commit: Optional[str], work: Path, folder: Optional[str] = None) -> str:
    """Say which code of the agent runs. With ``commit`` that commit's is put in front of the working
    folder's, and with ``folder`` the code that this folder holds, for this process and for the server it
    starts. Call it before CUGA is imported."""
    if folder is not None:
        source = Path(folder).resolve()
        if not (source / "cuga" / "__init__.py").is_file():
            raise SystemExit(f"--code {folder}: there is no cuga/ in that folder")
        _in_front(source)
        return f"the folder {source}"
    try:
        if commit is None:
            changed = len(_git("status", "--porcelain", "--", "src/cuga").splitlines())
            return f"the working folder, at {_git('rev-parse', '--short', 'HEAD')}" + (
                f" with {changed} changed files under src/cuga" if changed else ""
            )
        named = _git("rev-parse", "--short", commit)
    except (OSError, RuntimeError, subprocess.SubprocessError) as problem:
        if commit is None:
            return "the working folder"
        raise SystemExit(f"--commit {commit}: {problem}") from problem
    kept = work / "commit"
    kept.mkdir()
    packed = subprocess.run(["git", "archive", named, "src/cuga"], cwd=REPO, capture_output=True, timeout=120)  # noqa: S603, S607
    if packed.returncode != 0:
        raise SystemExit(f"--commit {commit}: {packed.stderr.decode(errors='replace').strip()}")
    with tarfile.open(fileobj=io.BytesIO(packed.stdout)) as archive:
        archive.extractall(kept, filter="data")
    _in_front(kept / "src")
    return f"commit {named}"


def named_in(path: Optional[str], *names: str) -> Dict[str, str]:
    """These variables as the environment holds them, or else as a file of NAME=VALUE lines does. No other
    line of the file is read."""
    found = {name: os.environ[name] for name in names if os.environ.get(name)}
    if path:
        with open(path, encoding="utf-8") as lines:
            for line in lines:
                name, given, value = line.strip().removeprefix("export ").partition("=")
                if given and name.strip() in names and name.strip() not in found:
                    found[name.strip()] = value.strip().strip("'\"")
    return found


def the_model(
    args: argparse.Namespace, tasks: Sequence[Task], found: Mapping[str, str]
) -> Tuple[Dict[str, str], Optional[ScriptedModel]]:
    """The model service to ask: its name, its address and its key. With ``--scripted`` it is started here.
    ``found`` holds the address and the key of a real model's service, by the names of their variables, as
    :func:`named_in` read them before this process was set up."""
    if args.scripted:
        missing = [task.name for task in tasks if not task.script]
        if missing:
            raise SystemExit(f"these tasks have no script for the scripted model: {', '.join(missing)}")
        from system_tests.computer_use import apps

        plans = [
            Plan(task.task, PREFIX[task.environment], task.script, known=dict(apps.CREDENTIALS))
            for task in tasks
        ]
        service = ScriptedModel(plans, pace=args.pace, forbidden=apps.SECRETS)
        return {"name": "scripted", "base": service.start(), "key": "not-a-key"}, service
    missing = [name for name in (args.base_url_env, args.api_key_env) if not found.get(name)]
    if missing:
        raise SystemExit(f"these variables are not set: {', '.join(missing)}")
    return {"name": args.model, "base": found[args.base_url_env], "key": found[args.api_key_env]}, None


def say(text: str = "") -> None:
    # CUGA leaves the process's output pointed elsewhere after two runs at the same time.
    sys.__stdout__.write(text + "\n")
    sys.__stdout__.flush()


async def run(
    args: argparse.Namespace, tasks: Sequence[Task], work: Path, out: Path, found: Mapping[str, str]
) -> Tuple[List[Result], Dict[str, Any]]:
    """Run the tasks, the two ways in at the same time, and all of them ``--repeat`` times. ``found`` is
    what :func:`the_model` is given. Returns the results in the order of the tasks and of their runs, and
    what was found out about the run as a whole."""
    began = time.perf_counter()
    facts: Dict[str, Any] = {"when": {}}

    def mark(what: str) -> None:
        facts["when"][what] = round(time.perf_counter() - began, 1)

    model, service = the_model(args, tasks, found)
    by_sdk = [task for task in tasks if task.surface == "sdk"]
    by_chat = [task for task in tasks if task.surface == "chat"]
    browser = server = None
    desks: Dict[str, Any] = {}
    results: List[Result] = []
    secrets: Sequence[str] = ()
    log = ""

    def told(result: Result) -> None:
        which = f" #{result.repeat}" if args.repeat > 1 else ""
        say(
            f"  {time.perf_counter() - began:5.1f} s  {SAID[result.verdict]:<5} {result.surface:<4} "
            f"{result.task}{which}: {result.model_calls} model calls, {result.seconds:.1f} s"
        )

    try:
        from system_tests.computer_use import apps, chat_lane

        secrets = apps.SECRETS
        browser, how = await apps.a_browser(headless=not args.window)
        mark("a browser is started")
        not_set_up: Optional[BaseException] = None
        if by_chat:
            try:
                # Both desks, whatever the tasks: the server is the same one for one task and for all of them.
                # Each as the tasks on it ask for it to be set up: the tasks of one desk agree on that.
                asked = {task.environment: task.setup for task in by_chat}
                desks = {
                    kind: apps.desk(kind, work / "terminal-chat.json", asked.get(kind))
                    for kind in ("web", "terminal")
                }
                start = {"headless": not args.window, **({"browser": how} if how else {})}
                server = chat_lane.Server(
                    work,
                    environments=apps.describe(work, desks, browser=start, **said_of(by_chat)),
                    model=model,
                    # A model call and the tool call after it are two steps. The limit is the server's own:
                    # one for all its conversations, and counted anew after an approval. So a reply has the
                    # steps of twice the largest budget, which for a task with a smaller budget is more
                    # than twice its own.
                    most_steps=max(2 * (2 * task.most_calls - 1) for task in by_chat),
                )
                server.start()  # it takes its seconds while this process gets ready for the other tasks
            except Exception as problem:  # noqa: BLE001 - told as the reason why the tasks of this way in failed
                # The agent's code may be that of a commit which does not know what a task asks for. The tasks
                # through the SDK are still run.
                not_set_up, server = problem, None

        async def through_the_sdk() -> List[Result]:
            if not by_sdk:
                return []
            from langchain_openai import ChatOpenAI

            from system_tests.computer_use import sdk_lane

            asked = ChatOpenAI(
                model=model["name"],
                base_url=model["base"],
                api_key=model["key"],
                temperature=0,
                timeout=120,
                max_retries=1,
            )
            try:
                return await sdk_lane.run(
                    by_sdk,
                    model=asked,
                    work=work,
                    browser=browser,
                    timeout=args.timeout,
                    told=told,
                    repeat=args.repeat,
                    unique=not args.as_written,
                )
            finally:
                mark("the tasks through the SDK are done")

        async def through_the_chat_page() -> List[Result]:
            if not by_chat:
                return []
            if not_set_up is not None:
                raise not_set_up
            facts["server_start_seconds"] = round(await server.ready(), 1)
            mark("the server answers")
            try:
                return await chat_lane.run(
                    by_chat,
                    server=server,
                    desks=desks,
                    browser=browser,
                    shots=out,
                    timeout=args.timeout,
                    told=told,
                    repeat=args.repeat,
                    unique=not args.as_written,
                )
            finally:
                mark("the tasks through the chat page are done")

        found = await asyncio.gather(through_the_sdk(), through_the_chat_page(), return_exceptions=True)
        for lane, mine, came in zip(("sdk", "chat"), (by_sdk, by_chat), found):
            if isinstance(came, BaseException):
                # The lane itself broke: every run of its tasks failed, and says why.
                why = f"{type(came).__name__}: {str(came).splitlines()[0] if str(came) else ''}"
                came = [
                    Result(
                        task=t.name,
                        surface=lane,
                        environment=t.environment,
                        verdict=FAIL,
                        problems=[why],
                        error=why,
                        repeat=number,
                    )
                    for number in range(1, args.repeat + 1)
                    for t in mine
                ]
            results += came
    finally:
        # The browser before the server: a browser whose server has just gone took ten seconds and more to
        # close, about every second time.
        if browser is not None:
            await browser.aclose()
            mark("the browser is closed")
        if server is not None:
            stopping = time.perf_counter()
            server.stop()
            facts["server_stop_seconds"] = round(time.perf_counter() - stopping, 1)
            mark("the server is stopped")
            log = _log(server.log)
            if (
                args.keep
                or len(results) < len(tasks) * args.repeat
                or any(r.verdict == FAIL for r in results)
            ):
                _keep_log(server.log, out / "server.log", hide=[model["base"], model["key"]])
        for desk in desks.values():
            desk.stop()
        if service is not None:
            service.stop()
            facts["scripted"] = {"unplanned": service.unplanned, "off_script": service.off_script}
            for task in by_chat:
                mine = [result for result in results if result.task == task.name]
                for result in mine:
                    # The server reports no tokens: the scripted service counted what it was sent.
                    if not result.tokens_read:
                        result.tokens_read = service.read.get(task.task, 0) // len(mine)
        told_later(results, tasks, secrets=secrets, log=log, sent=service.told if service else None)
    facts["seconds"] = round(time.perf_counter() - began, 1)
    facts["model"] = model["name"]
    facts["repeat"] = args.repeat
    return [result for _task, runs in by_task(results, tasks) for result in runs], facts


def told_later(
    results: Sequence[Result],
    tasks: Sequence[Task],
    *,
    secrets: Sequence[str],
    log: str = "",
    sent: Optional[Mapping[str, int]] = None,
) -> None:
    """Note what shows only when a run is over, in the runs through the chat page, and judge those again:
    the stored password in the server's ``log``, and in what the server sent its model. Nothing outside a
    server sees the second but the scripted model service, which counted for each task's words the
    requests that held it: ``sent``."""
    named = {task.name: task for task in tasks}
    for result in results:
        task = named.get(result.task)
        if task is None or result.surface != "chat":
            continue
        places = ["in the server's log"] if shows(secrets, log) else []
        places += ["in what the model was sent"] if (sent or {}).get(task.task) else []
        new = [place for place in places if place not in result.leaks]
        if new:
            result.leaks += new
            judge(task, result)


def by_task(results: Sequence[Result], tasks: Sequence[Task]) -> List[Tuple[Task, List[Result]]]:
    """The runs of each task, in the order of the tasks and of the runs."""
    return [
        (task, sorted((r for r in results if r.task == task.name), key=lambda r: r.repeat)) for task in tasks
    ]


def _log(log: Path) -> str:
    try:
        return log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _keep_log(log: Path, where: Path, *, hide: Sequence[str]) -> None:
    """The server's log, without the model service's address and key."""
    text = _log(log)
    if not text:
        return
    for secret in hide:
        if secret and len(secret) > 6:
            text = text.replace(secret, "<hidden>")
    where.write_text(text, encoding="utf-8")


def before(out: Path, model: str) -> Dict[str, Any]:
    """The newest run of this model that was kept, by task."""
    try:
        lines = (out / "history.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        try:
            kept = json.loads(line)
        except ValueError:
            continue
        if kept.get("model") == model:
            return kept.get("tasks", {})
    return {}


def _ending(results: Sequence[Result], facts: Mapping[str, Any]) -> List[str]:
    """What a table ends with: the rest of its last line, which is the cost of the run as a whole, and then
    where the seconds of the run went."""
    start = (
        f", of which the server's start {facts['server_start_seconds']} s"
        if "server_start_seconds" in facts
        else ""
    )
    unknown = " (those of the chat tasks are not known)" if any(not r.tokens_read for r in results) else ""
    lines = [
        f" | {facts['seconds']} s in all{start}"
        f" | {sum(result.model_calls for result in results)} model calls"
        f" | {sum(result.tokens_read for result in results):,} tokens read{unknown}"
        f" | model: {facts['model']}"
    ]
    when = facts.get("when") or {}
    if when:
        # Where the seconds of the run went: the moment each part was over, from the start of the run.
        lines.append("  " + " | ".join(f"{what} at {seconds} s" for what, seconds in when.items()))
    scripted = facts.get("scripted") or {}
    lines += [
        f"  the scripted model was asked what no script covers: {one}"
        for one in scripted.get("unplanned", [])
    ]
    lines += [f"  the scripted model left its script: {one}" for one in scripted.get("off_script", [])]
    return lines


def table(
    results: Sequence[Result], tasks: Sequence[Task], facts: Mapping[str, Any], last: Mapping[str, Any]
) -> str:
    """How the run went, task by task. A number in brackets is the one of the run before."""
    if any(result.repeat > 1 for result in results):
        return rates(results, tasks, facts, last)
    budget = {task.name: task for task in tasks}
    width = max([len(result.task) for result in results] + [4])

    def then(result: Result, what: str, form: str) -> str:
        was = (last.get(result.task) or {}).get(what)
        return f" ({was:{form}})" if was is not None else ""

    lines = [
        f"{'task':<{width}}  way   on        verdict  {'seconds':<14} {'model calls':<12} asked  tokens read"
    ]
    for result in results:
        task = budget[result.task]
        seconds = f"{result.seconds:.1f}{then(result, 'seconds', '.1f')} /{task.seconds:g}"
        calls = f"{result.model_calls}{then(result, 'model_calls', 'd')} /{task.most_calls}"
        tokens = f"{result.tokens_read:,}" if result.tokens_read else "-"
        lines.append(
            f"{result.task:<{width}}  {result.surface:<5} {result.environment:<9} {SAID[result.verdict]:<8} "
            f"{seconds:<14} {calls:<12} {result.approvals:<6} {tokens}"
        )
    for result in results:
        for kind, told in (("WRONG", result.problems), ("not as it should be", result.notes)):
            lines += [f"  {result.task}: {kind}: {one}" for one in told]
    counts = {verdict: sum(result.verdict == verdict for result in results) for verdict in (PASS, WARN, FAIL)}
    ending = _ending(results, facts)
    lines.append(
        f"\n{len(results)} tasks: {counts[PASS]} passed, {counts[WARN]} passed over budget, "
        f"{counts[FAIL]} failed{ending[0]}"
    )
    return "\n".join(lines + ending[1:])


def rates(
    results: Sequence[Result], tasks: Sequence[Task], facts: Mapping[str, Any], last: Mapping[str, Any]
) -> str:
    """How the runs went when every task was run more than once: how many of a task's runs passed, and how
    far they lie apart. A run that is over its budget counts as passed here, and is told below the table.
    A number in brackets is the one of the run before."""
    width = max([len(task.name) for task in tasks] + [4])
    lines = [
        f"{'task':<{width}}  way   on        {'passed':<18} {'seconds':<22} {'model calls':<13} tokens read"
    ]
    for task, runs in by_task(results, tasks):
        if not runs:
            continue
        was = last.get(task.name) or {}
        then = f" ({was['passed']} of {was['runs']})" if was.get("runs") else ""
        passed = f"{sum(run.verdict != FAIL for run in runs)} of {len(runs)}{then}"
        took = [run.seconds for run in runs]
        seconds = f"{statistics.median(took):.1f}, most {max(took):.1f} /{task.seconds:g}"
        asked = sorted(run.model_calls for run in runs)
        spread = str(asked[0]) if asked[0] == asked[-1] else f"{asked[0]} to {asked[-1]}"
        calls = f"{spread} /{task.most_calls}"
        read = [run.tokens_read for run in runs if run.tokens_read]
        tokens = f"{statistics.median_low(read):,}" if read else "-"
        lines.append(
            f"{task.name:<{width}}  {task.surface:<5} {task.environment:<9} {passed:<18} {seconds:<22} "
            f"{calls:<13} {tokens}"
        )
    for result in results:
        for kind, told in (("WRONG", result.problems), ("not as it should be", result.notes)):
            lines += [f"  {result.task} #{result.repeat}: {kind}: {one}" for one in told]
    counts = {verdict: sum(result.verdict == verdict for result in results) for verdict in (PASS, WARN, FAIL)}
    ending = _ending(results, facts)
    lines.append(
        f"\n{len(tasks)} tasks, {facts.get('repeat', 1)} runs of each, {len(results)} runs: {counts[PASS]} passed, "
        f"{counts[WARN]} passed over budget, {counts[FAIL]} failed{ending[0]}"
    )
    return "\n".join(lines + ending[1:])


def caught(results: Sequence[Result], tasks: Sequence[Task]) -> Tuple[str, bool]:
    """Whether every run that is wrong on purpose failed, and for the reasons that the run names."""
    lines: List[str] = []
    all_caught = True
    for task, result in zip(tasks, results):
        said = [*result.problems, *result.notes]
        missed = [wanted for wanted in task.fails_with if not any(wanted in one for one in said)]
        if result.verdict == PASS:
            missed = missed or ["it passed"]
        all_caught = all_caught and not missed
        lines.append(f"  {'caught' if not missed else 'MISSED':<7} {task.name}")
        lines += [f"          not said: {wanted}" for wanted in missed]
        lines += [f"          said: {one}" for one in said] if missed else []
    lines.append(
        "\nevery wrong run was caught" if all_caught else "\nA WRONG RUN WAS MISSED: a check does not hold"
    )
    return "\n".join(lines), all_caught


def _summed(runs: Sequence[Result]) -> Dict[str, Any]:
    """The runs of one task as the history keeps them: the worst verdict and the cost of the middle run, and
    with more runs than one how many of them passed."""
    verdicts = {run.verdict for run in runs}
    told: Dict[str, Any] = {
        "verdict": FAIL if FAIL in verdicts else WARN if WARN in verdicts else PASS,
        "seconds": round(statistics.median(run.seconds for run in runs), 2),
        "model_calls": statistics.median_low(run.model_calls for run in runs),
        "tokens_read": statistics.median_low(run.tokens_read for run in runs),
    }
    if len(runs) > 1:
        told.update(runs=len(runs), passed=sum(run.verdict != FAIL for run in runs))
    return told


def keep(results: Sequence[Result], facts: Mapping[str, Any], out: Path) -> Optional[Path]:
    """Keep the run: all of it in ``last.json``, and one line of it in ``history.jsonl``. A run in which a
    task failed is kept a second time in a folder of its own, with the pictures of its chats and the
    server's log, so that the next run does not write over what explains it. Returns that folder."""
    at = datetime.datetime.now().isoformat(timespec="seconds")
    whole = {"at": at, **facts, "results": [result.as_data() for result in results]}
    (out / "last.json").write_text(json.dumps(whole, indent=1, ensure_ascii=False), encoding="utf-8")
    grouped: Dict[str, List[Result]] = {}
    for result in results:
        grouped.setdefault(result.task, []).append(result)
    repeated = any(len(runs) > 1 for runs in grouped.values())
    failed: Optional[Path] = None
    if any(result.verdict == FAIL for result in results):
        failed = out / "failed" / at.replace(":", "-")
        failed.mkdir(parents=True, exist_ok=True)
        # Of many runs, the pictures of the ones that failed.
        shown = [result for result in results if result.verdict == FAIL] if repeated else results
        names = ["last.json", "server.log", *(str(r.page.get("picture") or "") for r in shown)]
        for name in names:
            if name and (out / name).is_file():
                shutil.copy2(out / name, failed / name)
    line = {
        "at": at,
        "model": facts.get("model"),
        "code": facts.get("code"),
        "seconds": facts.get("seconds"),
        **({"repeat": max(len(runs) for runs in grouped.values())} if repeated else {}),
        "tasks": {name: _summed(runs) for name, runs in grouped.items()},
    }
    with open(out / "history.jsonl", "a", encoding="utf-8") as history:
        history.write(json.dumps(line, ensure_ascii=False) + "\n")
    return failed


def junit(results: Sequence[Result], facts: Mapping[str, Any], strict: bool) -> str:
    """The results as a JUnit report: a test case for every run of every task."""
    failed = [r for r in results if r.verdict == FAIL or (strict and r.verdict == WARN)]
    repeated = any(result.repeat > 1 for result in results)
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<testsuite name="computer-use acceptance ({escape(str(facts.get("model")))})" tests="{len(results)}" '
        f'failures="{len(failed)}" time="{facts.get("seconds", 0)}">',
    ]
    for result in results:
        name = f"{result.task} (run {result.repeat})" if repeated else result.task
        lines.append(
            f"  <testcase classname={quoteattr('computer_use.' + result.surface)} name={quoteattr(name)} "
            f'time="{result.seconds}">'
        )
        if result in failed:
            why = "; ".join([*result.problems, *(result.notes if strict else [])])
            lines.append(f"    <failure message={quoteattr(why[:300])}>{escape(why)}</failure>")
        said = f"answer: {result.answer}\ntools: {' > '.join(step['tool'] for step in result.steps)}"
        lines.append(f"    <system-out>{escape(said)}</system-out>")
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def _stop(*_: Any) -> None:
    raise KeyboardInterrupt


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = options(argv)
    try:
        tasks = load_tasks(args.tasks_file)
    except (OSError, ValueError) as problem:
        raise SystemExit(str(problem)) from problem
    wanted = [name.strip() for name in args.tasks.split(",")] if args.tasks else [task.name for task in tasks]
    unknown = sorted(set(wanted) - {task.name for task in tasks})
    if unknown:
        raise SystemExit(f"there is no task named {', '.join(unknown)}")
    tasks = [task for task in tasks if task.name in wanted and args.surface in (None, task.surface)]
    if not tasks:
        raise SystemExit("no task is left to run")
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "server.log").unlink(missing_ok=True)  # the log of an earlier run that failed
    # The address and the key of a real model's service are read before this process is set up: prepare()
    # puts a stand-in into OPENAI_API_KEY, and the key may be kept under that very name.
    found = named_in(args.env_file, args.base_url_env, args.api_key_env) if args.model else {}
    work = Path(tempfile.mkdtemp(prefix="cuga-computer-use-acceptance-"))
    # A terminal that is closed, or a plain kill: the server and the browsers are stopped as well.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop)
    prepare(work)
    code = code_under_test(args.commit, work, args.code)
    model = "scripted" if args.scripted else args.model
    last = before(out, model)
    what = "runs that are wrong on purpose" if args.self_check else "tasks"
    times = f", {args.repeat} runs of each" if args.repeat > 1 else ""
    say(f"computer-use acceptance: {len(tasks)} {what}{times}, model {model}")
    say(f"the agent's code: {code}")
    try:
        results, facts = asyncio.run(run(args, tasks, work, out, found))
        facts["code"] = code
    except KeyboardInterrupt:
        say("stopped")
        return 130
    finally:
        if args.keep:
            say(f"the work folder is kept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    say()
    if args.self_check:
        told, all_caught = caught(results, tasks)
        say(
            f"the check of the checks: {len(tasks)} runs that are wrong on purpose, {facts['seconds']} s\n{told}"
        )
        whole = {**facts, "results": [result.as_data() for result in results]}
        (out / "self_check.json").write_text(
            json.dumps(whole, indent=1, ensure_ascii=False), encoding="utf-8"
        )
        return 0 if all_caught else 1
    say(table(results, tasks, facts, last))
    failed = keep(results, facts, out)
    if args.junit:
        Path(args.junit).write_text(junit(results, facts, args.strict), encoding="utf-8")
    say(
        f"\nkept in {out}: last.json (every answer, tool call and time), history.jsonl, and a picture of each chat"
    )
    if failed is not None:
        say(f"a task failed: this run is also kept in {failed}, with the server's log")
    bad = [r for r in results if r.verdict == FAIL or (args.strict and r.verdict == WARN)]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
