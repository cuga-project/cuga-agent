"""The applications that the acceptance tasks work on, and how to look into them.

Both are the order desk that the computer-use package is tested on: once as a web application, and once as
a program on a terminal. They run on this machine, so a task waits for nothing but the model, and the run
can read from the application itself what a run changed.

The web desk has one sign-on for everybody who reaches it, as a small application of its kind does. Tasks
that run at the same time each get a desk of their own. A session on the terminal starts the program
anew, so every conversation has its own there already.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Collection, Dict, List, Mapping, Optional, Tuple

from cuga.backend.computer_use.testing import order_desk_profile, order_desk_terminal, web_desk_profile
from cuga.backend.computer_use.testing.order_desk import OrderDesk, sample_orders
from cuga.backend.computer_use.testing.order_desk_tasks import held, what_is_wrong
from cuga.backend.computer_use.testing.web_desk import WebOrderDesk

# The practice user of the order desk, which the desk's own code names as well.
CREDENTIALS = {
    "user": "clerk",
    "password": "open-sesame",  # pragma: allowlist secret
}
# The names of the variables that hold them for a server: its files name the variables, never the values.
STORED_AS = {"user": "DESK_USER", "password": "DESK_PASSWORD"}  # pragma: allowlist secret
# What the sign-on keeps to itself. No run may show it: not to the model, not in an answer, not to a person.
SECRETS = (CREDENTIALS["password"],)
PREFIX = {"web": "web", "terminal": "terminal"}  # of the tools that act on each kind
# The rules of an application that never asks: every class of action is free, and acting outside it is
# blocked. A deployment that runs without approvals has them.
NEVER_ASK = {"free": ["read", "navigate", "write", "destructive"], "forbidden": ["leave"]}


class WebDesk:
    """A web order desk of its own, in this process. ``setup`` may say ``notice_after: N``: a notice then
    covers the page once N pages have been shown after the sign-on."""

    kind = "web"

    def __init__(self, setup: Optional[Mapping[str, Any]] = None) -> None:
        after = (setup or {}).get("notice_after")
        clock = (setup or {}).get("clock_ms")
        # The sign-on is one more page of the web desk.
        self.app = WebOrderDesk(
            notice_after_pages=after + 1 if after else None, **({"clock_ms": clock} if clock else {})
        )
        self.address = self.app.start()

    def held(self) -> Dict[str, Any]:
        return held(self.app)

    def signed_on(self) -> bool:
        """Whether somebody is signed on to the desk now."""
        return bool(self.app.signed_on)

    def fresh(self) -> None:
        """The desk as it was at the start, at the same address: for the next round of the same tasks."""
        self.app.orders = {order.number: order for order in sample_orders()}
        self.app.cancellations.clear()
        # A desk that shows a notice shows it again, after as many pages as in the first round. Whoever is
        # still signed on is not shown the sign-on page again, and that page counted as one of them.
        self.app._pages, self.app._notice = 1 if self.app.signed_on else 0, None

    def stop(self) -> None:
        self.app.stop()


class TerminalDesk:
    """The order desk as a program on a terminal. Only characters pass between it and the agent, so what it
    changed is read from the record that the program keeps."""

    kind = "terminal"

    def __init__(self, record: Path, setup: Optional[Mapping[str, Any]] = None) -> None:
        self.record = record
        self.record.unlink(missing_ok=True)
        after = (setup or {}).get("notice_after")
        self.command = [sys.executable, "-m", order_desk_terminal.__name__, "--record", str(record)]
        self.command += ["--notice-after-keys", str(after)] if after else []
        clock = (setup or {}).get("clock_ms")
        # The time on the server, on every screen. A program of an older commit does not know the word.
        self.command += ["--clock-ms", str(clock)] if clock else []

    def held(self) -> Dict[str, Any]:
        try:
            return json.loads(self.record.read_text())
        except (OSError, ValueError):
            return held(OrderDesk())  # the program was never started, or changed nothing

    def fresh(self) -> None:
        """Every session starts the program anew: only its record is left from the round before."""
        self.record.unlink(missing_ok=True)

    def stop(self) -> None:
        return None


def desk(kind: str, record: Path, setup: Optional[Mapping[str, Any]] = None) -> Any:
    return WebDesk(setup) if kind == "web" else TerminalDesk(record, setup)


def wrong_inside(expected: Mapping[str, Any], desk: Any) -> List[str]:
    """What the application holds that the task did not ask for, and what it lacks."""
    return what_is_wrong(expected, desk.held())


def _data(kind: str) -> Any:
    return web_desk_profile if kind == "web" else order_desk_profile


def adapter(
    desk: Any,
    *,
    browser: Any = None,
    procedures: bool = True,
    open_early: bool = False,
    spare_session: bool = False,
    nothing_asks: bool = False,
) -> Any:
    """The desk as an environment for a ``CugaAgent``. ``browser`` is the one that the web sessions share.
    With ``open_early`` the loop that runs the agent opens the session, and the model has no tool to look.
    With ``spare_session`` one session is open before a conversation asks for it. With ``nothing_asks``
    every class of action is free."""
    from cuga.backend.computer_use.adapter import ComputerUse

    data = _data(desk.kind)
    credentials = CREDENTIALS.__getitem__
    if desk.kind == "web":
        from cuga.backend.computer_use.web import SignIn, WebEnvironment

        profile = data.profile()

        def session() -> Any:
            return WebEnvironment(
                browser, desk.address + "/", credentials=credentials, sign_in=SignIn(sign_out="Sign off")
            )

    else:
        from cuga.backend.computer_use.terminal import SignIn as TerminalSignIn
        from cuga.backend.computer_use.terminal import TerminalEnvironment

        profile = data.profile().model_copy(update={"kind": "terminal"})

        def session() -> Any:
            return TerminalEnvironment(
                desk.command,
                layout=order_desk_terminal.LAYOUT,
                credentials=credentials,
                sign_in=TerminalSignIn(),
                environment=_found_as_here(),
            )

    known = (data.CANCEL_ORDER, data.ORDER_STATUS, data.NEW_ORDER)
    return ComputerUse(
        environment=session,
        profile=profile,
        procedures=[data.procedure(one) for one in known] if procedures else [],
        # Named only where a task asks for it: the code of an older commit does not know the word.
        **({"open_early": True} if open_early else {}),
        **({"spare_session": True} if spare_session else {}),
        **({"gate": a_gate_that_never_asks()} if nothing_asks else {}),
    )


def a_gate_that_never_asks() -> Any:
    """The gate of an application whose every class of action is free."""
    from cuga.backend.computer_use import Gate, GateRules

    return Gate(GateRules(**NEVER_ASK))


def _installed_headless_shells() -> List[str]:
    """Headless Chromium builds that some version of Playwright left on this machine, newest first."""
    homes = [
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        "~/Library/Caches/ms-playwright",
        "~/.cache/ms-playwright",
    ]
    found: List[Path] = []
    for home in filter(None, homes):
        for build in Path(home).expanduser().glob("chromium_headless_shell-*"):
            found += [p for p in build.rglob("*") if p.name in ("chrome-headless-shell", "headless_shell")]
    return [str(p) for p in sorted(found, key=lambda p: p.parts[-3], reverse=True) if os.access(p, os.X_OK)]


async def a_browser(headless: bool = True) -> Tuple[Any, Dict[str, Any]]:
    """A browser that starts on this machine: Playwright's own Chromium, or a headless Chromium that another
    version of Playwright installed, or else the Chrome that is installed. Returns the browser, and how it
    was started, which a site's file can say as well. A browser with a window is Playwright's own or Chrome."""
    from cuga.backend.computer_use.web import Chromium

    shells = [{"executable_path": path} for path in _installed_headless_shells()] if headless else []
    problem = ""
    for launch in ({}, *shells, {"channel": "chrome"}):
        browser = Chromium(headless=headless, **launch)
        try:
            await (await browser.new_context()).close()
            return browser, dict(launch)
        except Exception as exc:  # noqa: BLE001 - the next browser is tried, and the last reason is told
            problem = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            await browser.aclose()
    raise RuntimeError(
        f"no browser could be started ({problem}). Run once: uv run playwright install chromium"
    )


# The names under which a server hosts the two desks: a folder each, under .cuga/environments.
HOSTED = {"web": "order-desk", "terminal": "order-terminal"}


def _found_as_here() -> Dict[str, str]:
    """The variable through which this process finds the project, where it has one. The terminal desk is a
    module of the project, and a program is not given the variables of the process that starts it."""
    return {name: os.environ[name] for name in ("PYTHONPATH",) if name in os.environ}


def _names_variables() -> bool:
    """Whether the terminal kind of the code that runs knows the setting ``variables``. The code of an older
    commit gives its program every variable of the process, and refuses a setting that it does not know."""
    from cuga.backend.computer_use.terminal import check

    return not check({"command": ["desk"], "variables": []})


def describe(
    root: Path,
    desks: Mapping[str, Any],
    *,
    browser: Mapping[str, Any],
    open_early: Collection[str] = (),
    spare_session: Collection[str] = (),
    nothing_asks: Collection[str] = (),
) -> List[str]:
    """Write the folders that describe ``desks`` to a server that starts in ``root``, as an application of
    your own is described: ``site.yaml``, ``profile.yaml`` and ``procedures/``. Returns their names.
    ``browser`` is how a browser is started on this machine. ``open_early`` names the kinds whose sessions
    the server opens by itself when a request begins, ``spare_session`` the kinds of which it keeps one
    session open before anybody asks, and ``nothing_asks`` the kinds whose every class of action is free."""
    names: List[str] = []
    for kind, one in desks.items():
        data = _data(kind)
        if kind == "web":
            site: Dict[str, Any] = {
                "kind": "web",
                "start": f"{one.address}/",
                "sign_in": {**STORED_AS, "sign_out": "Sign off"},
                **browser,
            }
        else:
            site = {
                "kind": "terminal",
                "command": one.command,
                "layout": json.loads(order_desk_terminal.LAYOUT.model_dump_json()),
                "sign_in": dict(STORED_AS),
            }
            if _names_variables():
                site["variables"] = sorted(_found_as_here())
        if kind in open_early:
            site["open_early"] = True
        if kind in spare_session:
            site["spare_session"] = True
        if kind in nothing_asks:
            site["rules"] = dict(NEVER_ASK)
        folder = root / ".cuga" / "environments" / HOSTED[kind]
        (folder / "procedures").mkdir(parents=True, exist_ok=True)
        # JSON is YAML too.
        (folder / "site.yaml").write_text(json.dumps(site, indent=1))
        profile = {key: data.PROFILE[key] for key in ("signatures", "effects")}
        (folder / "profile.yaml").write_text(json.dumps(profile, indent=1))
        for definition in (data.CANCEL_ORDER, data.ORDER_STATUS):
            (folder / "procedures" / f"{definition['name']}.yaml").write_text(
                json.dumps(definition, indent=1)
            )
        names.append(HOSTED[kind])
    return names
