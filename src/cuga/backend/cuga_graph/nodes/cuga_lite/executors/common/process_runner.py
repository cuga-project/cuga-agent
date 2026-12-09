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


def _signal_process_group(proc: asyncio.subprocess.Process, *, force: bool = False) -> None:
    """Request termination or a forced kill using the platform's process API."""
    if sys.platform == "win32":
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
        except (ProcessLookupError, OSError):
            pass
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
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
) -> None:
    """Stop ``proc`` and its entire process group: SIGTERM, wait grace, then SIGKILL.

    Always signals the process group even if the leader shell has already exited,
    because backgrounded child processes can outlive the leader.
    """
    _signal_process_group(proc)
    grace = max(0.0, float(kill_grace_s))

    async def _wait_for_group_exit() -> None:
        await proc.wait()
        if sys.platform == "win32":
            return
        # The leader and its output can both be gone while another group member runs.
        while True:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            await asyncio.sleep(0.05)

    try:
        await asyncio.wait_for(_wait_for_group_exit(), timeout=grace)
    except asyncio.TimeoutError:
        _signal_process_group(proc, force=True)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
    except asyncio.CancelledError:
        _signal_process_group(proc, force=True)
        raise


async def run_subprocess(
    command: Union[str, Sequence[str]],
    *,
    shell: bool = False,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    timeout: float = 120.0,
    kill_grace_s: float = 1.0,
    merge_stderr: bool = True,
) -> tuple[str, str, int, bool]:
    """Run a command in its own process group with stdin closed.

    Returns ``(stdout, stderr, returncode, timed_out)``. With ``merge_stderr`` the
    command writes stderr into the stdout pipe and ``stderr`` is empty.

    - Partial output written before a timeout is preserved and returned.
    - On timeout or ``asyncio.CancelledError``, the process group is stopped on
      POSIX. On Windows, the child is stopped through the subprocess API.
    """
    spawn_kwargs: dict = {
        "cwd": cwd,
        "env": env,
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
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
        spawn = asyncio.create_subprocess_shell(command, **spawn_kwargs)
    else:
        if isinstance(command, str):
            raise TypeError("command must be a sequence of args when shell=False")
        spawn = asyncio.create_subprocess_exec(*command, **spawn_kwargs)

    # The OS may start the leader before asyncio returns its handle. Keep that
    # handle available for process-group cleanup if cancellation arrives during spawn.
    spawn_task = asyncio.create_task(spawn)
    spawn_cancelled = None
    while True:
        try:
            proc = await asyncio.shield(spawn_task)
            break
        except asyncio.CancelledError as exc:
            if spawn_task.cancelled():
                raise
            spawn_cancelled = exc
        except Exception:
            if spawn_cancelled is not None:
                raise spawn_cancelled from None
            raise

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    async def _read(stream: Optional[asyncio.StreamReader], chunks: list[bytes]) -> None:
        if stream is None:
            return
        while True:
            data = await stream.read(65536)
            if not data:
                break
            chunks.append(data)

    readers = [asyncio.create_task(_read(proc.stdout, out_chunks))]
    if not merge_stderr:
        readers.append(asyncio.create_task(_read(proc.stderr, err_chunks)))

    async def _run_to_completion() -> None:
        # Shielded, so a timeout stops the wait but the readers keep collecting output.
        await asyncio.shield(asyncio.gather(*readers))
        await proc.wait()

    try:
        if spawn_cancelled is not None:
            raise spawn_cancelled
        await asyncio.wait_for(_run_to_completion(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        try:
            await terminate_process_group(proc, kill_grace_s=kill_grace_s)
            await asyncio.wait(set(readers), timeout=0.5)
        finally:
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return (
            b"".join(out_chunks).decode("utf-8", errors="replace"),
            b"".join(err_chunks).decode("utf-8", errors="replace"),
            -1,
            True,
        )

    return (
        b"".join(out_chunks).decode("utf-8", errors="replace"),
        b"".join(err_chunks).decode("utf-8", errors="replace"),
        proc.returncode or 0,
        False,
    )


async def run_subprocess_merged(
    command: Union[str, Sequence[str]],
    *,
    shell: bool = False,
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    timeout: float = 120.0,
    kill_grace_s: float = 1.0,
) -> tuple[str, int, bool]:
    """``run_subprocess`` with stderr merged into stdout: ``(output, returncode, timed_out)``."""
    output, _, returncode, timed_out = await run_subprocess(
        command, shell=shell, cwd=cwd, env=env, timeout=timeout, kill_grace_s=kill_grace_s
    )
    return output, returncode, timed_out
