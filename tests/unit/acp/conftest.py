"""Keep the default ACP stderr logs of these tests inside each test's temp folder."""

from __future__ import annotations

from pathlib import Path
import tempfile

import pytest


@pytest.fixture(autouse=True)
def _acp_stderr_logs_in_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # In-process servers read tempfile.tempdir; child processes read TMPDIR.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
