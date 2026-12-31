"""The hooks that functional code uses for tracing: one decorator, one call or one fact each.

Functional code imports only this module, and never asks whether tracing is on: while native OTel is off, every
hook calls straight through. It imports only the standard library, so a hook costs nothing at import.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from contextvars import Context
from typing import Any

from cuga.backend.observability.otel.facade import is_enabled

# The namespace that function calling builds for its own block (see fc_actions.py).
_FUNCTION_CALLING_KEY = "_fc_ok"

MODEL_URL = "cuga_model_url"  # in the metadata of a model

# Only these requests get a span: they start agent work or call a tool.
SERVER_ROUTES = frozenset({"/stream", "/run", "/extension/agent_query", "/a2a", "/"})  # the last two: A2A
REGISTRY_ROUTES = frozenset({"/functions/call"})


def call_tool(
    name: str | None, call: Callable[..., Awaitable[Any]], args: tuple, kwargs: dict
) -> Awaitable[Any]:
    """Call a tool, as one ``execute_tool`` span. Without a name it is not a tool call, and gets no span."""
    if name is None or not is_enabled():
        return call(*args, **kwargs)
    from cuga.backend.observability.otel.spans import named_arguments, run_tool

    return run_tool(
        name,
        lambda: call(*args, **kwargs),
        lambda: named_arguments(call, args, kwargs),
        agent_key=getattr(call, "agent_key", None),  # it delegates to this agent of the roster
    )


def hands_over(name: str) -> None:
    """Fact about the current tool call: a wrapper with the name of the tool calls the tool itself now."""
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.hands_over(name)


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
        from cuga.backend.observability.otel.spans import run_tool

        return await run_tool(
            "execute_code",
            lambda: function(*args, **kwargs),
            lambda: {"code": arguments["code"]},
            kind="code",
            tool_type="extension",
        )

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


def graph_failed(text: Any) -> None:
    """Fact about the current agent run: its graph stops with this error, although it returns it as an answer."""
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.graph_failed(text)


def checks_policies(
    stage: str | None = None,
    policy_type: str | None = None,
    *,
    checked: Callable[[dict[str, Any]], Any] | None = None,
    blocked_by_result: bool = False,
) -> Callable[..., Any]:
    """Decorator for a function that checks policies: each call in an agent run is a ``policy_check`` span.

    Its outcome is ``no_match``, unless the function reports a decision or a failure.
    ``stage`` and ``policy_type``: when all policies of the check have the same ones.
    ``checked``: gets the arguments of the call by name and returns what the policies judge. Used only for content.
    ``blocked_by_result``: for the guards of a tool. A result that is not empty means that the current tool call is
    blocked. There is no span without ``tool_has_guard``, a failure or such a result.
    """

    def decorate(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        signature = inspect.signature(function)

        @functools.wraps(function)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not is_enabled():
                return await function(*args, **kwargs)
            from cuga.backend.observability.otel.spans import run_policy_check

            at, kind = stage or "input", policy_type
            if "output_formatter" in (kwargs.get("policy_types") or ()):
                at, kind = "output", "output_formatter"
            return await run_policy_check(
                lambda: function(*args, **kwargs),
                at,
                kind,
                blocked_by_result=blocked_by_result,
                checked=(lambda: checked(signature.bind(*args, **kwargs).arguments)) if checked else None,
            )

        return wrapped

    return decorate


def policy_decided(outcome: str, stage: str | None = None, policy: dict[str, Any] | None = None) -> None:
    """Fact about the current policy check and agent run: a policy, or the user whom it asked, decided this.

    ``policy``: has ``policy_id``, ``policy_name`` and ``policy_type``, and ``policy_confidence`` and
    ``policy_reasoning`` if known. None when no policy asked the user.
    """
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.policy_decided(outcome, stage, policy)


def no_policy_matched(
    reasoning: str, candidate: Any = None, confidence: float | None = None, threshold: float | None = None
) -> None:
    """Fact about the current policy check: why no policy applied. Of several, the first one counts. Only content.

    ``candidate``: the policy that the model chose, although it does not apply, with its ``confidence``, and the
    ``threshold`` if it missed that.
    """
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.no_policy_matched(reasoning, candidate, confidence, threshold)


def tool_has_guard() -> None:
    """Fact about the current check of a tool call: the tool has a guard, which runs now."""
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.tool_has_guard()


def policy_failed(error: BaseException | str) -> None:
    """Fact about the current policy check: it failed, although the function does not raise the error.

    ``error``: the exception, or a fixed word from ``_FAILURES`` in ``spans.py``.
    """
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.policy_failed(error)


def tools_offered(tools: list[Any]) -> None:
    """Fact about the current graph step: the prompt that it prepares offers these tools, each with a ``name``."""
    if is_enabled():
        from cuga.backend.observability.otel import spans

        spans.tools_offered(tools)


def review(name: str, awaitable: Awaitable[Any], judged: Any = None) -> Awaitable[Any]:
    """Await a step that judges what the agent did: a ``review`` span, when it asks a model or does not pass.

    ``name``: ``reflection``, ``pre_execute_verify`` or ``auto_continue``. A new one needs a line in ``_verdict``.
    ``judged``: what the step judges, such as the code. Recorded only as content.
    """
    if not is_enabled():
        return awaitable
    from cuga.backend.observability.otel.spans import run_review

    return run_review(name, awaitable, judged)


def run_hook(name: str, hook_class: str, arguments: Any) -> AbstractContextManager[Any] | None:
    """One call of a lifecycle hook as a ``run_hook`` span; None while native OTel is off.

    The value has ``update(output, error)``. It is None outside an agent run, which records nothing.
    """
    if not is_enabled():
        return None
    from cuga.backend.observability.otel import spans

    return spans.run_hook(name, hook_class, arguments)


class Cancelled(str):
    """The text of an error that means: the run was cancelled, it did not fail."""


class _NoAgentRun:
    """Stands for an agent run that is not recorded."""

    async def identify(
        self, name: str | None, stored: tuple[str, str] | None, user_id: str | None = None
    ) -> None:
        pass

    def end(self, output: Any = None, error: str | None = None) -> None:
        pass

    def left(self) -> None:
        pass

    def close(self) -> None:
        pass


NO_AGENT_RUN = _NoAgentRun()


def agent_run(
    entry: str, message: Any, thread_id: str | None, reply: Any = None
) -> AbstractContextManager[Any]:
    """One agent run of the SDK as an ``invoke_agent`` span; ``entry`` is ``cuga.invoke``, ``cuga.stream`` or
    ``cuga.supervisor``. Use it in the task that runs the agent. The value has ``identify(name, stored, user_id)``,
    ``end(output, error)``, ``left()`` and ``close()``. ``reply``: what the user answered, when it resumes a run.
    """
    if not is_enabled():
        return nullcontext(NO_AGENT_RUN)
    from cuga.backend.observability.otel import spans

    return spans.agent_run(entry, message, thread_id, reply)


def traced_stream(function: Callable[..., AsyncIterator[str]]) -> Callable[..., AsyncIterator[str]]:
    """Decorator for the event stream of the server: each turn is one ``invoke_agent`` span."""
    signature = inspect.signature(function)

    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        stream = function(*args, **kwargs)
        if not is_enabled():
            return stream
        from cuga.backend.observability.otel.spans import trace_stream

        arguments = signature.bind(*args, **kwargs).arguments
        return trace_stream(stream, arguments.get("query"), arguments.get("resume"))

    return wrapped


async def server_agent(agent_id: str, graph: Any, thread_id: str | None = None) -> None:
    """Fact about the current turn of the server: this agent answers it, with this graph.

    ``thread_id``: the conversation. Only after the check that the caller may use it.
    """
    if is_enabled():
        from cuga.backend.observability.otel import spans

        await spans.server_agent(agent_id, graph, thread_id)


def server_event(name: str, data: str) -> None:
    """Fact about the current turn of the server: this event goes to the client."""
    if name in ("Answer", "Error", "Stopped") and is_enabled():
        from cuga.backend.observability.otel import spans

        spans.server_event(name, data)


def agent_said(answer: str | None) -> None:
    """Fact about the current turn of the server: the agent's own answer. For an empty one, the client gets another text."""
    if is_enabled() and not (answer or "").strip():
        from cuga.backend.observability.otel import spans

        spans.note_outcome(spans.NO_ANSWER)


def traced_registry_call(tool_names: Callable[[Any], set[str]]) -> Callable[..., Any]:
    """Decorator for the registry's tool call: one ``execute_tool`` span, unless the caller already has it.

    ``tool_names(registry)``: the tools that the registry has. Any other name in a call is not recorded.
    """

    def decorate(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        signature = inspect.signature(function)

        @functools.wraps(function)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not is_enabled():
                return await function(*args, **kwargs)
            from cuga.backend.observability.otel.http import run_registry_call

            arguments = signature.bind(*args, **kwargs).arguments  # never record the credentials among them
            name = arguments["function_name"]
            return await run_registry_call(
                lambda: function(*args, **kwargs),
                name,
                arguments["arguments"],
                lambda: name in tool_names(arguments["self"]),
            )

        return wrapped

    return decorate


class RequestSpans:
    """ASGI middleware: a span for each POST request to ``routes``. While native OTel is off, it only passes on.

    ``trust_state``: also continue the caller's ``tracestate``, a text that goes to the collector.
    ``from_users``: the requests come from users, not from CUGA. Record the ``session.id`` in their ``baggage`` header,
    and give a request that fails before its login has passed a trace of its own.
    """

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        routes: frozenset[str],
        trust_state: bool = True,
        from_users: bool = False,
    ) -> None:
        self.app = app
        self.routes = routes
        self.trust_state = trust_state
        self.from_users = from_users

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        route = scope.get("path", "")
        if route not in self.routes:  # behind a proxy or a mount, the path can start with that prefix
            route = route.removeprefix(scope.get("root_path", ""))
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or route not in self.routes
            or not is_enabled()
        ):
            await self.app(scope, receive, send)
            return
        from cuga.backend.observability.otel.http import run_request

        await run_request(
            self.app,
            scope,
            receive,
            send,
            route=route,
            trust_state=self.trust_state,
            from_users=self.from_users,
        )


def model_address(url: str | None) -> dict[str, Any]:
    """The parameters that tell tracing the address of a LangChain model that masks it. Empty when tracing is off."""
    from cuga.backend.observability.otel.mode import startup_tracing

    # The setting, not ``is_enabled``: the SDK creates its model before it sets up native OTel.
    return {"metadata": {MODEL_URL: url}} if startup_tracing() == "otel" else {}


def tool_call_context(context: Context) -> Context:
    """The context for a tool call from a sandbox, given that of its code block.

    Parallel calls need one each to have the right parent. While native OTel is off, all calls share that of the block.
    """
    return context.copy() if is_enabled() else context


def trace_headers(headers: dict[str, str]) -> dict[str, str]:
    """A copy of ``headers`` for a call to the registry, with the current trace."""
    if not is_enabled():
        return dict(headers)
    from cuga.backend.observability.otel.http import registry_headers

    return {**headers, **(registry_headers() or {})}


def sandbox_trace_header() -> str:
    """The current trace as one more entry of the headers in generated Python code. Empty while tracing is off."""
    traceparent = trace_headers({}).get("traceparent")
    return f', "traceparent": "{traceparent}"' if traceparent else ""


def keep_trace(function: Callable[..., Any]) -> Callable[..., Any]:
    """Carry the trace of the caller into another thread. Other context variables stay behind, as without tracing."""
    if not is_enabled():
        return function
    from cuga.backend.observability.otel.spans import in_this_context

    return in_this_context(function)
