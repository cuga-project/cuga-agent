"""Hooks of the CUGA server, from the setting ``[hooks] load``. The SDK uses ``CugaAgent(hooks=[...])`` instead."""

from functools import lru_cache
from importlib import import_module
from typing import Any, List

from fastapi import HTTPException

from cuga.backend.hooks.registry import AgentHooks, HookRegistry


class HookSetupError(RuntimeError):
    """The configured hooks cannot be used, so the server must not run without them."""


@lru_cache(maxsize=1)
def server_hooks() -> HookRegistry:
    """The hooks that every agent of this process shares. Empty when none is configured."""
    from cuga.config import settings

    paths = settings.hooks.load
    return HookRegistry(
        [hook for path in ([paths] if isinstance(paths, str) else paths) for hook in _load(path)]
    )


def _load(path: str) -> List[Any]:
    """``package.module:name``. The name is a function or a class that returns one hook or a list of hooks."""
    module, _, name = str(path).partition(":")
    try:
        found = getattr(import_module(module), name)()
    except Exception as exc:
        raise HookSetupError(f"hooks.load: {path!r} cannot be loaded: {type(exc).__name__}: {exc}") from exc
    hooks = found if isinstance(found, list) else [found]
    if not hooks or not all(isinstance(hook, AgentHooks) for hook in hooks):
        raise HookSetupError(f"hooks.load: {path!r} must return AgentHooks, one or a list")
    return hooks


def refuse_direct_calls() -> None:
    """``POST /functions/call`` sends a call straight to the registry. With hooks configured, nobody may use it."""
    if server_hooks():
        raise HTTPException(
            403, "This server checks every tool call, so tools can only be used through the agent."
        )


def refuse_tools_without_hooks(*, supervisor: bool) -> None:
    """Some setups run tools where hooks do not see them. With hooks configured, such an agent is not built."""
    if not server_hooks():
        return
    from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.execution_policy import ExecutionRouter
    from cuga.config import settings

    if supervisor:
        raise HookSetupError(
            "hooks.load is set, but hooks do not see the tool calls of supervised agents yet"
        )
    if ExecutionRouter.resolve(settings).python_backend == "e2b":
        raise HookSetupError(
            "hooks.load is set, but hooks do not see the tool calls of code in an E2B sandbox"
        )
