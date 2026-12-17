"""Unit tests for the three-backend ExecutionPlan / ExecutionRouter.

``ExecutionRouter.resolve`` is the only place that decides the python, shell
and filesystem backends. ``execution.sandbox`` picks where shell, filesystem
tools and the workspace run; ``execution.python_backend`` (``""`` = unset)
picks where Python runs.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import (
    ExecutionPlan,
    ExecutionRouter,
    split_execution_note,
)

pytestmark = pytest.mark.unit


def _settings(*, sandbox="native", **advanced) -> SimpleNamespace:
    defaults = dict(enable_shell_tool=False, enable_filesystem_tools=False)
    defaults.update(advanced)
    return SimpleNamespace(
        advanced_features=SimpleNamespace(**defaults),
        execution=SimpleNamespace(sandbox=sandbox),
    )


def _settings_with_execution(
    *,
    python_backend="",
    shell_backend=None,
    filesystem_backend="",
    workspace_root="",
    sandbox="native",
    **advanced,
) -> SimpleNamespace:
    """Settings that also carry the declared ``execution.*`` axes ("" = unset)."""
    base = _settings(sandbox=sandbox, **advanced)
    base.execution = SimpleNamespace(
        sandbox=sandbox,
        python_backend=python_backend,
        shell_backend=shell_backend,
        filesystem_backend=filesystem_backend,
        workspace_root=workspace_root,
    )
    return base


@pytest.fixture(autouse=True)
def _no_execd_ui_toggle(monkeypatch):
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import connection

    monkeypatch.setattr(connection, "is_enabled", lambda: False)


# ─── python_backend (the behavior-preserving core) ──────────────────────────


def test_default_settings_resolve_python_local() -> None:
    plan = ExecutionRouter.resolve(_settings())
    assert plan.python_backend == "local"


def test_python_backend_e2b_resolves_python_e2b() -> None:
    plan = ExecutionRouter.resolve(_settings_with_execution(python_backend="e2b"))
    assert plan.python_backend == "e2b"


def test_explicit_mode_overrides_settings() -> None:
    plan = ExecutionRouter.resolve(_settings_with_execution(python_backend="e2b"), mode="local")
    assert plan.python_backend == "local"
    assert any("mode" in f.lower() for f in plan.fallbacks)


@pytest.mark.parametrize("sandbox", ["native", "local", "opensandbox", "e2b"])
def test_sandbox_does_not_change_python_backend(sandbox) -> None:
    """Only execd moves Python; the others pick shell/filesystem/workspace."""
    plan = ExecutionRouter.resolve(_settings(sandbox=sandbox))
    assert plan.python_backend == "local"


def test_empty_strings_mean_unset() -> None:
    """The shipped "" for python_backend / filesystem_backend / workspace_root is "not set"."""
    plan = ExecutionRouter.resolve(_settings_with_execution(enable_filesystem_tools=True, sandbox="execd"))
    assert plan.python_backend == "execd"  # not "" — falls through to the sandbox
    assert plan.filesystem_backend == "sandbox_execd"
    assert plan.workspace_root == "/workspace"
    unset = ExecutionRouter.resolve(_settings_with_execution(python_backend="  ", workspace_root=""))
    assert (unset.python_backend, unset.filesystem_backend, unset.workspace_root) == (
        "local",
        "none",
        "/workspace",
    )


def test_missing_execution_section_uses_the_defaults() -> None:
    plan = ExecutionRouter.resolve(SimpleNamespace(advanced_features=SimpleNamespace(enable_shell_tool=True)))
    assert (plan.python_backend, plan.shell_backend, plan.filesystem_backend) == ("local", "native", "none")


# ─── shell_backend ──────────────────────────────────────────────────────────


def test_shell_backend_none_when_shell_disabled() -> None:
    plan = ExecutionRouter.resolve(_settings(enable_shell_tool=False))
    assert plan.shell_backend == "none"


def test_shell_backend_from_sandbox_when_enabled() -> None:
    plan = ExecutionRouter.resolve(_settings(enable_shell_tool=True, sandbox="opensandbox"))
    assert plan.shell_backend == "opensandbox"


def test_e2b_sandbox_turns_shell_off_and_keeps_the_workspace_on_the_host() -> None:
    """The case where the router and runtime_tools used to disagree.

    The router said "e2b" shell, runtime_tools said none; there is no E2B shell
    executor, so the one answer is none, with a fallback note saying why.
    """
    plan = ExecutionRouter.resolve(
        _settings(enable_shell_tool=True, enable_filesystem_tools=True, sandbox="e2b")
    )
    assert plan.shell_backend == "none"
    assert plan.filesystem_backend == "host"
    assert any("e2b" in f.lower() for f in plan.fallbacks)


def test_shell_backend_native_when_enabled_default_mode() -> None:
    plan = ExecutionRouter.resolve(_settings(enable_shell_tool=True, sandbox="native"))
    assert plan.shell_backend == "native"


# ─── filesystem_backend ─────────────────────────────────────────────────────


def test_filesystem_backend_none_when_disabled() -> None:
    plan = ExecutionRouter.resolve(_settings(enable_filesystem_tools=False))
    assert plan.filesystem_backend == "none"


def test_filesystem_backend_host_by_default_when_enabled() -> None:
    plan = ExecutionRouter.resolve(_settings(enable_filesystem_tools=True))
    assert plan.filesystem_backend == "host"


def test_filesystem_backend_sandbox_remote_when_shell_is_opensandbox() -> None:
    plan = ExecutionRouter.resolve(
        _settings(
            enable_filesystem_tools=True,
            enable_shell_tool=True,
            sandbox="opensandbox",
        )
    )
    assert plan.filesystem_backend == "sandbox_remote"


# ─── plan shape ─────────────────────────────────────────────────────────────


def test_plan_carries_local_control_tools_and_is_a_model() -> None:
    plan = ExecutionRouter.resolve(_settings())
    assert isinstance(plan, ExecutionPlan)
    assert "find_tools" in plan.local_control_tools
    assert "load_skill" in plan.local_control_tools
    assert plan.requested_backend  # non-empty
    assert isinstance(plan.fallbacks, list)


# ─── Phase 6: execution.* section overrides advanced_features ───────────────


def test_mode_still_wins_over_execution_python_backend() -> None:
    """Explicit mode= param takes precedence over both execution and advanced_features."""
    plan = ExecutionRouter.resolve(_settings_with_execution(python_backend="e2b"), mode="local")
    assert plan.python_backend == "local"


def test_execution_shell_backend_overrides_advanced_features() -> None:
    """execution.shell_backend='native' enables shell without enable_shell_tool flag."""
    plan = ExecutionRouter.resolve(_settings_with_execution(shell_backend="native"))
    assert plan.shell_backend == "native"


def test_execution_shell_backend_none_overrides_enabled_flag() -> None:
    """execution.shell_backend='none' disables shell even if enable_shell_tool=True."""
    plan = ExecutionRouter.resolve(_settings_with_execution(shell_backend="none", enable_shell_tool=True))
    assert plan.shell_backend == "none"


def test_enable_filesystem_tools_override_wins_over_the_global_flag() -> None:
    on = ExecutionRouter.resolve(_settings(enable_filesystem_tools=False), enable_filesystem_tools=True)
    off = ExecutionRouter.resolve(_settings(enable_filesystem_tools=True), enable_filesystem_tools=False)
    assert (on.filesystem_backend, off.filesystem_backend) == ("host", "none")


def test_execution_filesystem_backend_overrides_advanced_features() -> None:
    """execution.filesystem_backend='host' enables FS without enable_filesystem_tools."""
    plan = ExecutionRouter.resolve(_settings_with_execution(filesystem_backend="host"))
    assert plan.filesystem_backend == "host"


def test_execution_workspace_root_propagates_to_plan() -> None:
    """execution.workspace_root is surfaced on the plan."""
    plan = ExecutionRouter.resolve(_settings_with_execution(workspace_root="/custom"))
    assert plan.workspace_root == "/custom"


def test_unset_execution_axes_match_a_settings_without_them() -> None:
    """Declared-but-empty execution.* axes behave like absent ones."""
    plan_absent = ExecutionRouter.resolve(
        _settings(enable_shell_tool=True, sandbox="opensandbox", enable_filesystem_tools=True)
    )
    plan_empty = ExecutionRouter.resolve(
        _settings_with_execution(enable_shell_tool=True, sandbox="opensandbox", enable_filesystem_tools=True)
    )
    assert plan_absent.python_backend == plan_empty.python_backend == "local"
    assert plan_absent.shell_backend == plan_empty.shell_backend == "opensandbox"
    assert plan_absent.filesystem_backend == plan_empty.filesystem_backend == "sandbox_remote"


# ─── split_execution_note (Phase 10: prompt/log visibility) ─────────────────


def _plan(python_backend, shell_backend, filesystem_backend) -> ExecutionPlan:
    return ExecutionPlan(
        requested_backend=python_backend,
        python_backend=python_backend,
        shell_backend=shell_backend,
        filesystem_backend=filesystem_backend,
    )


def test_split_execution_note_empty_when_fully_local() -> None:
    plan = _plan("local", "none", "none")
    assert split_execution_note(plan) == ""


def test_split_execution_note_empty_when_python_is_e2b() -> None:
    """When Python itself runs remotely, there is no split — note is silent."""
    plan = _plan("e2b", "opensandbox", "sandbox_remote")
    assert split_execution_note(plan) == ""


def test_split_execution_note_nonempty_when_local_python_remote_shell() -> None:
    plan = _plan("local", "opensandbox", "none")
    note = split_execution_note(plan)
    assert note != ""
    assert "run_command" in note.lower() or "shell" in note.lower()


def test_split_execution_note_nonempty_when_local_python_remote_fs() -> None:
    plan = _plan("local", "none", "sandbox_remote")
    note = split_execution_note(plan)
    assert note != ""


def test_split_execution_note_nonempty_when_both_remote() -> None:
    plan = _plan("local", "native", "sandbox_remote")
    note = split_execution_note(plan)
    assert note != ""
    assert "local" in note.lower() or "sandbox" in note.lower()


# ─── Phase 11: legacy deprecation warnings ──────────────────────────────────
# When execution.shell_backend overrides advanced_features.enable_shell_tool,
# ExecutionRouter records a deprecation notice in plan.fallbacks.


def test_legacy_shell_flag_deprecated_when_execution_shell_backend_disagrees() -> None:
    """execution.shell_backend='none' + advanced_features.enable_shell_tool=True → deprecation."""
    plan = ExecutionRouter.resolve(_settings_with_execution(shell_backend="none", enable_shell_tool=True))
    assert plan.shell_backend == "none"
    assert any("enable_shell_tool" in f.lower() or "deprecated" in f.lower() for f in plan.fallbacks)


def test_no_deprecation_when_no_explicit_shell_backend() -> None:
    """enable_shell_tool without execution.shell_backend never emits deprecation warnings."""
    plan = ExecutionRouter.resolve(
        _settings_with_execution(python_backend="e2b", enable_shell_tool=True, sandbox="opensandbox")
    )
    assert plan.python_backend == "e2b"
    assert not any("deprecated" in f.lower() for f in plan.fallbacks)


# ─── execd ──────────────────────────────────────────────────────────────────


def test_execd_mode_is_reported_as_the_python_backend():
    """The plan is what the logs and split-execution detection read.

    execd arrives as ``execution.sandbox`` rather than
    ``execution.python_backend``, but it decides where Python runs, so a plan
    that still said ``local`` would describe the wrong environment.
    """
    plan = ExecutionRouter.resolve(_settings(sandbox="execd"))
    assert plan.python_backend == "execd"


def test_execd_shell_and_filesystem_follow_the_python():
    plan = ExecutionRouter.resolve(
        _settings(sandbox="execd", enable_shell_tool=True, enable_filesystem_tools=True)
    )
    assert plan.shell_backend == "execd"
    assert plan.filesystem_backend == "sandbox_execd"
    # Everything is in one sandbox, so nothing is split.
    assert plan.split_execution_active is False


def test_execd_filesystem_is_sandboxed_without_the_shell_tool():
    plan = ExecutionRouter.resolve(_settings(sandbox="execd", enable_filesystem_tools=True))
    assert plan.filesystem_backend == "sandbox_execd"


def test_explicit_python_backend_still_outranks_execd():
    plan = ExecutionRouter.resolve(_settings_with_execution(python_backend="e2b", sandbox="execd"))
    assert plan.python_backend == "e2b"


def test_execd_ui_toggle_overrides_the_configured_sandbox(monkeypatch):
    """effective_sandbox_mode(): the Manage UI execd switch forces execd everywhere."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd import connection

    monkeypatch.setattr(connection, "is_enabled", lambda: True)
    plan = ExecutionRouter.resolve(
        _settings(sandbox="opensandbox", enable_shell_tool=True, enable_filesystem_tools=True)
    )
    assert (plan.python_backend, plan.shell_backend, plan.filesystem_backend) == (
        "execd",
        "execd",
        "sandbox_execd",
    )
    explicit = ExecutionRouter.resolve(
        _settings_with_execution(python_backend="local", sandbox="opensandbox")
    )
    assert explicit.python_backend == "local"
