"""Unit tests for OS file-descriptor isolation in ACP stdio mode (#1221)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cuga.backend.server.acp import stdio

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_logging_state():
    root = logging.getLogger()
    cuga_logger = logging.getLogger("cuga")
    stdio_logger = logging.getLogger("cuga.backend.server.acp.stdio")
    handlers = root.handlers[:]
    levels = (root.level, cuga_logger.level, stdio_logger.level)
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(levels[0])
        cuga_logger.setLevel(levels[1])
        stdio_logger.setLevel(levels[2])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fd semantics")
@pytest.mark.parametrize(
    "log_kind",
    [
        "file",
        "directory",
        pytest.param(
            "fifo", marks=pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFO")
        ),
    ],
)
def test_fd_isolation_blocks_fd1_and_fd0_and_logs_fd2_in_subprocess(tmp_path: Path, log_kind: str) -> None:
    """Direct os.write(1, ...) and inherited-stdout children cannot corrupt the protocol pipe."""
    log_file = tmp_path / "acp_stderr.log"
    if log_kind == "directory":
        log_file.mkdir()
    elif log_kind == "fifo":
        os.mkfifo(log_file, 0o600)
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["CUGA_ACP_STDERR_LOG"] = str(log_file)

    script = """
import os
import subprocess
import sys
from cuga.backend.server.acp.stdio import _duplicate_stream_on_new_fd, _isolate_stdio_fds

proto_in = _duplicate_stream_on_new_fd(sys.stdin, "rb")
proto_out = _duplicate_stream_on_new_fd(sys.stdout, "wb")
assert proto_in is not None and proto_out is not None

with _isolate_stdio_fds():
    # Direct fd 1 write and child process writing to fd 1 must hit /dev/null.
    os.write(1, b"STRAY_FD1_NOISE\\n")
    subprocess.run([sys.executable, "-c", "print('CHILD_FD1_NOISE')"], check=True)
    # Direct fd 0 read must see immediate EOF from /dev/null, not consume protocol stdin.
    assert os.read(0, 64) == b""
    # Direct fd 2 write must go to the stderr log file, not the parent stderr pipe.
    os.write(2, b"STRAY_FD2_DIAG\\n")
    # Protocol streams on duplicated fds remain completely intact.
    incoming = proto_in.readline().strip()
    proto_out.write('{"jsonrpc":"2.0","echo":"' + incoming + '"}\\n')
    proto_out.flush()

proto_in.close()
proto_out.close()
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        input="hello-protocol\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == '{"jsonrpc":"2.0","echo":"hello-protocol"}\n'
    assert "STRAY_FD1_NOISE" not in completed.stdout
    assert "CHILD_FD1_NOISE" not in completed.stdout
    assert "STRAY_FD2_DIAG" not in completed.stderr
    if log_kind == "file":
        assert "STRAY_FD2_DIAG" in log_file.read_text(encoding="utf-8")
    else:
        assert "ACP stderr log unavailable" in completed.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fd semantics")
@pytest.mark.parametrize("log_available", [True, False], ids=["log-file", "unavailable-log"])
@pytest.mark.asyncio
async def test_serve_isolates_fd1_and_restores_fds_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_available: bool
) -> None:
    log_file = tmp_path / "serve_stderr.log"
    if not log_available:
        log_file.mkdir()
    monkeypatch.setenv("CUGA_ACP_STDERR_LOG", str(log_file))
    called: list[str] = []

    class _FakeAgent:
        async def shutdown(self) -> None:
            called.append("shutdown")
            os.write(1, b"SHUTDOWN_FD1_NOISE\n")

    async def fake_streams() -> tuple[object, object]:
        return object(), object()

    async def fake_runtime(agent: object, **kwargs: object) -> None:
        del agent, kwargs
        called.append("runtime")
        os.write(1, b"RUNTIME_FD1_NOISE\n")
        os.write(2, b"RUNTIME_FD2_LOG\n")

    import cuga.backend.server.acp as acp_pkg

    monkeypatch.setattr(acp_pkg, "create_agent", lambda _runner=None: _FakeAgent())
    monkeypatch.setattr(stdio, "_stdio_streams", fake_streams)
    monkeypatch.setattr(stdio, "_load_runtime", lambda: fake_runtime)

    status = await stdio.serve()
    assert status == 0
    assert called == ["runtime", "shutdown"]
    if log_available:
        assert "RUNTIME_FD2_LOG" in log_file.read_text(encoding="utf-8")
