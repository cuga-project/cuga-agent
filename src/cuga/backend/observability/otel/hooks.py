"""The hooks that functional code uses for tracing: one decorator, one call or one fact each.

Functional code imports only this module, and never asks whether tracing is on: while native OTel is off, every
hook calls straight through. It imports only the standard library, so a hook costs nothing at import.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from cuga.backend.observability.otel.facade import is_enabled

# The namespace that function calling builds for its own block (see fc_actions.py).
_FUNCTION_CALLING_KEY = "_fc_ok"


def call_tool(
    name: str | None, call: Callable[..., Awaitable[Any]], args: tuple, kwargs: dict
) -> Awaitable[Any]:
    """Call a tool, as one ``execute_tool`` span. Without a name it is not a tool call, and gets no span."""
    if name is None or not is_enabled():
        return call(*args, **kwargs)
    from cuga.backend.observability.otel.spans import run_tool

    return run_tool(name, call, args, kwargs)


def traced_code(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Decorator: each run of model-written code is one ``execute_code`` span.

    A block that CUGA generates for function calling is not model-written, and gets no span: its tools have theirs.
    """
    signature = inspect.signature(function)

    @functools.wraps(function)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        if not is_enabled():
            return await function(*args, **kwargs)
        arguments = signature.bind(*args, **kwargs).arguments
        if _FUNCTION_CALLING_KEY in arguments["_locals"]:
            return await function(*args, **kwargs)
        from cuga.backend.observability.otel.spans import run_code

        return await run_code(lambda: function(*args, **kwargs), arguments["code"])

    return wrapped


def code_runs_in(sandbox: str) -> None:
    """Fact about the current code block: where it runs."""
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.code_runs_in(sandbox)


def code_failed(error: BaseException | str) -> None:
    """Fact about the current code block: it failed, although the executor returns the error as text."""
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.code_failed(error)


def code_outcome(outcome: dict[str, Any]) -> None:
    """Fact about the current code block: the outcome that the sandbox reported."""
    status = outcome.get("status")
    if status in ("timeout", "budget"):
        code_failed(status)
    elif status == "error":
        code_failed(str(outcome.get("error_type")))


def keep_trace(function: Callable[..., Any]) -> Callable[..., Any]:
    """Carry the trace of the caller into another thread. Other context variables stay behind, as without tracing."""
    if not is_enabled():
        return function
    from cuga.backend.observability.otel.spans import in_this_context

    return in_this_context(function)
