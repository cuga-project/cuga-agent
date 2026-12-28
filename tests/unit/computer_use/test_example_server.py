"""The servers that the example and the acceptance tasks start: what each is given when it starts.

The example's script is run as a program of its own here, as a person runs it: it keeps a ``.env`` file out of
its own process when it is loaded, and that has no place in the process of the tests.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).resolve().parents[3] / "docs" / "examples" / "computer_use"
SETTINGS = """
import argparse, json, pathlib, sys
import server
args = argparse.Namespace(
    model=None, real_model=True, port=17999, env_file=None, base_url_env=None, api_key_env=None
)
given = server.server_environment(args, pathlib.Path(sys.argv[1]))
print(json.dumps({name: given.get(name) for name in sys.argv[2:]}))
"""


def given_to_the_server(work: Path, *names: str) -> dict:
    done = subprocess.run(
        [sys.executable, "-c", SETTINGS, str(work), *names],
        cwd=EXAMPLE,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_server_that_the_example_starts_opens_no_page_of_its_own_in_the_browser(tmp_path):
    """A CUGA server opens its manage page in the browser each time it starts. The example opens the chat page
    itself, and none with --no-page: a person who started it twenty times found twenty more tabs, each on
    the port of a server that was gone."""
    given = given_to_the_server(tmp_path, "CUGA_TEST_ENV", "DYNACONF_SERVER_PORTS__DEMO")

    assert given == {"CUGA_TEST_ENV": "true", "DYNACONF_SERVER_PORTS__DEMO": "17999"}


def test_the_server_that_the_example_starts_gives_open_replies_the_limit_that_cuga_start_gives():
    """A reply that is still open holds the server's own shutdown back for as long as it is open, and the
    chat page that shows the agent's screen holds one. Nobody is signed off before that shutdown runs."""
    asked = "import json, server\nprint(json.dumps(server.server_command(17999)))"
    done = subprocess.run(
        [sys.executable, "-c", asked], cwd=EXAMPLE, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    command = json.loads(done.stdout.strip().splitlines()[-1])

    from cuga.cli import app_manager

    assert command[command.index("--port") + 1] == "17999" and "cuga.backend.server.main:app" in command
    limit = command[command.index("--timeout-graceful-shutdown") + 1]
    assert limit == str(app_manager.GRACEFUL_SHUTDOWN_SECONDS)


def test_the_server_that_the_example_starts_keeps_its_database_in_its_own_folder(tmp_path):
    given = given_to_the_server(tmp_path, "DYNACONF_STORAGE__LOCAL_DB_PATH", "DYNACONF_EVOLVE__ENABLED")

    assert given == {
        "DYNACONF_STORAGE__LOCAL_DB_PATH": str(tmp_path / "cuga.db"),
        "DYNACONF_EVOLVE__ENABLED": "false",
    }


def test_the_server_that_the_acceptance_tasks_start_opens_no_page_of_its_own_either(tmp_path):
    """Every run of the tasks starts a server on a port that is free at that moment. Each run left one more
    tab in the browser of whoever ran it, on a port where nothing answered any more."""
    from system_tests.computer_use import chat_lane

    server = chat_lane.Server(
        tmp_path,
        environments=["order-desk"],
        model={"name": "a-model", "base": "http://127.0.0.1:9/v1", "key": "not-a-key"},
        most_steps=20,
    )

    given = server._environment  # noqa: SLF001 - what the server's process is started with
    assert given["CUGA_TEST_ENV"] == "true" and given["DYNACONF_SERVER_PORTS__DEMO"] == str(server.port)
