"""Protocol-clean stdio entry point for the inbound CUGA ACP agent."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import errno
import io
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any, Awaitable, Callable, Iterator, TextIO


class _DiscardTextStream:
    """Absorb untrusted library stdout without forwarding payloads to stderr."""

    def write(self, value: str) -> int:
        return len(value)

    def flush(self) -> None:
        return None


class _AcpDiagnosticFilter(logging.Filter):
    """Allow only fixed diagnostics emitted by the ACP adapter itself."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name.startswith("cuga.backend.server.acp")


class _BoundedDiagnosticFormatter(logging.Formatter):
    """Render fixed-shape diagnostics without exception or payload expansion."""

    _LIMIT = 240

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return rendered.replace("\r", " ").replace("\n", " ")[: self._LIMIT]


def configure_logging(stream: TextIO | _DiscardTextStream | None = None) -> None:
    """Install restrictive, bounded stderr diagnostics before heavy imports."""
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    handler.setLevel(logging.WARNING)
    handler.addFilter(_AcpDiagnosticFilter())
    handler.setFormatter(_BoundedDiagnosticFormatter("%(levelname)s %(name)s: %(message)s"))
    root.handlers[:] = [handler]
    # Silence all inherited third-party diagnostics by default: warning records
    # may contain prompts, outputs, credentials, or exception text.
    root.setLevel(logging.CRITICAL + 1)
    # Existing graph loggers include prompt and answer payloads even at WARNING.
    # The ACP process reports only its own fixed diagnostic messages.
    logging.getLogger("cuga").setLevel(logging.CRITICAL + 1)
    logging.getLogger(__name__).setLevel(logging.WARNING)


def _default_stderr_log_path() -> Path | None:
    """A log file for this process in a private per-user folder of the temp directory.

    Returns None when the folder is not a real directory owned by this user with no
    group or other access, so raw stderr never goes to a place another user controls.
    """
    base = Path(tempfile.gettempdir())
    log_name = f"cuga-acp-stderr-{os.getpid()}.log"
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        # On Windows the temp directory already belongs to the user.
        return base / log_name
    uid = getuid()
    folder = base / f"cuga-acp-{uid}"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        info = os.lstat(folder)
        private = stat.S_ISDIR(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o077
    except OSError:
        private = False
    if not private:
        logging.getLogger(__name__).warning(
            "ACP stderr log folder is not a private directory; raw stderr is discarded. Path: %s", folder
        )
        return None
    return folder / log_name


def _stderr_log_path() -> Path | None:
    """Resolve the log file path for fd 2 while the ACP stdio runtime is active.

    ``CUGA_ACP_STDERR_LOG`` names the file; ``os.devnull`` turns the log off.
    Without it, each process logs to its own file in a private per-user folder.
    """
    configured = (os.environ.get("CUGA_ACP_STDERR_LOG") or "").strip()
    if configured == os.devnull:
        return None
    if configured:
        return Path(configured)
    return _default_stderr_log_path()


def _open_stderr_log(path: Path) -> int:
    """Open a regular log file without waiting on a special file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(path)
        if not stat.S_ISREG(mode):
            raise OSError("ACP stderr log path is not a regular file")

    # Guard against a path changing between stat and open. On POSIX, a
    # nonblocking open of a FIFO with no reader fails immediately, and
    # O_NOFOLLOW refuses a symbolic link planted at the path.
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("ACP stderr log path is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _duplicate_fd(fd: int) -> int:
    """Duplicate a descriptor above the stdio slots on POSIX."""
    if os.name == "posix":
        from fcntl import F_DUPFD_CLOEXEC, fcntl

        return fcntl(fd, F_DUPFD_CLOEXEC, 3)
    return os.dup(fd)


def _shares_protocol_stream(fd: int, stdin_fd: int | None, stdout_fd: int | None) -> bool:
    stream_stat = os.fstat(fd)
    return any(
        os.path.samestat(stream_stat, os.fstat(protocol_fd))
        for protocol_fd in (stdin_fd, stdout_fd)
        if protocol_fd is not None
    )


@contextmanager
def _diagnostic_logging() -> Iterator[None]:
    """Keep bounded diagnostics on independent stderr while fd 2 is isolated."""
    stream = None
    try:
        if not _shares_protocol_stream(2, 0, 1):
            stream = os.fdopen(_duplicate_fd(2), "w", encoding="utf-8", errors="replace")
    except OSError:
        pass

    loggers = (logging.getLogger(), logging.getLogger("cuga"), logging.getLogger(__name__))
    handlers = loggers[0].handlers[:]
    levels = tuple(logger.level for logger in loggers)
    try:
        configure_logging(stream if stream is not None else _DiscardTextStream())
        yield
    finally:
        loggers[0].handlers[:] = handlers
        for logger, level in zip(loggers, levels, strict=True):
            logger.setLevel(level)
        if stream is not None:
            stream.close()


def _duplicate_stream_on_new_fd(stream: Any, mode: str) -> Any | None:
    """Duplicate ``stream``'s underlying OS descriptor onto a private non-inheritable fd."""
    try:
        orig_fd = stream.fileno()
    except Exception:
        return None
    dup_fd = _duplicate_fd(orig_fd)
    try:
        raw = os.fdopen(dup_fd, mode, buffering=0)
    except Exception:
        os.close(dup_fd)
        raise
    return io.TextIOWrapper(raw, encoding="utf-8", errors="replace")


@contextmanager
def _isolate_stdio_fds() -> Iterator[None]:
    """Isolate OS fds 0 and 1 and send fd 2 to the stderr log file.

    Protects the ACP JSON-RPC stream against child processes or native extensions
    that write directly to file descriptor 1 (bypassing Python's ``sys.stdout``).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass

    saved: dict[int, int | None] = {}
    try:
        for fd in (0, 1, 2):
            try:
                saved[fd] = _duplicate_fd(fd)
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
                saved[fd] = None

        devnull_fd = os.open(os.devnull, os.O_RDWR)
        try:
            if devnull_fd in saved:
                os.set_inheritable(devnull_fd, True)
            for fd in saved:
                os.dup2(devnull_fd, fd)
        finally:
            # If a stdio slot was closed, open may have filled it directly.
            if devnull_fd not in saved:
                os.close(devnull_fd)

        stderr_log_path = _stderr_log_path()
        if stderr_log_path is not None:
            try:
                log_fd = _open_stderr_log(stderr_log_path)
                try:
                    if _shares_protocol_stream(log_fd, saved[0], saved[1]):
                        raise OSError("ACP stderr log aliases a protocol stream")
                    os.dup2(log_fd, 2)
                finally:
                    os.close(log_fd)
            except OSError as exc:
                # Keep fd 2 on the null sink. Only the bounded handler can reach the editor.
                logging.getLogger(__name__).warning(
                    "ACP stderr log unavailable (%s); raw stderr is discarded. Path: %s",
                    type(exc).__name__,
                    stderr_log_path,
                )

        yield
    finally:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        for fd, orig_copy in saved.items():
            try:
                if orig_copy is None:
                    os.close(fd)
                else:
                    os.dup2(orig_copy, fd)
            except OSError:
                pass
            finally:
                if orig_copy is not None:
                    try:
                        os.close(orig_copy)
                    except OSError:
                        pass


def _load_runtime() -> Callable[..., Awaitable[None]]:
    from acp import run_agent

    return run_agent


async def _stdio_streams() -> tuple[Any, Any]:
    from acp import stdio_streams

    # Bind protocol streams to duplicated fds so redirecting fds 0 and 1
    # afterwards cannot disrupt the JSON-RPC transport.
    proto_in = _duplicate_stream_on_new_fd(sys.stdin, "rb")
    proto_out = _duplicate_stream_on_new_fd(sys.stdout, "wb")
    if proto_in is None or proto_out is None:
        if proto_in is not None:
            proto_in.close()
        if proto_out is not None:
            proto_out.close()
        return await stdio_streams()

    orig_in, orig_out = sys.stdin, sys.stdout
    try:
        sys.stdin = proto_in
        sys.stdout = proto_out
        return await stdio_streams()
    except Exception:
        proto_in.close()
        proto_out.close()
        raise
    finally:
        sys.stdin = orig_in
        sys.stdout = orig_out


async def serve(runner: Any | None = None) -> int:
    """Run one CUGA adapter in the dedicated ACP stdio process."""
    with _diagnostic_logging():
        try:
            reader, writer = await _stdio_streams()
            discard = _DiscardTextStream()
            status = 0
            # The protocol keeps its original pipes for the entire agent lifecycle.
            with _isolate_stdio_fds(), redirect_stdout(discard), redirect_stderr(discard):
                from cuga.backend.server.acp import create_agent

                agent = create_agent(runner)
                try:
                    await _load_runtime()(
                        agent,
                        input_stream=writer,
                        output_stream=reader,
                        use_unstable_protocol=False,
                    )
                finally:
                    try:
                        await agent.shutdown()
                    except Exception as exc:
                        logging.getLogger(__name__).error("ACP stdio cleanup failed (%s)", type(exc).__name__)
                        status = 1
            return status
        except Exception as exc:
            logging.getLogger(__name__).error("ACP stdio startup failed (%s)", type(exc).__name__)
            return 1


def main(runner: Any | None = None) -> int:
    """Synchronous console-script wrapper around :func:`serve`."""
    # Reserve a closed stderr slot before the event loop opens its own descriptors.
    try:
        os.fstat(2)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise
        null_fd = os.open(os.devnull, os.O_WRONLY)
        if null_fd != 2:
            try:
                os.dup2(null_fd, 2)
            finally:
                os.close(null_fd)
        restore_closed_stderr = True
    else:
        restore_closed_stderr = False

    try:
        return asyncio.run(serve(runner=runner))
    except KeyboardInterrupt:
        return 130
    finally:
        if restore_closed_stderr:
            os.close(2)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
