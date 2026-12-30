"""See the agent in CUGA's own chat page: a CUGA server that operates the order desk, on the web and on a terminal.

    python server.py --model MODEL --base-url-env URL_VARIABLE --api-key-env KEY_VARIABLE [--env-file FILE]
    python server.py --real-model        the model that CUGA is configured with

It starts the web order desk, writes the two folders that describe the desk to CUGA, one for the web and
one for a program on a terminal, starts a CUGA server that operates both, and opens the chat page. Ask in
the chat, and approve in the chat. A browser window shows what the agent does on the web. This terminal
shows what the two desks recorded. Ctrl-C stops all of it.

The server needs a model that answers: the stand-in of main.py cannot be given to it.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional

GIVEN_ENV_FILE = os.environ.get("ENV_FILE")
os.environ["ENV_FILE"] = os.devnull  # this process reads no settings: the server gets them below

from main import named_in  # noqa: E402 - after the line above, which keeps a .env file out of this process

ENVIRONMENTS = ["order-desk", "order-terminal"]
TASKS = [
    "What is the status of order 1183?",
    "Cancel order 1182 because the customer asked.",
    "On the order terminal, cancel order 1185 because it was ordered twice.",
    "Which orders of Dana Levi are open?",
]
DESK_USER, DESK_PASSWORD = "clerk", "open-sesame"  # pragma: allowlist secret - the example's practice user


def options(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=17860, help="the port of the chat page (default: 17860)")
    parser.add_argument("--headless", action="store_true", help="do not show the browser that the agent uses")
    parser.add_argument("--no-page", action="store_true", help="do not open the chat page in your browser")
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
    if not (args.model or args.real_model):
        parser.error(
            "the server needs a model: --real-model, or --model with --base-url-env and --api-key-env"
        )
    if args.model and not (args.base_url_env and args.api_key_env):
        parser.error("--model needs --base-url-env and --api-key-env")
    if args.model and args.real_model:
        parser.error("give --model or --real-model, not both")
    return args


def write(
    folder: Path, site: Dict[str, Any], profile: Dict[str, Any], procedures: List[Dict[str, Any]]
) -> None:
    """One application, described in files as an application of your own would be. JSON is YAML too."""
    (folder / "procedures").mkdir(parents=True, exist_ok=True)
    (folder / "site.yaml").write_text(json.dumps(site, indent=1))
    (folder / "profile.yaml").write_text(json.dumps(profile, indent=1))
    for definition in procedures:
        (folder / "procedures" / f"{definition['name']}.yaml").write_text(json.dumps(definition, indent=1))


def the_browser(headless: bool) -> Dict[str, Any]:
    """How a browser can be started on this machine: Playwright's own Chromium, or else the installed Chrome."""
    import asyncio

    from cuga.backend.computer_use.web import Chromium

    async def starts(launch: Dict[str, Any]) -> bool:
        browser = Chromium(headless=True, **launch)
        try:
            await (await browser.new_context()).close()
            return True
        except Exception:  # noqa: BLE001 - the next browser is tried
            return False
        finally:
            await browser.aclose()

    for launch in ({}, {"channel": "chrome"}):
        if asyncio.run(starts(launch)):
            return {"headless": headless, **({"browser": launch} if launch else {})}
    raise SystemExit(
        "No browser could be started. Run once: uv run --project ../../../ playwright install chromium"
    )


def describe(work: Path, address: str, headless: bool) -> None:
    from cuga.backend.computer_use.testing import order_desk_profile, order_desk_terminal, web_desk_profile

    environments = work / ".cuga" / "environments"
    # The names of two variables, not the values.
    sign_in = {"user": "DESK_USER", "password": "DESK_PASSWORD"}  # pragma: allowlist secret
    write(
        environments / "order-desk",
        {
            "kind": "web",
            "start": f"{address}/",
            "sign_in": {**sign_in, "sign_out": "Sign off"},
            **the_browser(headless),
        },
        {key: web_desk_profile.PROFILE[key] for key in ("signatures", "effects")},
        [web_desk_profile.CANCEL_ORDER, web_desk_profile.ORDER_STATUS],
    )
    write(
        environments / "order-terminal",
        {
            "kind": "terminal",
            "command": [
                sys.executable,
                "-m",
                order_desk_terminal.__name__,
                "--record",
                str(work / "terminal.json"),
            ],
            "layout": json.loads(order_desk_terminal.LAYOUT.model_dump_json()),
            "sign_in": sign_in,
            # A program is given a few variables of the server and the ones named here. The desk is a module
            # of this project: where the server finds the project through a variable, the desk needs it too.
            "variables": ["PYTHONPATH"],
        },
        {key: order_desk_profile.PROFILE[key] for key in ("signatures", "effects")},
        [order_desk_profile.CANCEL_ORDER, order_desk_profile.ORDER_STATUS],
    )


def server_environment(args: argparse.Namespace, work: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env.pop("ENV_FILE")
    if GIVEN_ENV_FILE:
        # The server starts in a folder of its own. A name that was taken from the folder this was started
        # in is not found from there, and CUGA goes on without a file that it does not find. A whole path
        # is passed on as it was given.
        env["ENV_FILE"] = os.path.join(os.getcwd(), GIVEN_ENV_FILE)
    if args.model:
        named_in(args.env_file, args.base_url_env, args.api_key_env)
        missing = [name for name in (args.base_url_env, args.api_key_env) if not os.environ.get(name)]
        if missing:
            raise SystemExit(f"These variables are not set: {', '.join(missing)}")
        env.update(
            {
                "ENV_FILE": os.devnull,  # the server reads no .env file: the model is given here
                "AGENT_SETTING_CONFIG": "settings.openai.toml",
                "MODEL_NAME": args.model,
                "OPENAI_BASE_URL": os.environ[args.base_url_env],
                "OPENAI_API_KEY": os.environ[args.api_key_env],
            }
        )
    env.update(
        {
            "DYNACONF_COMPUTER_USE__ENVIRONMENTS": "@json " + json.dumps(ENVIRONMENTS),
            "DYNACONF_STORAGE__LOCAL_DB_PATH": str(
                work / "cuga.db"
            ),  # a database of its own, not your cuga.db
            "DYNACONF_EVOLVE__ENABLED": "false",
            "DYNACONF_ADVANCED_FEATURES__REGISTRY": "false",  # no tool registry: the agent has the two desks
            "DYNACONF_SERVER_PORTS__DEMO": str(args.port),
            # A CUGA server opens its manage page in the browser each time it starts. Whoever starts this one
            # opens the chat page, or no page with --no-page: the server opens none of its own.
            "CUGA_TEST_ENV": "true",
            "DESK_USER": DESK_USER,
            "DESK_PASSWORD": DESK_PASSWORD,
        }
    )
    # CUGA's own log names the model service's address at the levels below a warning.
    env.setdefault("LOGURU_LEVEL", "WARNING")
    return env


def server_command(port: int) -> List[str]:
    """How the server is started: as `cuga start` starts it. A reply that is still open when the server is
    told to stop, such as a task under way or the agent's screen in the chat page, is given two seconds.
    Then the server shuts down by itself, and signs its sessions off from the application."""
    command = [sys.executable, "-m", "uvicorn", "cuga.backend.server.main:app", "--host", "127.0.0.1"]
    return [*command, "--port", str(port), "--timeout-graceful-shutdown", "2"]


def recorded(kept: Path) -> List[Any]:
    try:
        return [tuple(change) for change in json.loads(kept.read_text()).get("cancellations", [])]
    except (OSError, ValueError):
        return []  # not written yet, or read while the program wrote it


def answers(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ui/config", timeout=2) as reply:
            return reply.status == 200
    except OSError:
        return False


def stop(*_: Any) -> None:
    raise KeyboardInterrupt


def main(argv: Optional[List[str]] = None) -> int:
    args = options(argv)
    # Ctrl-C, a terminal that is closed, or a plain kill: the server and its browsers are stopped as well.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    if answers(args.port):
        raise SystemExit(f"Something already answers on port {args.port}: give another with --port")
    from cuga.backend.computer_use.testing.web_desk import WebOrderDesk

    work = Path(tempfile.mkdtemp(prefix="cuga-computer-use-server-"))
    desk = WebOrderDesk()
    address = desk.start()
    server = None
    try:
        describe(work, address, args.headless)
        log = open(work / "server.log", "w", encoding="utf-8")  # noqa: SIM115 - open while the server runs
        began = time.perf_counter()
        server = subprocess.Popen(
            server_command(args.port),
            cwd=work,  # the server finds the folders under .cuga/environments of the folder it starts in
            env=server_environment(args, work),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        print(f"The order desk is at {address}/. Starting the CUGA server: this takes about half a minute.")
        while not answers(args.port):
            if server.poll() is not None:
                print(f"The server stopped. Its log: {work / 'server.log'}", file=sys.stderr)
                return 1
            time.sleep(0.5)
        page = f"http://127.0.0.1:{args.port}/"
        print(f"Ready after {time.perf_counter() - began:.0f} s. The chat page: {page}\n\nAsk, for example:")
        for task in TASKS:
            print(f"  {task}")
        print(f"\nThe server's log and database are in {work}. Ctrl-C stops the server and the desks.\n")
        if not args.no_page:
            webbrowser.open(page)
        seen: set = set()
        while server.poll() is None:
            # Every session on the terminal starts the program anew, and the newest one writes the record.
            for where, made in (("web", desk.cancellations), ("terminal", recorded(work / "terminal.json"))):
                for number, reason in made:
                    if (where, number) not in seen:
                        seen.add((where, number))
                        print(f"  the {where} desk recorded: order {number} cancelled ({reason})")
            time.sleep(0.5)
        print(f"The server stopped. Its log: {work / 'server.log'}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        if server is not None and server.poll() is None:
            server.send_signal(signal.SIGINT)  # the server closes its sessions as it shuts down
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()
        desk.stop()


if __name__ == "__main__":
    sys.exit(main())
