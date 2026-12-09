import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.run_output import (
    format_run_command_output,
    is_grep_or_rg_command,
    resolve_run_command_timeout,
)

pytestmark = pytest.mark.unit


def test_format_run_command_output_merges_stderr_and_adds_exit_code() -> None:
    out = format_run_command_output("oops", "detail", returncode=2)
    assert out == "oops\ndetail\n(exit code 2)"


def test_format_run_command_output_merges_stderr_on_success() -> None:
    out = format_run_command_output("line1\n", "warn1\n", returncode=0)
    assert out == "line1\nwarn1\n"


def test_format_run_command_output_empty_stdout() -> None:
    assert format_run_command_output("", "", returncode=0) == "(command completed with no output)"


def test_format_run_command_output_nonzero_without_output() -> None:
    assert format_run_command_output("", returncode=1, cmd="false") == "(exit code 1)"


def test_format_run_command_output_grep_and_rg_no_matches() -> None:
    assert format_run_command_output("", returncode=1, cmd="grep needle file.txt") == "no matches"
    assert format_run_command_output("", returncode=1, cmd="rg -n needle src/") == "no matches"
    assert format_run_command_output("", returncode=1, cmd="cat file.txt | grep needle") == "no matches"
    assert format_run_command_output("", returncode=1, cmd="LANG=C /usr/bin/grep needle f") == "no matches"
    # Exit code 2 is an error (e.g. missing file), not "no matches"
    out = format_run_command_output("grep: missing: No such file\n", returncode=2, cmd="grep x missing")
    assert out == "grep: missing: No such file\n(exit code 2)"


@pytest.mark.parametrize(
    "cmd",
    [
        "rg 'alpha|beta' sample.txt",
        "grep ';' sample.txt",
        r"rg alpha\|beta sample.txt",
        r"grep alpha\;beta sample.txt",
        """cat "sample|name.txt" | LANG=C /usr/bin/grep "alpha;beta";""",
        "cat sample.txt |& rg 'alpha|beta'",
        "grep -E 'alpha|beta' sample.txt # comment with a | separator",
        "grep -F alpha#beta sample.txt # comment\n",
        "grep -F '#not-a-comment\nalpha' sample.txt",
    ],
)
def test_no_match_search_respects_quotes_escapes_and_pipelines(cmd: str) -> None:
    assert format_run_command_output("", returncode=1, cmd=cmd) == "no matches"


@pytest.mark.parametrize(
    "cmd",
    [
        "false 'alpha | grep needle'",
        r"false alpha\|grep needle",
        "rg 'alpha|beta' sample.txt; false",
        "rg 'alpha|beta' sample.txt\nfalse",
        "grep -F alpha#beta sample.txt; false",
        "false # comment with | grep needle",
        "false && grep needle sample.txt",
        "true || false && grep needle sample.txt",
        "exit 1; grep needle sample.txt",
        "exit 1\ngrep needle sample.txt",
        "true\ngrep -E 'alpha|beta' sample.txt",
    ],
)
def test_non_search_failures_with_grep_text_keep_exit_code(cmd: str) -> None:
    assert format_run_command_output("", returncode=1, cmd=cmd) == "(exit code 1)"


def test_format_run_command_output_preserves_partial_output_on_timeout() -> None:
    assert (
        format_run_command_output("partial line\n", timed_out=True, timeout=5.0)
        == "partial line\n(command timed out after 5s)"
    )
    assert format_run_command_output("", timed_out=True, timeout=1.5) == "(command timed out after 1.5s)"


def test_is_grep_or_rg_command() -> None:
    assert is_grep_or_rg_command("grep foo bar")
    assert is_grep_or_rg_command("rg foo")
    assert not is_grep_or_rg_command("cd dir && rg foo")
    assert not is_grep_or_rg_command("grep foo bar; echo done")
    assert not is_grep_or_rg_command("python script.py")


def test_backend_error_is_not_an_exit_code_or_search_result() -> None:
    assert (
        format_run_command_output("started\n", cmd="grep needle file.txt", backend_error="session is busy")
        == "started\n[run_command error] session is busy"
    )
    assert (
        format_run_command_output("", cmd="grep needle file.txt", backend_error="session is busy")
        == "[run_command error] session is busy"
    )


def test_resolve_run_command_timeout_clamps_to_max() -> None:
    assert resolve_run_command_timeout(None, default_timeout=60, max_timeout=120) == 60.0
    assert resolve_run_command_timeout(30, default_timeout=60, max_timeout=120) == 30.0
    assert resolve_run_command_timeout(999, default_timeout=60, max_timeout=120) == 120.0
    assert resolve_run_command_timeout(0, default_timeout=60, max_timeout=120) == 60.0
    assert resolve_run_command_timeout(-5, default_timeout=60, max_timeout=120) == 60.0
