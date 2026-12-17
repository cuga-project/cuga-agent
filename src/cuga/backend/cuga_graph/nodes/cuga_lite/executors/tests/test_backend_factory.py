"""The single place that decides which sandbox holds the workspace.

Answering this per call site is how the halves drift: the mode that runs
generated Python in a sandbox has to put the files there too, or the agent
writes a file it cannot read back.
"""

from __future__ import annotations

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import connection
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd.filesystem_backend import (
    ExecdFilesystemBackend,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem import factory
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem.backends import (
    HostWorkspaceBackend,
    RemoteSandboxBackend,
)
from cuga.config import settings

pytestmark = pytest.mark.unit


@pytest.fixture
def mode(monkeypatch):
    def _set(sandbox):
        monkeypatch.setattr(settings.execution, "sandbox", sandbox)
        # The runtime toggle overrides execution.sandbox; pin it so other tests cannot leak execd in.
        monkeypatch.setattr(connection, "is_enabled", lambda: sandbox == "execd")

    return _set


def test_execd_selects_the_execd_backend(mode):
    mode("execd")
    assert factory.workspace_is_sandbox_backed() is True
    assert isinstance(factory.sandbox_workspace_backend("t1"), ExecdFilesystemBackend)


def test_opensandbox_alone_selects_the_server_backend(mode):
    """execution.sandbox = "opensandbox" is enough; there is no separate OpenSandbox flag."""
    mode("opensandbox")
    assert factory.workspace_is_sandbox_backed() is True
    assert isinstance(factory.workspace_backend("t1"), RemoteSandboxBackend)


@pytest.mark.parametrize("sandbox", ["native", "local"])
def test_host_modes_are_not_sandbox_backed(mode, sandbox):
    mode(sandbox)
    assert factory.workspace_is_sandbox_backed() is False
    assert isinstance(factory.workspace_backend("t1"), HostWorkspaceBackend)


def test_e2b_does_not_get_the_opensandbox_workspace(mode):
    """The bug fix: e2b used to get an OpenSandbox workspace when the OpenSandbox flag was on.

    There is no E2B workspace backend, so the files stay on the host.
    """
    mode("e2b")
    assert factory.workspace_is_sandbox_backed() is False
    assert isinstance(factory.workspace_backend("t1"), HostWorkspaceBackend)


@pytest.mark.parametrize("method", ["walk", "read_bytes", "remove_tree", "preview_text"])
def test_both_sandbox_backends_answer_the_workspace_api(method):
    """The workspace API calls these on whichever backend it is handed."""
    assert callable(getattr(RemoteSandboxBackend, method))
    assert callable(getattr(ExecdFilesystemBackend, method))
