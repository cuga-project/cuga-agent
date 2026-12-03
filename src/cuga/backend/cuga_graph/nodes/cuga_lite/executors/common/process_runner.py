"""Shared subprocess runner with process-group cleanup and merged output.

Used directly by the local and native executors on the host, and sent as source
to the execd kernel via ``kernel_templates._kernel_function`` so all three
executors share one process-group termination implementation.
"""

import asyncio
import os
import signal
import subprocess
import sys
from typing import Optional, Sequence, Union


def _signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    """Send ``sig`` to ``proc``'s process group (best-effort)."""
    if sys.platform == "win32":
        try:
            if sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        except (ProcessLookupError, OSError):
            pass
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


async def terminate_process_group(
    proc: asyncio.subprocess.Process,
    *,
    kill_grace_s: float = 1.0,
    reader_task: Optional[asyncio.Task] = None,
) -> None:
    """Stop ``proc`` and its entire process group: SIGTERM, wait grace, then SIGKILL.

    Always signals the process group even if the leader shell has already exited,
    because backgrounded child processes may still be alive and holding stdout open.
    """
    _signal_process_group(proc, signal.SIGTERM)
    grace = max(0.0, float(kill_grace_s))

    async def _wait_exit() -> None:
        await proc.wait()
        if reader_task is not None and not reader_task.done():
            await asyncio.wait({reader_task})

    needs_kill = False
    if grace > 0.0:
        try:
            await asyncio.wait_for(_wait_exit(), timeout=grace)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            needs_kill = True
    else:
        needs_kill = proc.returncode is None or (reader_task is not None and not reader_task.done())

    if needs_kill:
        _signal_process_group(proc, signal.SIGKILL)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass


async def run_subprocess_merged(
    command: Union[str, Sequence[str]],
    *,
    shell: bool = False,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    timeout: float = 120.0,
    kill_grace_s: float = 1.0,
) -> tuple[str, int, bool]:
    """Run a command in its own process group with stdin closed and stderr merged into stdout.

    Returns ``(output_text, returncode, timed_out)``.

    - Partial output written before a timeout is preserved and returned.
    - On timeout or ``asyncio.CancelledError``, the entire process group receives
      ``SIGTERM``, waits ``kill_grace_s`` seconds, and then receives ``SIGKILL``.
    """
    spawn_kwargs: dict = {
        "cwd": cwd,
        "env": env,
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
    }
    if sys.platform == "win32":
        create_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if create_new_group:
            spawn_kwargs["creationflags"] = create_new_group
    else:
        spawn_kwargs["start_new_session"] = True

    if shell:
        if not isinstance(command, str):
            raise TypeError("command must be a str when shell=True")
        proc = await asyncio.create_subprocess_shell(command, **spawn_kwargs)
    else:
        if isinstance(command, str):
            raise TypeError("command must be a sequence of args when shell=False")
        proc = await asyncio.create_subprocess_exec(*command, **spawn_kwargs)

    chunks: list[bytes] = []

    async def _read_output() -> None:
        if proc.stdout is None:
            return
        while True:
            data = await proc.stdout.read(65536)
            if not data:
                break
            chunks.append(data)

    reader = asyncio.create_task(_read_output())

    async def _run_to_completion() -> None:
        await reader
        await proc.wait()

    try:
        await asyncio.wait_for(_run_to_completion(), timeout=timeout)
    except asyncio.TimeoutError:
        await terminate_process_group(proc, kill_grace_s=kill_grace_s, reader_task=reader)
        if not reader.done():
            try:
                await asyncio.wait_for(reader, timeout=0.5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                reader.cancel()
                try:
                    await reader
                except BaseException:
                    pass
        partial = b"".join(chunks).decode("utf-8", errors="replace")
        return partial, -1, True
    except asyncio.CancelledError:
        await terminate_process_group(proc, kill_grace_s=kill_grace_s, reader_task=reader)
        if not reader.done():
            reader.cancel()
            try:
                await reader
            except BaseException:
                pass
        raise

    output = b"".join(chunks).decode("utf-8", errors="replace")
    return output, proc.returncode or 0, False
