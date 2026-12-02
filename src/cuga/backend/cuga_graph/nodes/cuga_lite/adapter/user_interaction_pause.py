"""An SDK tool that returns ``UserInteraction`` ends the code block, so that the run pauses (#1254).

The public contract (``UserInteraction``, ``InteractionResume``, ...) and the resume logic are in
``human_in_the_loop/user_interaction.py``. This module holds the part that runs inside the sandbox.
"""

from __future__ import annotations

import functools
import inspect
from typing import Any, Callable, Dict, List, Optional

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.base_executor import BlockPause
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.arguments import merge_tool_call_args
from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import UserInteraction


class UserInteractionPause(BlockPause):
    """Raised by the wrapper of an SDK tool that returned :class:`UserInteraction`."""

    def __init__(self, request: UserInteraction, *, tool_name: str, arguments: Dict[str, Any]):
        super().__init__(f"{tool_name} started the {request.kind!r} user interaction")
        self.request = request
        self.tool_name = tool_name
        self.arguments = arguments


def pause_on_user_interaction(
    func: Callable[..., Any], tool_name: str, param_names: Optional[List[str]] = None
) -> Callable[..., Any]:
    """Wrap an SDK tool's function so that a returned :class:`UserInteraction` pauses the run.

    Applied to the raw function (sync or async, kept as it is), before ``make_tool_awaitable``, which turns
    pydantic results into dicts. Only a ``UserInteraction`` instance pauses, and only tools registered with
    the SDK are wrapped, so MCP and OpenAPI results (plain data) never pause the run, whatever they contain.
    """

    def _checked(result: Any, args: tuple, kwargs: Dict[str, Any]) -> Any:
        if isinstance(result, UserInteraction):
            raise UserInteractionPause(
                result.payload_copy(),
                tool_name=tool_name,
                arguments=merge_tool_call_args(args, kwargs, param_names or []),
            )
        return result

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def _pausing_async(*args: Any, **kwargs: Any) -> Any:
            return _checked(await func(*args, **kwargs), args, kwargs)

        return _pausing_async

    @functools.wraps(func)
    def _pausing(*args: Any, **kwargs: Any) -> Any:
        return _checked(func(*args, **kwargs), args, kwargs)

    return _pausing
