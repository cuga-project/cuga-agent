"""Three-backend execution routing.

``ExecutionRouter.resolve`` turns the ``[execution]`` settings (plus the
per-agent ``advanced_features`` tool switches) into an explicit
:class:`ExecutionPlan` with three independent axes: ``python_backend``,
``shell_backend`` and ``filesystem_backend``.

It is the only place that decides these backends: the code executor, the
runtime tool injection (``runtime_tools.resolve_runtime_backends``) and the
prompt/log notes all read the plan.

- ``execution.sandbox`` (native | local | opensandbox | e2b | execd) picks where
  shell tools, filesystem tools and the workspace run. The Manage UI execd
  toggle overrides it (``effective_sandbox_mode``).
- ``execution.python_backend`` (local | e2b | execd) picks where generated
  Python runs. ``""`` means unset: Python follows execd when the sandbox is
  execd and runs locally otherwise.
- ``execution.shell_backend`` (none | sandbox | local | native | opensandbox |
  e2b | execd) turns shell tools on and picks where they run; ``sandbox``
  follows ``execution.sandbox``.
- ``execution.filesystem_backend`` picks where filesystem tools run once they
  are on (``"none"`` turns them off); ``execution.workspace_root``: ``""`` means
  unset.
"""

from __future__ import annotations

from typing import Any, List, Literal, Optional

from loguru import logger
from pydantic import BaseModel, Field

PythonBackend = Literal["local", "e2b", "execd"]
ShellBackend = Literal["none", "local", "native", "opensandbox", "e2b", "execd"]
FilesystemBackend = Literal["none", "host", "sandbox_remote", "sandbox_execd"]


class ExecutionPlan(BaseModel):
    """Explicit, prompt-/log-visible description of where execution happens."""

    requested_backend: str
    python_backend: PythonBackend
    shell_backend: ShellBackend
    filesystem_backend: FilesystemBackend
    local_control_tools: List[str] = Field(default_factory=lambda: ["find_tools", "load_skill"])
    fallbacks: List[str] = Field(default_factory=list)
    workspace_root: str = "/workspace"
    variable_transfer_policy: str = "namespace"

    @property
    def split_execution_active(self) -> bool:
        """True when generated Python runs locally while shell/FS run remotely."""
        remote_shell = self.shell_backend in ("native", "opensandbox", "e2b", "execd")
        remote_fs = self.filesystem_backend in ("sandbox_remote", "sandbox_execd")
        return self.python_backend == "local" and (remote_shell or remote_fs)


def split_execution_note(plan: "ExecutionPlan") -> str:
    """Return a prompt-visible note when Python and shell/FS run in different environments.

    Returns an empty string when split execution is not active so callers can
    safely append it without extra conditionals.
    """
    if not plan.split_execution_active:
        return ""
    return (
        "**Split-execution mode is active**: your Python code runs in the local environment, "
        "but shell commands (`run_command`) and filesystem operations (`read_file`, `write_file`, "
        "`list_files`, etc.) execute inside the remote sandbox. "
        "Use `await run_command(...)` for anything that must happen inside the sandbox; "
        "avoid `os.path`, `open()`, or other local-filesystem calls when targeting sandbox paths."
    )


def _explicit(exec_cfg: Any, name: str) -> Optional[str]:
    """An ``[execution]`` value, or None when unset (missing, None or "")."""
    value = getattr(exec_cfg, name, None)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _explicit_choice(exec_cfg: Any, name: str) -> Optional[str]:
    """An ``[execution]`` backend name in lower case (the validators accept any case), or None when unset."""
    value = _explicit(exec_cfg, name)
    return value.lower() if value is not None else None


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def configured_sandbox(settings: Any) -> str:
    """``execution.sandbox`` as configured, before the Manage UI execd toggle."""
    return _explicit_choice(getattr(settings, "execution", None), "sandbox") or "native"


def effective_sandbox(settings: Any) -> str:
    """``execution.sandbox`` after the Manage UI execd toggle (which forces execd)."""
    # Local import avoids a circular import with code_executor.
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd.connection import effective_sandbox_mode

    return effective_sandbox_mode(configured_sandbox(settings))


class ExecutionRouter:
    """Resolves settings (+ optional explicit overrides) into an ExecutionPlan."""

    @staticmethod
    def python_backend(settings: Any) -> PythonBackend:
        """Where generated Python runs, from settings alone (``resolve(...).python_backend`` without ``mode``).

        An explicit ``execution.python_backend`` wins; else execd (chosen with
        ``execution.sandbox`` or the Manage UI toggle); else local.
        """
        explicit = _explicit_choice(getattr(settings, "execution", None), "python_backend")
        if explicit is not None:
            return explicit  # type: ignore[return-value]
        return "execd" if effective_sandbox(settings) == "execd" else "local"

    @staticmethod
    def resolve(
        settings: Any,
        *,
        mode: Optional[PythonBackend] = None,
        workspace_root: Optional[str] = None,
        enable_filesystem_tools: Optional[bool] = None,
        enable_shell_tool: Optional[bool] = None,
    ) -> ExecutionPlan:
        """Resolve the plan.

        Args:
            settings: The settings object (``execution`` and ``advanced_features``).
            mode: Force the Python backend (logged as a fallback when it differs).
            workspace_root: Workspace root override; else ``execution.workspace_root``.
            enable_filesystem_tools: Per-run override of
                ``advanced_features.enable_filesystem_tools`` (the agent's stored flag).
            enable_shell_tool: The agent's stored ``advanced_features.enable_shell_tool``.
                True turns shell tools on (``execution.shell_backend = "sandbox"`` unless
                an explicit backend is set); False turns them off; None follows
                ``execution.shell_backend``.
        """
        adv = getattr(settings, "advanced_features", None)
        exec_cfg = getattr(settings, "execution", None)
        fallbacks: List[str] = []

        explicit_shell = _explicit_choice(exec_cfg, "shell_backend")
        explicit_fs = _explicit_choice(exec_cfg, "filesystem_backend")
        explicit_root = _explicit(exec_cfg, "workspace_root")

        sandbox = effective_sandbox(settings)
        sandbox_is_execd = sandbox == "execd"

        # ── python_backend ──────────────────────────────────────────────────
        settings_choice = ExecutionRouter.python_backend(settings)
        if mode is not None:
            python_backend: PythonBackend = mode
            if mode != settings_choice:
                fallbacks.append(
                    f"python_backend forced to '{mode}' by explicit mode "
                    f"(settings would select '{settings_choice}')"
                )
        else:
            python_backend = settings_choice

        # ── shell_backend ───────────────────────────────────────────────────
        # execution.shell_backend turns shell tools on and picks where they run
        # ("sandbox" = follow execution.sandbox). The agent's stored flag only
        # turns them on (meaning "sandbox") or off; it never picks where.
        shell_choice = explicit_shell or "none"
        if enable_shell_tool is False:
            shell_choice = "none"
        elif enable_shell_tool is True and shell_choice == "none":
            shell_choice = "sandbox"
        shell_follows_sandbox = shell_choice == "sandbox"
        if shell_follows_sandbox:
            shell_choice = (
                sandbox if sandbox in ("local", "native", "opensandbox", "e2b", "execd") else "native"
            )
        shell_backend: ShellBackend = shell_choice  # type: ignore[assignment]
        if shell_backend == "e2b":
            # There is no E2B shell executor; shell tools stay off rather than
            # silently running somewhere else. Name the setting that chose e2b.
            chosen_by = "execution.sandbox" if shell_follows_sandbox else "execution.shell_backend"
            note = f"shell tools are off: there is no E2B shell backend ({chosen_by} = 'e2b')"
            fallbacks.append(note)
            _warn_once(f"{note}. Set execution.shell_backend to another backend to get shell tools.")
            shell_backend = "none"

        # ── filesystem_backend ──────────────────────────────────────────────
        # The agent's flag (else advanced_features.enable_filesystem_tools) turns
        # filesystem tools on; execution.filesystem_backend only picks where
        # they run, and "none" turns them off.
        fs_on = (
            enable_filesystem_tools
            if enable_filesystem_tools is not None
            else bool(getattr(adv, "enable_filesystem_tools", False))
        )
        if not fs_on:
            filesystem_backend: FilesystemBackend = "none"
        elif explicit_fs is not None:
            filesystem_backend = explicit_fs  # type: ignore[assignment]
        elif sandbox_is_execd:
            # Under execd the files live wherever the Python runs, whether or
            # not the shell tool is on.
            filesystem_backend = "sandbox_execd"
        else:
            filesystem_backend = "sandbox_remote" if shell_backend == "opensandbox" else "host"

        requested_backend = mode if mode is not None else python_backend

        return ExecutionPlan(
            requested_backend=requested_backend,
            python_backend=python_backend,
            shell_backend=shell_backend,
            filesystem_backend=filesystem_backend,
            fallbacks=fallbacks,
            workspace_root=workspace_root or explicit_root or "/workspace",
        )
