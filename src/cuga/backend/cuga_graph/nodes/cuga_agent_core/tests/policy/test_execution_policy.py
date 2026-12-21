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


def _settings(*, sandbox="native", shell_backend="none", **advanced) -> SimpleNamespace:
    defaults = dict(enable_filesystem_tools=False)
    defaults.update(advanced)
    return SimpleNamespace(
        advanced_features=SimpleNamespace(**defaults),
        execution=SimpleNamespace(sandbox=sandbox, shell_backend=shell_backend),
    )


def _settings_with_execution(
    *,
    python_backend="",
    shell_backend="none",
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


def test_opensandbox_does_not_change_python_backend() -> None:
    """Only execd moves Python; the others pick shell/filesystem/workspace."""
    plan = ExecutionRouter.resolve(_settings(sandbox="opensandbox"))
    assert plan.python_backend == "local"


# ─── shell_backend ──────────────────────────────────────────────────────────


def test_shell_backend_none_when_shell_disabled() -> None:
    plan = ExecutionRouter.resolve(_settings(shell_backend="none"))
    assert plan.shell_backend == "none"


def test_shell_backend_from_sandbox_when_enabled() -> None:
    plan = ExecutionRouter.resolve(_settings(shell_backend="sandbox", sandbox="opensandbox"))
    assert plan.shell_backend == "opensandbox"


def test_shell_backend_native_when_enabled_default_mode() -> None:
    plan = ExecutionRouter.resolve(_settings(shell_backend="sandbox", sandbox="native"))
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
            shell_backend="sandbox",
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


@pytest.mark.parametrize(
    ("sandbox", "shell_backend", "stored", "expected"),
    [
        ("opensandbox", "sandbox", None, "opensandbox"),  # shell tools run where execution.sandbox says
        ("execd", "sandbox", None, "execd"),
        ("e2b", "sandbox", None, "none"),  # there is no E2B shell executor
        ("opensandbox", "local", None, "local"),  # an explicit backend wins
        ("opensandbox", "Local", None, "local"),  # read in any case, like the validator
        ("opensandbox", "none", None, "none"),
        # A stored per-agent enable_shell_tool = true means shell_backend = "sandbox"; false turns it off.
        ("opensandbox", "none", True, "opensandbox"),
        ("opensandbox", "local", False, "none"),
    ],
)
def test_execution_shell_backend_choice(sandbox, shell_backend, stored, expected, monkeypatch) -> None:
    from loguru import logger

    from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy import execution_policy

    monkeypatch.setattr(execution_policy, "_warned", set())
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        for _ in range(2):
            plan = ExecutionRouter.resolve(
                _settings_with_execution(shell_backend=shell_backend, sandbox=sandbox),
                enable_shell_tool=stored,
            )
    finally:
        logger.remove(sink)
    assert plan.shell_backend == expected
    # Turning shell tools off for e2b logs one warning, however often the plan is resolved.
    assert len([m for m in warnings if "no E2B shell backend" in m]) == (1 if sandbox == "e2b" else 0)


def test_execution_filesystem_backend_picks_where_but_never_turns_tools_on() -> None:
    """execution.filesystem_backend picks where; the agent's flag (or the global one) turns FS on."""
    off = ExecutionRouter.resolve(_settings_with_execution(filesystem_backend="host"))
    assert off.filesystem_backend == "none"
    on = ExecutionRouter.resolve(
        _settings_with_execution(filesystem_backend="Sandbox_Remote"), enable_filesystem_tools=True
    )
    assert on.filesystem_backend == "sandbox_remote"


def test_execution_workspace_root_propagates_to_plan() -> None:
    """execution.workspace_root is surfaced on the plan."""
    plan = ExecutionRouter.resolve(_settings_with_execution(workspace_root="/custom"))
    assert plan.workspace_root == "/custom"


def test_unset_execution_axes_match_a_settings_without_them() -> None:
    """Declared-but-empty execution.* axes behave like absent ones."""
    plan_absent = ExecutionRouter.resolve(
        _settings(shell_backend="sandbox", sandbox="opensandbox", enable_filesystem_tools=True)
    )
    plan_empty = ExecutionRouter.resolve(
        _settings_with_execution(shell_backend="sandbox", sandbox="opensandbox", enable_filesystem_tools=True)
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
        _settings(sandbox="execd", shell_backend="sandbox", enable_filesystem_tools=True)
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
