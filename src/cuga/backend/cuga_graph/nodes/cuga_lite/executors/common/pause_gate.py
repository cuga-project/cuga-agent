"""Trusted, block-scoped dispatch for tools that can suspend an SDK run."""

import asyncio
import functools
import inspect
from typing import Any, Callable

from ..base_executor import BlockPause


def can_pause(fn: Any) -> bool:
    return bool(getattr(fn, "_cuga_can_pause", False))


class PauseGate:
    """Latch the first pause outside the program and refuse later dispatches.

    Calls are serialized only for blocks with a pause-capable tool. This prevents
    an overlapping call from starting before we know whether this call pauses.
    """

    def __init__(self, on_pause: Callable[[], None]) -> None:
        self._lock = asyncio.Lock()
        self.on_pause = on_pause
        self.ready = asyncio.Event()
        self.pause: BlockPause | None = None
        self.closed = False

    def wrap(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def dispatch(*args: Any, **kwargs: Any) -> Any:
            async with self._lock:
                if self.closed or self.pause is not None:
                    raise RuntimeError("Tool did not run: this execution block is stopping.")
                try:
                    result = fn(*args, **kwargs)
                    return await result if inspect.isawaitable(result) else result
                except BlockPause as pause:
                    self.pause = pause
                    self.on_pause()
                    self.ready.set()
                    raise

        return dispatch


def guard_namespace(namespace: dict[str, Any], gate: PauseGate) -> dict[str, Any]:
    """Guard tool callables, including the function-calling lookup table."""
    out = dict(namespace)
    for name, value in namespace.items():
        if inspect.iscoroutinefunction(value):
            out[name] = gate.wrap(value)
        elif name == "_fc_tools" and isinstance(value, dict):
            out[name] = {key: gate.wrap(fn) for key, fn in value.items()}
    return out


def has_pause_tool(namespace: dict[str, Any]) -> bool:
    lookup = namespace.get("_fc_tools", {})
    return any(can_pause(fn) for fn in namespace.values()) or (
        isinstance(lookup, dict) and any(can_pause(fn) for fn in lookup.values())
    )
