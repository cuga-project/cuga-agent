"""Watch a CugaAgent operate an application through its screens.

The agent is asked to cancel an order. It finds the order, fills in the form,
and stops before the action that cancels it: you are asked in the terminal.

    python main.py                      a web application, in a browser window
    python main.py --way steps          the model takes every step itself
    python main.py --way surprise       a notice that nobody described comes up on the way
    python main.py --way pictures       a model that reads pictures takes the steps, by positions
    python main.py --screen terminal    the same desk as a program on a terminal of its own
    python main.py --screen text        the same desk on text screens, in this process

An application of your own, described in files, with a model and a task:

    python main.py --site FOLDER --task "..." --real-model
"""

import argparse
import asyncio
import os
import sys
import tempfile
import time
from typing import Any, List, Optional

BEGAN = time.perf_counter()  # the demo says how long its start took: every run of this file pays for it once


def options(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--screen",
        choices=["web", "text", "terminal"],
        default="web",
        help="which of this example's order desks (default: web)",
    )
    parser.add_argument(
        "--site",
        default=None,
        help="an application of your own: a folder with site.yaml, or its name under .cuga/environments",
    )
    parser.add_argument(
        "--task",
        action="append",
        default=None,
        help="what to ask the agent (needs a model). Give it more than once, and the tasks run one after "
        "another in one process: only the first one pays for the start",
    )
    parser.add_argument(
        "--way",
        choices=["procedure", "steps", "surprise", "pictures"],
        default="procedure",
        help="procedure: the procedures are offered, and one model call starts one (default). "
        "steps: no procedure is offered, so the model takes every step. "
        "surprise: on this example's desks, a notice comes up in the middle of the procedure. "
        "pictures: on the web desk, the model is one that is sent pictures of the page and answers with "
        "positions in them, and every position is turned into the element that is there",
    )
    parser.add_argument(
        "--picture-scale",
        type=float,
        default=1.0,
        metavar="N",
        help="with --way pictures: send the model each picture N times larger than the window, from 1 to 3 "
        "(default: 1). A model that reads small text wrong reads a larger picture right, and takes longer",
    )
    parser.add_argument("--headless", action="store_true", help="web: do not show the browser window")
    parser.add_argument(
        "--pause",
        type=float,
        default=None,
        help="seconds to wait after every action, so that you can follow (default: 0.8; 0 in a browser with no window)",
    )
    parser.add_argument("--yes", action="store_true", help="approve without being asked")
    parser.add_argument(
        "--most-calls",
        type=int,
        default=40,
        metavar="N",
        help="the limit of one run, in model calls that each take an action (default: 40)",
    )
    model = parser.add_argument_group("the model (without one, a stand-in follows a fixed plan)")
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
    draft = parser.add_argument_group("after a run in which the model took the steps")
    draft.add_argument(
        "--draft", default=None, metavar="NAME", help="draft a procedure of this name from the run"
    )
    draft.add_argument(
        "--parameter",
        action="append",
        metavar="NAME=VALUE",
        help="a value of this run that changes from run to run; give it once for every such value",
    )
    args = parser.parse_args(argv)
    args.began = BEGAN
    if args.model and not (args.base_url_env and args.api_key_env):
        parser.error("--model needs --base-url-env and --api-key-env")
    if args.model and args.real_model:
        parser.error("give --model or --real-model, not both")
    if args.site and not (args.model or args.real_model):
        parser.error("--site needs a model: --real-model, or --model with its two variables")
    if args.most_calls < 1:
        parser.error("--most-calls needs a number of 1 or more")
    if not 1 <= args.picture_scale <= 3:
        parser.error("--picture-scale needs a number from 1 to 3")
    if args.picture_scale != 1 and args.way != "pictures":
        parser.error("--picture-scale goes with --way pictures")
    return args


def prepare(args: argparse.Namespace, work: str) -> None:
    """Set the process up. CUGA reads its settings once, when it is imported, so this runs before that."""
    # The demo keeps its approval policy in a database of its own, never in your cuga.db.
    os.environ["DYNACONF_STORAGE__LOCAL_DB_PATH"] = os.path.join(work, "cuga.db")
    os.environ["DYNACONF_EVOLVE__ENABLED"] = "false"
    os.environ.setdefault("LOGURU_LEVEL", "ERROR")  # CUGA's own log would bury what the demo tells
    if not args.real_model:
        # The stand-in calls no model service, and a model that is named here is handed over as it is.
        # Either way CUGA needs no key of its own and reads no .env file.
        os.environ["ENV_FILE"] = os.devnull
        os.environ["AGENT_SETTING_CONFIG"] = "settings.openai.toml"
        os.environ.setdefault("OPENAI_API_KEY", "not-used")


def named_in(path: Optional[str], *names: str) -> None:
    """Read these variables from a file of NAME=VALUE lines into the environment, and no other line of it."""
    if not path:
        return
    with open(path, encoding="utf-8") as lines:
        for line in lines:
            name, found, value = line.strip().removeprefix("export ").partition("=")
            if found and name.strip() in names:
                os.environ[name.strip()] = value.strip().strip("'\"")


def the_model(args: argparse.Namespace) -> Any:
    """The model that was named, or None: then CUGA's own is used, or the stand-in."""
    if not args.model:
        return None
    from langchain_openai import ChatOpenAI

    named_in(args.env_file, args.base_url_env, args.api_key_env)
    missing = [name for name in (args.base_url_env, args.api_key_env) if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"These variables are not set: {', '.join(missing)}")
    return ChatOpenAI(
        model=args.model,
        base_url=os.environ[args.base_url_env],
        api_key=os.environ[args.api_key_env],
        temperature=0,
        timeout=120,
        max_retries=1,
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = options(argv)
    with tempfile.TemporaryDirectory(prefix="cuga-computer-use-") as work:
        prepare(args, work)
        from demo import run

        try:
            outcome = asyncio.run(run(args, model=the_model(args)))
        except Exception as problem:  # noqa: BLE001 - no browser, files that are wrong, a model that cannot be reached
            told = str(problem).strip() or type(problem).__name__
            print(f"\nThe run stopped: {type(problem).__name__}: {told}", file=sys.stderr)
            return 1
    return 0 if outcome.error is None else 1


if __name__ == "__main__":
    sys.exit(main())
