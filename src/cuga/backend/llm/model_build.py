"""Run provider constructors without competing with SQLite for executor threads."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from typing import Any, TypeVar

from cuga.backend.utils.async_utils import finish_on_cancel

_Model = TypeVar("_Model")
_MODEL_BUILD_WORKERS = 4


class _ModelBuildPool:
    def __init__(self) -> None:
        self.executor = ThreadPoolExecutor(max_workers=_MODEL_BUILD_WORKERS, thread_name_prefix="cuga-model")
        self.slots = asyncio.Semaphore(_MODEL_BUILD_WORKERS)
        self.pending: set[asyncio.Future[Any]] = set()
        self.closing = False

    def _done(self, future: asyncio.Future[Any]) -> None:
        self.pending.discard(future)
        self.slots.release()
        if not future.cancelled():
            future.exception()  # The caller may have been cancelled while the constructor ran.

    async def build(self, constructor: Callable[[dict], _Model], config: dict) -> _Model:
        await self.slots.acquire()
        try:
            if self.closing:
                raise RuntimeError("Model build executor is shutting down")
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(self.executor, copy_context().run, constructor, config)
        except BaseException:
            self.slots.release()
            raise
        self.pending.add(future)
        future.add_done_callback(self._done)
        # Cancelling an HTTP request cannot stop a running synchronous constructor.
        # Keep its slot until the worker exits, even if the caller stops waiting.
        return await asyncio.shield(future)

    async def close(self) -> None:
        self.closing = True
        try:
            if self.pending:
                await finish_on_cancel(asyncio.gather(*self.pending, return_exceptions=True))
        finally:
            self.executor.shutdown(wait=False, cancel_futures=True)


_pools: dict[asyncio.AbstractEventLoop, _ModelBuildPool] = {}


@asynccontextmanager
async def model_build_workers():
    loop = asyncio.get_running_loop()
    pool = _pools[loop] = _ModelBuildPool()
    try:
        yield
    finally:
        try:
            await pool.close()
        finally:
            del _pools[loop]


async def close_model_build_workers() -> None:
    """Drain constructors before closing the relational stores they can still use."""
    pool = _pools.get(asyncio.get_running_loop())
    if pool is not None:
        await pool.close()


async def run_model_build(constructor: Callable[[dict], _Model], config: dict) -> _Model:
    pool = _pools.get(asyncio.get_running_loop())
    if pool is None:
        # SDK and standalone callers have no server lifespan.
        return await asyncio.to_thread(constructor, config)
    return await pool.build(constructor, config)
