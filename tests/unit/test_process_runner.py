"""Unit tests for process-group lifecycle, cancellation, and run_command result shape (#1217)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shlex
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.process_runner import (
    run_subprocess_merged,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common import process_runner
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd.kernel_templates import (
    shell_tool_code,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.local import (
    local_sandbox_executor as _lse,
)

pytestmark = pytest.mark.unit


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _fake_venv_python(workspace_root: Path) -> Path:
    if sys.platform == "win32":
        py = workspace_root / ".venv" / "Scripts" / "python.exe"
    else:
        py = workspace_root / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("#!/bin/sh\nexit 0\n")
    py.chmod(0o755)
    return py


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_timeout_kills_process_group_and_keeps_partial_output(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    cmd = f"echo before-timeout; sleep 60 & echo $! > {pid_file}; sleep 60"

    output, rc, timed_out = await run_subprocess_merged(
        ["/bin/sh", "-c", cmd],
        shell=False,
        cwd=str(tmp_path),
        timeout=0.3,
        kill_grace_s=0.1,
    )

    assert timed_out is True
    assert rc == -1
    assert "before-timeout" in output
    child_pid = int(pid_file.read_text().strip())
    # Give OS a brief moment to reap the killed child.
    deadline = time.monotonic() + 2.0
    while _pid_alive(child_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _pid_alive(child_pid), f"Child process {child_pid} leaked after timeout"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_cancellation_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    cmd = f"sleep 60 & echo $! > {pid_file}; sleep 60"

    task = asyncio.create_task(
        run_subprocess_merged(
            ["/bin/sh", "-c", cmd],
            shell=False,
            cwd=str(tmp_path),
            timeout=30.0,
            kill_grace_s=0.1,
        )
    )
    deadline = time.monotonic() + 3.0
    while not pid_file.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert pid_file.exists()
    child_pid = int(pid_file.read_text().strip())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    deadline = time.monotonic() + 2.0
    while _pid_alive(child_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _pid_alive(child_pid), f"Child process {child_pid} leaked after cancellation"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.asyncio
async def test_sigterm_ignored_escalates_to_sigkill(tmp_path: Path) -> None:
    pid_file = tmp_path / "stubborn.pid"
    cmd = f"trap '' TERM; echo $$ > {pid_file}; echo stubborn; while true; do sleep 1; done"

    started = time.monotonic()
    output, _rc, timed_out = await run_subprocess_merged(
        ["/bin/sh", "-c", cmd],
        shell=False,
        cwd=str(tmp_path),
        timeout=0.3,
        kill_grace_s=0.2,
    )
    elapsed = time.monotonic() - started

    assert timed_out is True
    assert "stubborn" in output
    assert elapsed < 3.0
    child_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    while _pid_alive(child_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _pid_alive(child_pid)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancellation"])
@pytest.mark.asyncio
async def test_cleanup_escalates_after_leader_and_output_exit(tmp_path: Path, cancel: bool) -> None:
    child = """
from pathlib import Path
import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path('ready').touch()
for _ in range(400):
    if Path('release').exists():
        Path('child-survived').touch()
        break
    time.sleep(0.01)
"""
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(child)} >/dev/null 2>&1 & wait"
    task = asyncio.create_task(
        run_subprocess_merged(cmd, shell=True, cwd=str(tmp_path), timeout=2.0, kill_grace_s=0.1)
    )
    release = tmp_path / "release"
    try:
        async with asyncio.timeout(1.5):
            while not (tmp_path / "ready").exists():
                await asyncio.sleep(0.01)

        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task)[2] is True

        release.touch()
        await asyncio.sleep(0.2)
        assert not (tmp_path / "child-survived").exists()
    finally:
        release.touch()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_cancellation_during_spawn_cleans_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = """
from pathlib import Path
import time

Path('ready').touch()
for _ in range(400):
    if Path('release').exists():
        Path('child-survived').touch()
        break
    time.sleep(0.01)
"""
    loop = asyncio.get_running_loop()
    connect_read_pipe = loop.connect_read_pipe
    resume_spawn = asyncio.Event()

    async def pause_pipe_setup(protocol_factory, pipe):
        await resume_spawn.wait()
        return await connect_read_pipe(protocol_factory, pipe)

    monkeypatch.setattr(loop, "connect_read_pipe", pause_pipe_setup)
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(child)} >/dev/null 2>&1 & wait"
    task = asyncio.create_task(run_subprocess_merged(cmd, shell=True, cwd=str(tmp_path), kill_grace_s=0.1))
    release = tmp_path / "release"
    try:
        async with asyncio.timeout(2):
            while not (tmp_path / "ready").exists():
                await asyncio.sleep(0.01)

        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        resume_spawn.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        release.touch()
        await asyncio.sleep(0.2)
        assert not (tmp_path / "child-survived").exists()
    finally:
        resume_spawn.set()
        release.touch()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_windows_escalation_uses_subprocess_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    exited = asyncio.Event()

    def kill() -> None:
        calls.append("kill")
        exited.set()

    proc = SimpleNamespace(terminate=lambda: calls.append("terminate"), kill=kill, wait=exited.wait)
    monkeypatch.setattr(process_runner, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process_runner, "signal", SimpleNamespace(SIGTERM=signal.SIGTERM))

    await process_runner.terminate_process_group(proc, kill_grace_s=0.01)

    assert calls == ["terminate", "kill"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_stdin_is_closed_devnull(tmp_path: Path) -> None:
    started = time.monotonic()
    output, rc, timed_out = await run_subprocess_merged(
        ["/bin/sh", "-c", "cat"],
        shell=False,
        cwd=str(tmp_path),
        timeout=5.0,
        kill_grace_s=0.1,
    )
    assert not timed_out
    assert rc == 0
    assert output == ""
    assert time.monotonic() - started < 2.0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_local_executor_env_bytecode_grep_and_per_call_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    thread_root = _lse.local_thread_workspace_root("thread-1217")
    thread_root.mkdir(parents=True, exist_ok=True)
    _fake_venv_python(thread_root)
    (thread_root / "sample.txt").write_text("hello world\n")

    from cuga.config import settings

    monkeypatch.setattr(settings.advanced_features, "run_command_merged_output", True, raising=False)
    executor = _lse.LocalSandboxExecutor()
    env = executor._command_env(thread_root, thread_root / ".venv")
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"

    run = executor.create_run_command_tool("thread-1217")

    # grep with no matches -> "no matches"
    assert await run("grep nonexistent sample.txt") == "no matches"

    # non-zero exit always adds exit code line
    assert await run("false") == "(exit code 1)"

    # per-call timeout keeps partial output
    out = await run("echo started; sleep 10", timeout=1)
    assert "started" in out
    assert "(command timed out after 1s)" in out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_execd_kernel_shell_shares_timeout_clamp_and_grep_no_matches(tmp_path: Path) -> None:
    (tmp_path / "data.txt").write_text("alpha\n")
    kernel: dict = {}
    exec(
        shell_tool_code(str(tmp_path), timeout=2, max_timeout=1, kill_grace_s=0.1, merged_output=True), kernel
    )

    assert await kernel["run_command"]("grep missing data.txt") == "no matches"

    # Requesting timeout=999 is clamped to max_timeout=1
    started = time.monotonic()
    out = await kernel["run_command"]("echo hi; sleep 10", timeout=999)
    assert time.monotonic() - started < 4.0
    assert "hi" in out
    assert "(command timed out after 1s)" in out


def test_run_command_settings_defaults() -> None:
    from cuga.config import settings

    assert settings.advanced_features.run_command_default_timeout == 120
    assert settings.advanced_features.run_command_max_timeout == 120
    assert settings.advanced_features.run_command_kill_grace_s == 1.0
    assert settings.advanced_features.run_command_merged_output is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_run_subprocess_keeps_streams_apart_when_not_merged() -> None:
    result = await process_runner.run_subprocess(
        ["/bin/sh", "-c", "echo out; echo err >&2; exit 4"], merge_stderr=False, timeout=5
    )
    assert result == ("out\n", "err\n", 4, False)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_local_default_output_keeps_the_prompt_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off by default: stdout on success, a [stderr] block on failure, no timeout argument."""
    from cuga.config import settings

    monkeypatch.setattr(settings.advanced_features, "run_command_merged_output", False, raising=False)
    monkeypatch.chdir(tmp_path)
    thread_root = _lse.local_thread_workspace_root("thread-default")
    thread_root.mkdir(parents=True, exist_ok=True)
    _fake_venv_python(thread_root)
    (thread_root / "sample.txt").write_text("hello world\n")

    run = _lse.LocalSandboxExecutor().create_run_command_tool("thread-default")
    assert "timeout" not in inspect.signature(run).parameters

    # A warning on stderr must not break JSON on stdout (#366): the prompt's recipe still parses it.
    out = await run("echo 'DeprecationWarning: old api' >&2; echo '{\"ok\": true}'")
    assert json.loads(out.split("\n[stderr]\n", 1)[0].strip()) == {"ok": True}
    assert "DeprecationWarning" not in out

    assert await run("grep nonexistent sample.txt") == "\n[stderr]\n(exit code 1)"
    assert await run("echo partial; echo boom >&2; exit 3") == "partial\n\n[stderr]\nboom\n(exit code 3)"


def test_run_command_block_cap_leaves_five_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    from cuga.config import settings
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.run_output import run_command_block_cap

    monkeypatch.setattr(settings.advanced_features, "sandbox_execution_timeout", 30, raising=False)
    assert run_command_block_cap() == 25.0
    monkeypatch.setattr(settings.advanced_features, "sandbox_execution_timeout", 6, raising=False)
    assert run_command_block_cap() == 5.0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_local_command_stops_before_the_code_block_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command's own timeout fires first, so its output reaches the model."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_lse, "run_command_block_cap", lambda: 1.0)
    thread_root = _lse.local_thread_workspace_root("thread-cap")
    thread_root.mkdir(parents=True, exist_ok=True)
    _fake_venv_python(thread_root)

    run = _lse.LocalSandboxExecutor().create_run_command_tool("thread-cap")
    started = time.monotonic()
    out = await run("echo started; sleep 30")
    assert time.monotonic() - started < 5.0
    assert out.startswith("started\n")
    assert "(command timed out after 1s)" in out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell idioms")
@pytest.mark.asyncio
async def test_execd_kernel_default_output_keeps_the_prompt_contract(tmp_path: Path) -> None:
    (tmp_path / "data.txt").write_text("alpha\n")
    kernel: dict = {}
    exec(shell_tool_code(str(tmp_path), timeout=2, max_timeout=2, kill_grace_s=0.1), kernel)

    assert await kernel["run_command"]("grep missing data.txt") == "\n[stderr]\n(exit code 1)"
    assert await kernel["run_command"]("echo warn >&2; echo '{\"ok\": true}'") == '{"ok": true}\n'
