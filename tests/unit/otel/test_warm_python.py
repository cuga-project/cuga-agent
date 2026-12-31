"""The process that the tests of this directory are forks of: what goes wrong in it is not a result of a test."""

from __future__ import annotations

import sys

import pytest

from .conftest import start_warm_python

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        sys.platform == "win32", reason="Windows has no fork: each test has a new interpreter"
    ),
]


def test_what_a_module_prints_at_its_import_is_not_a_reply(run_python):
    for text in ("one", "two"):  # ``this`` prints a poem
        result = run_python(f"import sys\nassert 'this' in sys.modules\nprint({text!r})", imports=("this",))
        assert (result.stdout, result.stderr) == (f"{text}\n", "")


def test_a_layer_that_cannot_be_loaded_fails_only_the_tests_that_need_it(run_python):
    for _ in range(2):
        with pytest.raises(
            pytest.fail.Exception, match="ModuleNotFoundError: No module named 'no_such_module'"
        ):
            run_python("pass", imports=("no_such_module",))
        assert run_python("print('works')").stdout == "works\n"


def test_a_layer_that_ends_fails_only_the_tests_that_need_it(run_python):
    imports = ("colorsys",)  # a layer that no other test uses
    for _ in range(2):
        with pytest.raises(pytest.fail.Exception, match="colorsys.* ended: -9"):
            run_python("import os, signal\nos.kill(os.getppid(), signal.SIGKILL)", imports=imports)
        assert run_python("print('works')").stdout == "works\n"


def test_a_reply_to_another_request_fails_this_one_and_all_later_ones(tmp_path):
    program = """
import json, os, sys
replies = os.fdopen(int(sys.argv[2]), "w")
for reply in ({"id": None}, "a text", {"id": 1, "exit_code": 0}, {"id": 2, "exit_code": 0}):
    print(json.dumps(reply), file=replies, flush=True)
"""
    with start_warm_python(tmp_path, program) as run:
        for _ in range(3):
            with pytest.raises(pytest.fail.Exception, match="a text.* as the reply to request 0"):
                run("pass", {}, tmp_path, [], ())
