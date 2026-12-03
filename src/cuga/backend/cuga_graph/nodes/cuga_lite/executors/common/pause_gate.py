"""Trusted, block-scoped dispatch for tools that can suspend an SDK run."""

import asyncio
import functools
import inspect
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Optional

from ..base_executor import BlockPause


def can_pause(fn: Any) -> bool:
    """Whether ``fn`` is a tool that can pause the run (an SDK tool marked for user interactions)."""
    return bool(getattr(fn, "_cuga_can_pause", False))


class BlockStopping(RuntimeError):
    """A tool call was refused: a tool paused the run, so the code block is stopping."""

    def __init__(self) -> None:
        super().__init__("Tool did not run: this execution block is stopping.")


class PauseGate:
    """Run each call to a pause-capable tool alone, and refuse every call after a pause.

    - A call to a tool that cannot pause runs in parallel with other such calls, as without the gate.
    - A call to a pause-capable tool waits until the calls already running have returned. The calls
      that come after it wait until it returns. If it paused, they do not run.

    So no tool call starts after a pause, and none is running when it happens, even when the block's
    code catches the pause (a bare ``except:``, or ``asyncio.gather(..., return_exceptions=True)``).
    Only calls next to a pause-capable call lose parallelism.
    """

    def __init__(self, on_pause: Callable[[], None] = lambda: None) -> None:
        self.on_pause = on_pause
        self.ready = asyncio.Event()  # set once a call paused
        self.pause: Optional[BlockPause] = None
        self.stopped = False
        self._running = 0
        self._alone_running = False
        self._alone_waiting = 0
        self._changed = asyncio.Event()

    def stop(self) -> None:
        """Refuse every call that has not started yet, including calls waiting for their turn."""
        self.stopped = True
        self._notify()

    def latch(self, pause: BlockPause) -> None:
        """Keep the first pause outside the block's code, and stop the gate."""
        if self.pause is None:
            self.pause = pause
            self.on_pause()
            self.ready.set()
        self.stop()

    @asynccontextmanager
    async def turn(self, alone: bool) -> AsyncIterator[None]:
        """Wait for the call's turn. Raises :class:`BlockStopping` when the gate stops first."""
        if alone:
            self._alone_waiting += 1
            try:
                await self._wait_until(lambda: self._running == 0)
            finally:
                self._alone_waiting -= 1
                self._notify()
        else:
            await self._wait_until(lambda: not self._alone_running and self._alone_waiting == 0)
        if self.stopped:
            raise BlockStopping()
        self._running += 1
        if alone:
            self._alone_running = True
        try:
            yield
        finally:
            self._running -= 1
            if alone:
                self._alone_running = False
            self._notify()

    def wrap(self, fn: Callable[..., Any], *, alone: bool = True) -> Callable[..., Any]:
        """Dispatch ``fn`` through the gate; ``alone=False`` for a tool that cannot pause."""

        @functools.wraps(fn)
        async def dispatch(*args: Any, **kwargs: Any) -> Any:
            async with self.turn(alone):
                try:
                    result = fn(*args, **kwargs)
                    return await result if inspect.isawaitable(result) else result
                except BlockPause as pause:
                    self.latch(pause)
                    raise

        return dispatch

    async def _wait_until(self, ready: Callable[[], bool]) -> None:
        while not (self.stopped or ready()):
            await self._changed.wait()

    def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()


def guard_namespace(namespace: dict[str, Any], gate: PauseGate) -> dict[str, Any]:
    """Guard tool callables, including the function-calling lookup table."""
    out = dict(namespace)
    for name, value in namespace.items():
        if inspect.iscoroutinefunction(value):
            out[name] = gate.wrap(value, alone=can_pause(value))
        elif name == "_fc_tools" and isinstance(value, dict):
            out[name] = {key: gate.wrap(fn, alone=can_pause(fn)) for key, fn in value.items()}
    return out


def has_pause_tool(namespace: dict[str, Any]) -> bool:
    lookup = namespace.get("_fc_tools", {})
    return any(can_pause(fn) for fn in namespace.values()) or (
        isinstance(lookup, dict) and any(can_pause(fn) for fn in lookup.values())
    )
