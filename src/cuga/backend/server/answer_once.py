"""An answer to a question of the agent counts once: not again for a second click, and not after the turn has ended."""

from typing import Any, AsyncIterator, Callable, Set, Tuple

CLOSED = "This question is closed. Write a message if you want to change something."

_in_progress: Set[Tuple[str, str]] = set()


async def answer_once(
    graph: Any, checkpoint_key: str, action_id: str, turn: Callable[[], AsyncIterator[str]], closed: str
) -> AsyncIterator[str]:
    """``turn`` continues the paused conversation. ``closed`` is sent instead when nothing waits for this answer."""
    key = (checkpoint_key, action_id)
    if key in _in_progress:
        yield closed
        return
    _in_progress.add(key)
    try:
        snapshot = await graph.aget_state({"configurable": {"thread_id": checkpoint_key}})
        if not snapshot.next:
            yield closed
            return
        async for event in turn():
            yield event
    finally:
        _in_progress.discard(key)
