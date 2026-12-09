"""Unit tests for OS file-descriptor isolation in ACP stdio mode (#1221)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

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
@pytest.mark.parametrize("stderr_mode", ["separate", "merged", "closed"])
@pytest.mark.parametrize(
    "log_kind",
    [
        "file",
        "directory",
        "unset",
        pytest.param(
            "fifo", marks=pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFO")
        ),
    ],
)
def test_fd_isolation_blocks_fd1_and_fd0_and_logs_fd2_in_subprocess(
    tmp_path: Path, log_kind: str, stderr_mode: str
) -> None:
    """Direct os.write(1, ...) and inherited-stdout children cannot corrupt the protocol pipe."""
    log_file = tmp_path / "acp_stderr.log"
    if log_kind == "directory":
        log_file.mkdir()
    elif log_kind == "fifo":
        os.mkfifo(log_file, 0o600)
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["TMPDIR"] = str(tmp_path)
    if log_kind == "unset":
        env.pop("CUGA_ACP_STDERR_LOG", None)
    else:
        env["CUGA_ACP_STDERR_LOG"] = str(log_file)

    script = """
import errno
import logging
import os
import subprocess
import sys
from cuga.backend.server.acp.stdio import _diagnostic_logging, _duplicate_stream_on_new_fd, _isolate_stdio_fds

proto_in = _duplicate_stream_on_new_fd(sys.stdin, "rb")
proto_out = _duplicate_stream_on_new_fd(sys.stdout, "wb")
assert proto_in is not None and proto_out is not None

with _diagnostic_logging(), _isolate_stdio_fds():
    # Direct fd 1 write and child process writing to fd 1 must hit /dev/null.
    os.write(1, b"STRAY_FD1_NOISE\\n")
    subprocess.run([sys.executable, "-c", "print('CHILD_FD1_NOISE')"], check=True)
    # Direct fd 0 read must see immediate EOF from /dev/null, not consume protocol stdin.
    assert os.read(0, 64) == b""
    os.write(2, b"STRAY_FD2_DIAG\\n")
    logging.getLogger('cuga.backend.server.acp.stdio').warning('Bounded adapter diagnostic')
    # Protocol streams on duplicated fds remain completely intact.
    incoming = proto_in.readline().strip()
    proto_out.write('{"jsonrpc":"2.0","echo":"' + incoming + '"}\\n')
    proto_out.flush()

proto_in.close()
proto_out.close()
if sys.stderr is None:
    try:
        os.fstat(2)
    except OSError as exc:
        assert exc.errno == errno.EBADF
    else:
        raise AssertionError("stderr should be closed again after isolation")
"""
    command = [sys.executable, "-c", script]
    if stderr_mode == "closed":
        command = ["/bin/sh", "-c", 'exec 2>&-; exec "$@"', "acp-test", *command]
    completed = subprocess.run(
        command,
        input="hello-protocol\n",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if stderr_mode == "merged" else subprocess.PIPE,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == '{"jsonrpc":"2.0","echo":"hello-protocol"}\n'
    assert "STRAY_FD1_NOISE" not in completed.stdout
    assert "CHILD_FD1_NOISE" not in completed.stdout
    assert ("Bounded adapter diagnostic" in (completed.stderr or "")) == (stderr_mode == "separate")
    assert ("ACP stderr log unavailable" in (completed.stderr or "")) == (
        stderr_mode == "separate" and log_kind in ("directory", "fifo")
    )
    assert "STRAY_FD2_DIAG" not in (completed.stderr or "")
    assert not (tmp_path / "cuga-acp-stderr.log").exists()
    if log_kind == "file":
        assert "STRAY_FD2_DIAG" in log_file.read_text(encoding="utf-8")
    default_logs = list(tmp_path.glob(f"cuga-acp-{os.getuid()}/cuga-acp-stderr-*.log"))
    if log_kind == "unset":
        # Without a configured path, raw stderr goes to a private per-user, per-process file.
        assert len(default_logs) == 1
        assert "STRAY_FD2_DIAG" in default_logs[0].read_text(encoding="utf-8")
        assert stat.S_IMODE(default_logs[0].stat().st_mode) == 0o600
        assert stat.S_IMODE(default_logs[0].parent.stat().st_mode) == 0o700
    else:
        assert default_logs == []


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
    # Under pytest fd 0 is often /dev/null, the same file isolation puts there. A pipe
    # on fd 0 makes a missed restore of fd 0 visible.
    stdin_read, stdin_write = os.pipe()
    pytest_stdin = os.dup(0)
    os.dup2(stdin_read, 0)
    os.close(stdin_read)
    original_fds = [os.fstat(fd) for fd in (0, 1, 2)]

    class _FakeAgent:
        async def shutdown(self) -> None:
            called.append("shutdown")
            os.write(1, b"SHUTDOWN_FD1_NOISE\n")
            os.write(2, b"SHUTDOWN_FD2_LOG\n")

    async def fake_streams() -> tuple[object, object]:
        return object(), object()

    async def fake_runtime(agent: object, **kwargs: object) -> None:
        del agent, kwargs
        called.append("runtime")
        os.write(1, b"RUNTIME_FD1_NOISE\n")
        os.write(2, b"RUNTIME_FD2_LOG\n")
        # The open log follows the original file throughout this lifecycle.
        if log_available:
            log_file.rename(tmp_path / "renamed.log")

    def fake_create_agent(_runner: object) -> _FakeAgent:
        called.append("startup")
        assert os.path.samestat(os.stat(os.devnull), os.fstat(1))
        os.write(2, b"STARTUP_FD2_LOG\n")
        return _FakeAgent()

    import cuga.backend.server.acp as acp_pkg

    monkeypatch.setattr(acp_pkg, "create_agent", fake_create_agent)
    monkeypatch.setattr(stdio, "_stdio_streams", fake_streams)
    monkeypatch.setattr(stdio, "_load_runtime", lambda: fake_runtime)

    try:
        status = await stdio.serve()
        restored_fds = [os.fstat(fd) for fd in (0, 1, 2)]
    finally:
        os.dup2(pytest_stdin, 0)
        os.close(pytest_stdin)
        os.close(stdin_write)
    assert status == 0
    assert called == ["startup", "runtime", "shutdown"]
    assert not os.path.samestat(original_fds[0], os.stat(os.devnull))
    assert all(os.path.samestat(original, restored) for original, restored in zip(original_fds, restored_fds))
    if log_available:
        assert not log_file.exists()
        assert (tmp_path / "renamed.log").read_text(encoding="utf-8").splitlines() == [
            "STARTUP_FD2_LOG",
            "RUNTIME_FD2_LOG",
            "SHUTDOWN_FD2_LOG",
        ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_default_log_path_is_private_per_user_and_per_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CUGA_ACP_STDERR_LOG", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    path = stdio._stderr_log_path()

    assert path == tmp_path / f"cuga-acp-{os.getuid()}" / f"cuga-acp-stderr-{os.getpid()}.log"
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
@pytest.mark.parametrize("folder_kind", ["shared", "symlink", "file"])
def test_default_log_path_refuses_a_folder_that_is_not_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, folder_kind: str
) -> None:
    monkeypatch.delenv("CUGA_ACP_STDERR_LOG", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    folder = tmp_path / f"cuga-acp-{os.getuid()}"
    if folder_kind == "shared":
        folder.mkdir()
        folder.chmod(0o755)
    elif folder_kind == "symlink":
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o700)
        folder.symlink_to(target)
    else:
        folder.write_text("")

    with caplog.at_level(logging.WARNING, logger="cuga.backend.server.acp.stdio"):
        assert stdio._stderr_log_path() is None
    assert "not a private directory" in caplog.text
    assert str(folder) in caplog.text


def test_devnull_turns_the_stderr_log_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUGA_ACP_STDERR_LOG", os.devnull)
    assert stdio._stderr_log_path() is None


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="requires O_NOFOLLOW")
def test_open_stderr_log_refuses_a_symbolic_link(tmp_path: Path) -> None:
    target = tmp_path / "target.log"
    target.write_text("")
    link = tmp_path / "link.log"
    link.symlink_to(target)

    with pytest.raises(OSError):
        stdio._open_stderr_log(link)
    assert target.read_text() == ""
