"""Measure the agent on a set of tasks, with a real model. Code decides whether a run succeeded.

    python evaluate.py --screen text --real-model               the order desk's own tasks, on text screens
    python evaluate.py --screen web --runs 3 --real-model       the same tasks in a browser, three runs each
    python evaluate.py --site FOLDER --real-model               the tasks in FOLDER/tasks.yaml, on that application

The order desk is looked into after every run: what it cancelled, what it created. An application
of your own is judged by what the agent answered, how often it asked you, and where it ended.
One agent serves all runs, and every run is a conversation of its own on a fresh application.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from main import prepare, the_model


def options(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--screen", choices=["web", "text", "terminal"], default="text", help="which order desk"
    )
    parser.add_argument("--site", default=None, help="an application of your own: its folder, or its name")
    parser.add_argument(
        "--tasks-file", default=None, help="the tasks, when they are not in FOLDER/tasks.yaml"
    )
    parser.add_argument("--tasks", default=None, help="names of the tasks to run, with commas (default: all)")
    parser.add_argument("--runs", type=int, default=1, help="how often each task is run (default: 1)")
    parser.add_argument("--window", action="store_true", help="web: show the browser window")
    parser.add_argument("--out", default=None, help="a file to add the runs to, one line of JSON each")
    parser.add_argument(
        "--report",
        nargs="+",
        default=None,
        metavar="FILE",
        help="run nothing: tell the runs that were kept in these files as one table",
    )
    model = parser.add_argument_group("the model")
    model.add_argument("--real-model", action="store_true", help="the model that CUGA is configured with")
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
    if args.report:
        return args
    if args.runs < 1:
        # With no run of any task nothing fails, and the command would end as one whose tasks were all done.
        parser.error("--runs needs a number of 1 or more")
    if bool(args.model) == bool(args.real_model):
        parser.error("give a model: --real-model, or --model with --base-url-env and --api-key-env")
    if args.model and not (args.base_url_env and args.api_key_env):
        parser.error("--model needs --base-url-env and --api-key-env")
    return args


async def desk_benches(args: argparse.Namespace, model: Any, close: List[Any]) -> Dict[bool, Any]:
    """The order desk with an agent on it, once with its procedures offered and once without. Every run
    starts from a desk that nobody has touched."""
    import demo
    from cuga.backend.computer_use.adapter import ComputerUse
    from cuga.backend.computer_use.evaluation import Bench, Task
    from cuga.backend.computer_use.terminal import SignIn as TerminalSignIn
    from cuga.backend.computer_use.terminal import TerminalEnvironment
    from cuga.backend.computer_use.testing import order_desk_profile, order_desk_terminal, web_desk_profile
    from cuga.backend.computer_use.testing.order_desk import OrderDesk
    from cuga.backend.computer_use.testing.order_desk_tasks import held, what_is_wrong
    from cuga.backend.computer_use.testing.text_screen import InMemoryTextScreen
    from cuga.backend.computer_use.testing.web_desk import WebOrderDesk
    from cuga.backend.computer_use.web import SignIn, WebEnvironment

    now: Dict[str, Any] = {}  # the desk of the run that is going on
    secret = demo.CREDENTIALS.__getitem__
    data = web_desk_profile if args.screen == "web" else order_desk_profile
    profile = data.profile()

    if args.screen == "text":

        def before(task: Any) -> None:
            now["app"] = OrderDesk(**task.setup)

        def session() -> Any:
            return InMemoryTextScreen(now["app"], credentials=secret)

        def holds() -> Dict[str, Any]:
            return held(now["app"])

    elif args.screen == "web":
        browser, _how = await demo.a_browser(headless=not args.window)
        close.append(browser.aclose)

        def before(task: Any) -> None:
            if "app" in now:
                now["app"].stop()
            keys = task.setup.get("notice_after_keys")
            # A page of the web desk is what a key is on the text screens: the sign-on is one more of them.
            now["app"] = WebOrderDesk(notice_after_pages=keys + 1 if keys else None)
            now["app"].start()

        def session() -> Any:
            return WebEnvironment(
                browser, now["app"].address + "/", credentials=secret, sign_in=SignIn(sign_out="Sign off")
            )

        def holds() -> Dict[str, Any]:
            return held(now["app"])

        close.append(lambda: _stopped(now))
    else:
        kept = Path(tempfile.mkdtemp(prefix="order-desk-")) / "changes.json"
        profile = profile.model_copy(update={"kind": "terminal"})

        def before(task: Any) -> None:
            kept.unlink(missing_ok=True)
            keys = task.setup.get("notice_after_keys")
            now["command"] = [sys.executable, "-m", order_desk_terminal.__name__, "--record", str(kept)]
            now["command"] += ["--notice-after-keys", str(keys)] if keys else []

        def session() -> Any:
            return TerminalEnvironment(
                now["command"],
                layout=order_desk_terminal.LAYOUT,
                credentials=secret,
                sign_in=TerminalSignIn(),
                # The desk is a module of this project: it finds the project as this process does.
                variables=["PYTHONPATH"],
            )

        def holds() -> Dict[str, Any]:
            # The program is a process of its own: what it holds is what it wrote down.
            return json.loads(kept.read_text()) if kept.exists() else held(OrderDesk())

    # The adapter asks an environment what it can do when it is made, so a first desk is there from the start.
    before(Task(name="a desk as it starts", task="none"))
    benches: Dict[bool, Any] = {}
    for offered in (True, False):
        known = (data.CANCEL_ORDER, data.ORDER_STATUS, data.NEW_ORDER)
        use = ComputerUse(
            environment=session,
            profile=profile,
            procedures=[data.procedure(one) for one in known] if offered else [],
        )
        benches[offered] = Bench(
            use,
            model=model,
            before=before,
            inside=lambda task: what_is_wrong(task.application, holds()),
            where=f"the order desk, {args.screen}",
        )
        close.append(benches[offered].aclose)
    return benches


async def _stopped(now: Dict[str, Any]) -> None:
    if "app" in now:
        now["app"].stop()


async def site_benches(args: argparse.Namespace, model: Any, close: List[Any]) -> Dict[bool, Any]:
    """An application that is described in files, once with its procedures offered and once without."""
    import demo
    from cuga.backend.computer_use import files
    from cuga.backend.computer_use.adapter import ComputerUse
    from cuga.backend.computer_use.evaluation import Bench

    folder = files.folder_of(args.site)
    if folder is None:
        raise SystemExit(
            f"there is no folder {args.site}, and no environment of that name under .cuga/environments"
        )
    problems = files.check(folder)
    if problems:
        raise SystemExit("the files cannot be used:\n" + "\n".join(f"  {problem}" for problem in problems))
    loaded = files.load(folder)
    settings: Dict[str, Any] = {}
    if loaded.site.kind == "web":
        browser, how = await demo.a_browser(headless=not args.window)
        await browser.aclose()
        settings = {"headless": not args.window, **({"browser": how} if how else {})}
    benches: Dict[bool, Any] = {}
    for offered in (True, False):
        use = ComputerUse.from_folder(
            folder,
            credentials=files.from_environment_variables(),
            settings=settings,
            **({} if offered else {"procedures": []}),
        )
        benches[offered] = Bench(use, model=model, where=f"{loaded.name}, {loaded.site.kind}")
        close.append(benches[offered].aclose)
    args.tasks_file = args.tasks_file or str(folder / "tasks.yaml")
    return benches


async def evaluate(args: argparse.Namespace) -> int:
    from cuga.backend.computer_use.evaluation import Task, load_tasks, save, table
    from cuga.backend.computer_use.testing.order_desk_tasks import TASKS

    model = the_model(args)
    close: List[Any] = []
    try:
        benches = await (site_benches if args.site else desk_benches)(args, model, close)
        tasks = (
            load_tasks(args.tasks_file) if args.tasks_file else [Task.model_validate(one) for one in TASKS]
        )
        wanted = (
            [name.strip() for name in args.tasks.split(",")] if args.tasks else [task.name for task in tasks]
        )
        unknown = sorted(set(wanted) - {task.name for task in tasks})
        if unknown:
            raise SystemExit(f"there is no task named {', '.join(unknown)}")
        runs = []
        for task in (task for task in tasks if task.name in wanted):
            for number in range(1, args.runs + 1):
                run = await benches[task.procedures].run(task, number)
                runs.append(run)
                if args.out:
                    save([run], args.out)
                said = "ok    " if run.ok else "done  " if run.done else "FAILED"
                print(
                    f"{said} {run.task} #{number}: {run.model_calls} model calls, {run.seconds:.1f} s, "
                    f"{run.tokens_read:,} tokens read"
                    + ("" if run.ok else " | " + "; ".join([*run.problems, *run.short])),
                    flush=True,
                )
        print()
        print(table(runs))
        return 0 if all(run.done for run in runs) else 1
    finally:
        for give_back in reversed(close):
            await give_back()


def main(argv: Optional[List[str]] = None) -> int:
    args = options(argv)
    if args.report:
        from cuga.backend.computer_use.evaluation import load, table

        print(table([run for kept in args.report for run in load(kept)]))
        return 0
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="cuga-computer-use-") as work:
        prepare(args, work)
        os.environ.setdefault("LOGURU_LEVEL", "ERROR")
        result = asyncio.run(evaluate(args))
    print(f"\n{time.perf_counter() - started:.0f} s in all")
    return result


if __name__ == "__main__":
    sys.exit(main())
