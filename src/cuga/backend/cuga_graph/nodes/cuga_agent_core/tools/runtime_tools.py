"""Shared runtime tool-injection orchestrator.

Extracted verbatim (behavior-preserving) from the inline block in
``cuga_lite_graph``. This module *orchestrates* the existing packages — it
never re-implements a filesystem or shell tool:

- filesystem: ``executors.filesystem.create_filesystem_tools`` with either
  the default host backend or a ``RemoteSandboxBackend``;
- shell: the existing ``*SandboxExecutor.create_sandbox_tools`` (returns
  only ``run_command``).

``resolve_runtime_backends`` reads the backends from
``ExecutionRouter.resolve`` (the only resolver), so Lite, Supervisor and Chat
share one injection path and agree with the code executor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional

from loguru import logger

from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import ExecutionRouter
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.base import AppDefinition

FilesystemChoice = Literal["none", "host", "sandbox_remote", "sandbox_execd"]
ShellChoice = Literal["none", "local", "native", "opensandbox", "execd"]


@dataclass(frozen=True)
class RuntimeBackends:
    """Resolved injection decision (independent filesystem + shell axes)."""

    filesystem: FilesystemChoice
    shell: ShellChoice


@dataclass
class ToolBundle:
    """Tools split into prompt-facing vs execution-namespace, plus app meta."""

    prompt_tools: List[Any] = field(default_factory=list)
    execution_callables: Dict[str, Any] = field(default_factory=dict)
    app_definitions: List[AppDefinition] = field(default_factory=list)


def prompt_tool_dicts(tools: List[Any]) -> List[Dict[str, Any]]:
    """Render runtime ``StructuredTool``s into Supervisor's jinja tool dicts.

    Supervisor's prompt template iterates plain dicts (``name``,
    ``params_str``, ``description``, ``params_doc``, ``response_doc``), not
    LangChain tools, so runtime tools must be converted before they can be
    listed for the model.
    """
    dicts: List[Dict[str, Any]] = []
    for t in tools:
        try:
            arg_names = list(getattr(t, "args", {}) or {})
        except Exception:
            arg_names = []
        dicts.append(
            {
                "name": t.name,
                "description": t.description or "",
                "params_str": ", ".join(arg_names),
                "params_doc": "\n".join(f"- {n}" for n in arg_names)
                if arg_names
                else "No parameters required",
                "response_doc": "",
            }
        )
    return dicts


def resolve_runtime_backends(settings: Any, configurable: Dict[str, Any]) -> RuntimeBackends:
    """The filesystem and shell backends from ``ExecutionRouter.resolve``.

    ``configurable["enable_filesystem_tools"]`` (the agent's stored flag) overrides
    ``advanced_features.enable_filesystem_tools`` when present.
    """
    plan = ExecutionRouter.resolve(
        settings,
        enable_filesystem_tools=(
            bool(configurable["enable_filesystem_tools"])
            if "enable_filesystem_tools" in configurable
            else None
        ),
    )
    # The router never returns an e2b shell (there is no E2B shell executor).
    shell: ShellChoice = plan.shell_backend  # type: ignore[assignment]
    return RuntimeBackends(filesystem=plan.filesystem_backend, shell=shell)


def build_runtime_tools(*, thread_id: Optional[str], backends: RuntimeBackends) -> ToolBundle:
    """Orchestrate filesystem + shell tool creation into a ToolBundle.

    Mirrors the original ``cuga_lite_graph`` injection (same backend
    selection, same ``coroutine or func`` extraction, same log lines).
    """
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import make_tool_awaitable

    bundle = ToolBundle()

    if backends.filesystem != "none":
        import cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem as fs_pkg

        fs_backend = None
        if backends.filesystem in ("sandbox_remote", "sandbox_execd"):
            from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem.factory import (
                sandbox_workspace_backend,
            )

            fs_backend = sandbox_workspace_backend(thread_id)

        fs_tools = fs_pkg.create_filesystem_tools(thread_id, backend=fs_backend)
        for ft in fs_tools:
            fn = ft.coroutine or ft.func
            if fn:
                awaitable = make_tool_awaitable(fn)
                awaitable._cuga_app_name = "filesystem"
                awaitable._cuga_workspace_thread_id = thread_id
                bundle.execution_callables[ft.name] = awaitable
        bundle.prompt_tools.extend(fs_tools)
        bundle.app_definitions.append(
            AppDefinition(
                name="filesystem",
                type="runtime",
                description="Workspace filesystem tools: read, write, edit, list, search, move files and directories.",
            )
        )
        logger.info(f"Injected filesystem tools (thread_id={thread_id!r}): {[t.name for t in fs_tools]}")

    if backends.shell != "none":
        from cuga.backend.cuga_graph.nodes.cuga_lite.executors import CodeExecutor

        if backends.shell == "native":
            sandbox_executor = CodeExecutor._get_native_executor()
            sandbox_label = "NativeSandbox"
        elif backends.shell == "local":
            sandbox_executor = CodeExecutor._get_local_sandbox_executor()
            sandbox_label = "LocalSandbox"
        elif backends.shell == "execd":
            sandbox_executor = CodeExecutor._get_execd_executor()
            sandbox_label = "Execd"
        elif backends.shell == "opensandbox":
            sandbox_executor = CodeExecutor._get_opensandbox_executor()
            sandbox_label = "OpenSandbox"
        else:
            raise ValueError(f"No shell executor for shell backend {backends.shell!r}")

        run_cmd_tools = sandbox_executor.create_sandbox_tools(thread_id=thread_id)
        for st in run_cmd_tools:
            fn = st.coroutine or st.func
            if fn:
                awaitable = make_tool_awaitable(fn)
                # Execd uses this tag for its runtime shell tool, so a provider
                # tool that happens to be named run_command stays itself.
                awaitable._cuga_app_name = "shell"
                awaitable._cuga_workspace_thread_id = thread_id
                bundle.execution_callables[st.name] = awaitable
        bundle.prompt_tools.extend(run_cmd_tools)
        logger.info(f"[{sandbox_label}] Injected run_command (thread_id={thread_id!r})")

    return bundle
