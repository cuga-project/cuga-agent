"""`cuga start` stops a service: the process itself first, then its children, and nothing is left.

A service's own shutdown may still need its children. A server that has something to finish in a
browser needs the browser, and the browser is one of its children: told to end before the server, it
is gone when the server's shutdown runs.

The server's shutdown also has to begin: uvicorn runs it only when no reply is open any more, so the
server is started with a limit for the replies that are.

The tests of the stop use real processes, as `cuga start` starts them: each service in a session of its
own.
"""

import os
import signal
import subprocess
import sys
import time

import psutil
import pytest
import typer

from cuga.cli import app_manager
from cuga.cli import main as cli_main

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform == "win32", reason="needs a signal that a process can answer"),
]

# A child that tells when it is up, and a grandchild under it. `ignores` says which of them does not end
# when it is told to.
CHILD = """
import os, signal, subprocess, sys, time
ready, ignores = sys.argv[1], sys.argv[2]
below = "import signal, sys, time\\nif sys.argv[1] == 'grandchild': signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
below += "print('up', flush=True)\\ntime.sleep(120)"
grandchild = subprocess.Popen([sys.executable, "-c", below, ignores], stdout=subprocess.PIPE, text=True)
grandchild.stdout.readline()
if ignores == "child":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(ready + ".tmp", "w") as out:
    out.write(str(grandchild.pid))
os.rename(ready + ".tmp", ready)  # whoever waits for the file finds it whole
time.sleep(120)
"""

# A service: it starts its child, says when both are up, and then does what `told` says when it is told
# to end.
SERVICE = """
import os, signal, subprocess, sys, time
ready, said, told, ignores = sys.argv[1:5]
child = subprocess.Popen([sys.executable, "-c", {child!r}, ready + ".child", ignores])

def shut_down(*_):
    # The service's own shutdown: it needs its child for it.
    there = child.poll() is None
    if told == "slowly":
        time.sleep(1.0)
    with open(said, "w") as out:
        out.write("the child was there" if there else "the child was gone")
    child.terminate()
    child.wait()
    sys.exit(0)

def end_late(*_):
    # It ends by itself, late, and ends nobody.
    time.sleep(0.7)
    sys.exit(0)

if told in ("answers", "slowly"):
    signal.signal(signal.SIGTERM, shut_down)
elif told == "late":
    signal.signal(signal.SIGTERM, end_late)
elif told == "ignores":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
while not os.path.exists(ready + ".child"):
    time.sleep(0.01)
grandchild = open(ready + ".child").read()
with open(ready + ".tmp", "w") as out:
    out.write(str(child.pid) + " " + grandchild)
os.rename(ready + ".tmp", ready)
while True:
    time.sleep(0.02)
""".format(child=CHILD)


def ended(pid: int) -> bool:
    """A process that only waits to be collected has ended: under a first process that collects nobody,
    as in a container, it stays that way."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def all_ended(pids, within: float = 3.0) -> bool:
    until = time.monotonic() + within
    while time.monotonic() < until:
        if all(ended(pid) for pid in pids):
            return True
        time.sleep(0.02)
    return False


class Service:
    def __init__(self, process: subprocess.Popen, child: int, grandchild: int, said) -> None:
        self.process, self.child, self.grandchild, self._said = process, child, grandchild, said

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def below(self):
        return [self.child, self.grandchild]

    def said(self) -> str:
        return self._said.read_text() if self._said.exists() else "nothing: it was never told"


@pytest.fixture
def service(tmp_path):
    """Start a service with a child and a grandchild. Whatever a test leaves is ended after it, and so is
    a service that did not come up in its time."""
    started = []
    processes = []

    def start(told: str = "answers", ignores: str = "nobody") -> Service:
        ready, said = tmp_path / f"ready{len(started)}", tmp_path / f"said{len(started)}"
        process = subprocess.Popen(
            [sys.executable, "-c", SERVICE, str(ready), str(said), told, ignores],
            start_new_session=True,  # as `cuga start` starts a service
        )
        processes.append(process)  # before it is waited for: one that does not come up is ended as well
        until = time.monotonic() + 20
        while not ready.exists():
            assert process.poll() is None and time.monotonic() < until, "the service did not come up"
            time.sleep(0.01)
        child, grandchild = (int(word) for word in ready.read_text().split())
        started.append(Service(process, child, grandchild, said))
        return started[-1]

    yield start
    for process in processes:
        # The service with all that it started: it is the first of a session of its own. Only while it is
        # not collected: after that its number may be somebody else's.
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()  # the group could not be told as one: the service itself at least
    for one in started:
        for pid in one.below:  # those that outlived a service which had ended already
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    for process in processes:
        process.wait(timeout=10)


def test_a_service_is_told_to_end_while_its_children_are_still_there(service):
    one = service("answers")

    began = time.monotonic()
    cli_main.kill_process_tree(one.pid)

    assert one.said() == "the child was there"
    assert time.monotonic() - began < 3, "a service that ends at once is not waited for"
    assert one.process.wait(timeout=5) is not None and all_ended(one.below)


def test_children_that_the_service_leaves_behind_are_ended_after_it(service):
    one = service("dies")  # it ends at once, and ends nobody

    began = time.monotonic()
    cli_main.kill_process_tree(one.pid)
    took = time.monotonic() - began

    assert all_ended([one.pid, *one.below]), "a child or a grandchild was left running"
    assert took < 2, f"they are told to end, and not waited for until they are ended by force: {took:.2f} s"
    one.process.wait(timeout=5)


@pytest.mark.parametrize("ignores", ["child", "grandchild"])
def test_a_child_that_does_not_end_when_told_is_ended_by_force(service, monkeypatch, ignores):
    monkeypatch.setattr(cli_main, "CHILDREN_STOP_TIMEOUT", 0.3)
    one = service("dies", ignores=ignores)

    began = time.monotonic()
    cli_main.kill_process_tree(one.pid)
    took = time.monotonic() - began

    assert all_ended([one.pid, *one.below])
    assert 0.3 <= took < 3, f"it was given its time and no more: {took:.2f} s"
    one.process.wait(timeout=5)


def test_a_service_that_does_not_end_when_told_is_ended_by_force_with_its_children(service, monkeypatch):
    monkeypatch.setattr(cli_main, "PROCESS_STOP_TIMEOUT", 0.3)
    one = service("ignores")

    began = time.monotonic()
    cli_main.kill_process_tree(one.pid)
    took = time.monotonic() - began

    assert one.process.wait(timeout=5) == -signal.SIGKILL
    assert all_ended(one.below)
    assert 0.3 <= took < 3, f"it was given its time and no more: {took:.2f} s"


def test_the_children_of_a_service_that_had_to_be_given_up_get_no_time_of_their_own(service, monkeypatch):
    # The service used up the time of the stop. A container is given ten seconds for all of it: what is
    # left of the service is ended at once, so that the stop still ends in `cuga start`'s own hands.
    monkeypatch.setattr(cli_main, "PROCESS_STOP_TIMEOUT", 0.3)
    one = service("ignores", ignores="child")

    began = time.monotonic()
    cli_main.kill_process_tree(one.pid)
    took = time.monotonic() - began

    assert one.process.wait(timeout=5) == -signal.SIGKILL and all_ended(one.below)
    assert took < cli_main.CHILDREN_STOP_TIMEOUT, f"the children were waited for as well: {took:.2f} s"


def test_the_children_of_a_service_that_ended_late_get_only_what_is_left_of_its_time(service, monkeypatch):
    # One time for a service and its children together. A service that ends by itself near the end of
    # that time does not add the whole time of its children to the stop.
    monkeypatch.setattr(cli_main, "PROCESS_STOP_TIMEOUT", 1.0)
    one = service("late", ignores="child")  # it ends by itself after 0.7 s, and its child does not end

    began = time.monotonic()
    cli_main.kill_process_tree(one.pid)
    took = time.monotonic() - began

    assert one.process.wait(timeout=5) == 0, "it ended by itself"
    assert all_ended(one.below)
    assert took < 2, f"the children were given their whole time on top of the service's: {took:.2f} s"


def test_a_service_whose_shutdown_takes_a_while_is_given_the_time(service):
    one = service("slowly")  # its shutdown takes a second

    cli_main.kill_process_tree(one.pid)

    assert one.said() == "the child was there", "it was cut off in the middle of its shutdown"
    assert one.process.wait(timeout=5) == 0, "it ended by itself, and its own exit code is kept"
    assert all_ended(one.below)


def test_nothing_is_skipped_where_waiting_for_the_children_fails(service, monkeypatch):
    # In a container psutil.wait_procs raises this for a child that has ended while its pid still names
    # a process group with members, as a browser's main process does. The service was never told to end.
    def fails(*_arguments, **_named):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(psutil, "wait_procs", fails)
    one = service("answers")

    cli_main.kill_process_tree(one.pid)

    assert one.said() == "the child was there"
    assert one.process.wait(timeout=5) is not None and all_ended(one.below)


class _Fake:
    """A process as psutil gives it. It ends only when it is ended by force, or with ``ends_when_told``
    as soon as it is told to."""

    def __init__(
        self, pid: int, children=(), cannot_be_told: bool = False, ends_when_told: bool = False
    ) -> None:
        self.pid, self._children, self._cannot_be_told = pid, list(children), cannot_be_told
        self._ends_when_told = ends_when_told
        self.told = self.killed = False

    def children(self, recursive: bool = False):
        assert recursive, "the grandchildren are its to end as well"
        return list(self._children)

    def terminate(self) -> None:
        if self._cannot_be_told:
            raise psutil.AccessDenied(self.pid)
        self.told = True

    def kill(self) -> None:
        self.killed = True

    def is_running(self) -> bool:
        return not (self.killed or (self.told and self._ends_when_told))

    def status(self) -> str:
        return psutil.STATUS_RUNNING


def test_one_process_that_cannot_be_told_does_not_keep_the_others_from_being_ended(monkeypatch):
    first, second, third = _Fake(11), _Fake(12, cannot_be_told=True), _Fake(13)
    parent = _Fake(10, children=[first, second, third], ends_when_told=True)
    monkeypatch.setattr(cli_main.psutil, "Process", lambda pid: parent)
    monkeypatch.setattr(cli_main, "CHILDREN_STOP_TIMEOUT", 0.05)

    cli_main.kill_process_tree(10)

    assert [one.told for one in (parent, first, second, third)] == [True, True, False, True]
    assert all(one.killed for one in (first, second, third)), "whatever is left is ended by force"
    assert not parent.killed, "it had ended by itself"


def test_children_that_cannot_be_listed_do_not_keep_the_process_from_being_ended(monkeypatch):
    parent = _Fake(10)
    parent.children = lambda recursive=False: (_ for _ in ()).throw(psutil.AccessDenied(10))
    monkeypatch.setattr(cli_main.psutil, "Process", lambda pid: parent)
    monkeypatch.setattr(cli_main, "PROCESS_STOP_TIMEOUT", 0.05)

    cli_main.kill_process_tree(10)

    assert parent.told and parent.killed


def test_a_process_that_has_ended_already_is_nobody_to_stop():
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=10)

    began = time.monotonic()
    assert cli_main.kill_process_tree(gone.pid) is None
    assert time.monotonic() - began < 1


def _started_by(manager_of):
    """What an AppManager starts, in place of starting it."""
    started = []
    manager = app_manager.AppManager(
        process_registry={},
        run_service=lambda name, command, env: started.append((name, command)),
        kill_ports=lambda ports, silent=False: None,
        kill_process=lambda pid: None,
        wait_tcp=lambda port, label, retries, interval: None,
        wait_http=lambda port, name: None,
    )
    manager_of(manager)
    return started


@pytest.mark.parametrize("sandbox", [False, True])
def test_the_demo_server_is_started_with_a_limit_for_replies_that_are_still_open(sandbox):
    # Without the limit a reply that never ends by itself, such as a chat stream, holds the server's
    # shutdown back until the server is killed.
    ((name, command),) = _started_by(lambda manager: manager.start_demo("127.0.0.1", sandbox=sandbox))

    assert name == "demo" and "cuga.backend.server.main:app" in command
    limit = command[command.index("--timeout-graceful-shutdown") + 1]
    assert float(limit) == app_manager.GRACEFUL_SHUTDOWN_SECONDS > 0


def test_the_registry_is_started_with_a_limit_for_requests_that_are_still_open():
    # Without the limit a tool call that is still running holds the registry until it is killed, and the
    # demo server, which is stopped after it, is told only then.
    ((name, command),) = _started_by(lambda manager: manager.start_registry("127.0.0.1"))

    assert (
        name == "registry" and "cuga.backend.tools_env.registry.registry.api_registry_server:app" in command
    )
    limit = command[command.index("--timeout-graceful-shutdown") + 1]
    assert float(limit) == app_manager.GRACEFUL_SHUTDOWN_SECONDS


def test_the_registry_of_evaluate_is_started_with_the_limit_as_well(monkeypatch):
    started = []
    monkeypatch.setattr(cli_main, "run_direct_service", lambda name, command: started.append((name, command)))
    monkeypatch.setattr(cli_main, "direct_processes", {})

    with pytest.raises(typer.Exit):  # nothing was started, so there is no evaluation to wait for
        cli_main.evaluate("cases.json", "results.json")

    ((name, command),) = started
    assert name == "registry"
    limit = command[command.index("--timeout-graceful-shutdown") + 1]
    assert float(limit) == app_manager.GRACEFUL_SHUTDOWN_SECONDS


def test_a_server_is_given_longer_to_end_than_it_gives_its_open_requests():
    # Its own shutdown runs after the limit of its open requests, and may take seconds.
    # A container is given ten seconds for its whole stop unless its deployment says otherwise: a server
    # that hangs is given up within that, so that the stop ends in `cuga start`'s own hands.
    assert app_manager.GRACEFUL_SHUTDOWN_SECONDS + 5 <= cli_main.PROCESS_STOP_TIMEOUT < 10
