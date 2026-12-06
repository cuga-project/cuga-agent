"""Protocol-clean stdio entry point for the inbound CUGA ACP agent."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any, Awaitable, Callable, Iterator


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


def configure_logging() -> None:
    """Install restrictive, bounded stderr diagnostics before heavy imports."""
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr)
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


def _stderr_log_path() -> Path:
    """Resolve the log file path for fd 2 while the ACP stdio runtime is active."""
    configured = (os.environ.get("CUGA_ACP_STDERR_LOG") or "").strip()
    if configured:
        return Path(configured)
    return Path(tempfile.gettempdir()) / "cuga-acp-stderr.log"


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
    # nonblocking open of a FIFO with no reader fails immediately.
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("ACP stderr log path is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _duplicate_stream_on_new_fd(stream: Any, mode: str) -> Any | None:
    """Duplicate ``stream``'s underlying OS descriptor onto a private non-inheritable fd."""
    try:
        orig_fd = stream.fileno()
    except Exception:
        return None
    dup_fd = os.dup(orig_fd)
    try:
        raw = os.fdopen(dup_fd, mode, buffering=0)
    except Exception:
        os.close(dup_fd)
        raise
    return io.TextIOWrapper(raw, encoding="utf-8", errors="replace")


@contextmanager
def _isolate_stdio_fds(stderr_log_path: Path | None = None) -> Iterator[None]:
    """Isolate OS fds 0 and 1 and send fd 2 to a log file when available.

    Protects the ACP JSON-RPC stream against child processes or native extensions
    that write directly to file descriptor 1 (bypassing Python's ``sys.stdout``).
    """
    saved: dict[int, int] = {}
    for fd in (0, 1, 2):
        try:
            saved[fd] = os.dup(fd)
        except OSError:
            pass

    if not saved:
        yield
        return

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass

    try:
        devnull_fd = os.open(os.devnull, os.O_RDWR)
        try:
            if 0 in saved:
                os.dup2(devnull_fd, 0)
            if 1 in saved:
                os.dup2(devnull_fd, 1)
            if 2 in saved:
                try:
                    log_fd = _open_stderr_log(stderr_log_path or _stderr_log_path())
                except OSError as exc:
                    logging.getLogger(__name__).warning("ACP stderr log unavailable (%s)", type(exc).__name__)
                    os.dup2(devnull_fd, 2)
                else:
                    try:
                        os.dup2(log_fd, 2)
                    finally:
                        os.close(log_fd)
        finally:
            os.close(devnull_fd)

        yield
    finally:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        for fd, orig_copy in saved.items():
            try:
                os.dup2(orig_copy, fd)
            except OSError:
                pass
            finally:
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
    """Run one injected or production CUGA adapter over SDK-managed stdio."""
    configure_logging()
    agent: Any | None = None
    status = 0
    primary_cancelled = False
    try:
        from cuga.backend.server.acp import create_agent

        # Bind protocol streams to duplicated descriptors first, then isolate
        # both OS file descriptors (0/1 -> /dev/null, 2 -> log file) and Python
        # stdio streams so neither stray prints nor direct fd writes corrupt JSON-RPC.
        reader, writer = await _stdio_streams()
        agent = create_agent(runner)
        runtime = _load_runtime()
        discard = _DiscardTextStream()
        with _isolate_stdio_fds(), redirect_stdout(discard), redirect_stderr(discard):
            await runtime(
                agent,
                input_stream=writer,
                output_stream=reader,
                use_unstable_protocol=False,
            )
    except asyncio.CancelledError:
        primary_cancelled = True
    except Exception as exc:
        logging.getLogger(__name__).error("ACP stdio startup failed (%s)", type(exc).__name__)
        status = 1
    finally:
        if agent is not None:
            try:
                discard = _DiscardTextStream()
                with _isolate_stdio_fds(), redirect_stdout(discard), redirect_stderr(discard):
                    await agent.shutdown()
            except asyncio.CancelledError:
                primary_cancelled = True
            except Exception as exc:
                logging.getLogger(__name__).error("ACP stdio cleanup failed (%s)", type(exc).__name__)
                status = 1
    if primary_cancelled:
        raise asyncio.CancelledError
    return status


def main(runner: Any | None = None) -> int:
    """Synchronous console-script wrapper around :func:`serve`."""
    try:
        return asyncio.run(serve(runner=runner))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
