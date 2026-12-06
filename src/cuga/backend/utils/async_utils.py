import asyncio
from collections.abc import Awaitable
from typing import TypeVar

_Result = TypeVar("_Result")


async def finish_on_cancel(operation: Awaitable[_Result], *, started: asyncio.Event | None = None) -> _Result:
    """Finish owned work before propagating cancellation once it has started."""
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if started is not None and not started.is_set():
            task.cancel()
        completion = asyncio.gather(task, return_exceptions=True)
        while not completion.done():
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                continue
        raise
