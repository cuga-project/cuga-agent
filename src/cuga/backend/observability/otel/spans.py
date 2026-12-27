"""Creates and ends CUGA's own spans: names, parents, errors, content and tool metrics.

``hooks.py`` imports this module only while native OTel is on. No function here may break the code that it
records: ``_safe`` turns a failure into a log line.

A ``Run`` is an open span with what CUGA knows about it. It travels in the OpenTelemetry context, so it follows
the span through tasks, and tells later spans their agent, their conversation and whether a tool is already recorded.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import sys
import time
import traceback
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from cuga.backend.observability.otel import bootstrap, semconv
from cuga.backend.observability.otel.facade import get_meter, get_tracer
from cuga.backend.observability.otel.redaction import clean

# From the core conventions, which semconv.py does not pin.
ERROR_TYPE = "error.type"
OTHER_ERROR = "_OTHER"

_RUN = otel_context.create_key("cuga-run")
# Sent with a call to the registry from inside a tool span: the registry must not record the same tool again.
# A forged one only hides a span.
_TOOL_SPAN_HEADER = "x-cuga-tool-span"
_CALLER_HAS_TOOL_SPAN = otel_context.create_key("cuga-caller-has-tool-span")
_EXECUTE_CODE = "execute_code"
_DELEGATE = "delegate_to_"
# CUGA's own words for a failure without an exception: a tool that returned an error, a code block that did not end.
_TOOL_ERROR, _AGENT_ERROR = "tool_error", "agent_error"
_FAILURES = frozenset({_TOOL_ERROR, _AGENT_ERROR, "timeout", "budget", "unfinished"})
_DURATION_BUCKETS = [0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92]
_TOKEN_BUCKETS = [4**n for n in range(14)]  # 1, 4, 16 ... 67108864


@dataclass(eq=False)
class Run:
    kind: str  # "agent", "step", "chat", "tool" or "code"
    span: Any
    outer: Any  # the context in which the span was opened
    name: str | None = None
    parent: Run | None = None
    agent_name: str | None = None
    agent_steps: bool = False  # some steps of this run's graph are agents (langchain_handler.AGENT_STEPS)
    conversation_id: str | None = None
    metric: dict[str, Any] = field(default_factory=dict)
    failure: BaseException | str | None = None  # reported by the code itself, without raising
    failure_message: str | None = None
    started: float = field(default_factory=time.perf_counter)
    ended: bool = False
    # Opened by the LangChain handler, which cannot detach it: after its end it can still be the current one.
    from_callback: bool = False
    claimed: bool = False  # a tool: LangChain already reported the same call
    unfinished: set[Run] = field(default_factory=set)  # callback runs below this one that have not ended


def _safe(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except Exception as e:
            logger.warning(
                f"Native OTel: {function.__name__} failed, a span is incomplete: {type(e).__name__}"
            )
            logger.opt(exception=e).debug("Native OTel failure")
            return None

    return wrapped


def _live_context() -> Any:
    """The current context, without the ended spans that LangChain callbacks left in it."""
    context = otel_context.get_current()
    while (run := context.get(_RUN)) and run.ended and run.from_callback:
        if trace.get_current_span(context) is not run.span:  # someone else's span is open below it
            break
        context = run.outer
    return context


def current_run() -> Run | None:
    return _live_context().get(_RUN)


# --- Start and end


def open_run(
    kind: str,
    span_name: str,
    attributes: dict[str, Any],
    *,
    name: str | None = None,
    span_kind: SpanKind = SpanKind.INTERNAL,
    from_callback: bool = False,
    conversation_id: str | None = None,
) -> Run:
    """Start a span under the current one. The caller attaches it (``attach``) and ends it (``end_run``)."""
    context = _live_context()
    parent = context.get(_RUN)
    run = Run(kind, None, context, name=name, parent=parent, from_callback=from_callback)
    if parent:
        run.agent_name, run.agent_steps = parent.agent_name, parent.agent_steps
        run.conversation_id = parent.conversation_id
    if conversation_id:
        run.conversation_id = conversation_id
    if run.conversation_id:
        attributes = {**attributes, semconv.GEN_AI_CONVERSATION_ID: run.conversation_id}
    run.span = get_tracer().start_span(span_name, context, kind=span_kind, attributes=attributes)
    if parent and from_callback:
        parent.unfinished.add(run)
    return run


def attach(run: Run) -> Any:
    """Make the span current for the code that runs now. Returns the token for ``detach``."""
    return otel_context.attach(
        otel_context.set_value(_RUN, run, trace.set_span_in_context(run.span, run.outer))
    )


detach = otel_context.detach


@_safe
def set_content(run: Run, name: str, value: Any) -> None:
    """Record prompts, answers, tool data or code: only with ``capture_message_content``, without credentials.

    Checked here and not only at export, because CUGA does not filter the export of a host's own provider.
    """
    policy = bootstrap.content()
    if policy.capture and run.span.is_recording():
        run.span.set_attribute(name, clean(value, policy.max_length))


def _error_type(error: BaseException | str) -> str:
    """A word from a small set. Model-written code can invent class names, and they can hold private text."""
    if isinstance(error, str):
        builtin = getattr(sys.modules["builtins"], error, None)
        known = isinstance(builtin, type) and issubclass(builtin, BaseException)
        return error if known or error in _FAILURES else OTHER_ERROR
    cls = type(error)
    module = sys.modules.get(cls.__module__)
    return cls.__name__ if getattr(module, cls.__qualname__, None) is cls else OTHER_ERROR


def _is_pause(error: BaseException) -> bool:
    if getattr(error, "traced_as_pause", False):
        return True
    langgraph = sys.modules.get("langgraph.errors")  # not loaded: it cannot be one of its signals
    return langgraph is not None and isinstance(error, langgraph.GraphBubbleUp)


def _record_exception(run: Run, error: BaseException, error_type: str) -> None:
    attributes = {"exception.type": error_type}
    policy = bootstrap.content()
    if policy.capture:
        text = "".join(traceback.format_exception(error))
        attributes["exception.message"] = clean(str(error), policy.max_length)
        attributes["exception.stacktrace"] = clean(text, policy.max_length)
    run.span.add_event("exception", attributes)
    if run.kind in ("tool", "code"):
        _log_tool_exception(run, attributes)


def _log_tool_exception(run: Run, attributes: dict[str, Any]) -> None:
    """The same exception as a log record. CUGA sets up no log export: only a host's own logger provider sends it."""
    from opentelemetry._logs import LogRecord, SeverityNumber, get_logger  # still private in the API

    get_logger("cuga").emit(
        LogRecord(
            timestamp=time.time_ns(),
            context=trace.set_span_in_context(run.span, run.outer),
            severity_number=SeverityNumber.WARN,
            severity_text="WARN",
            attributes=attributes,
            event_name=semconv.GEN_AI_EXECUTE_TOOL_EXCEPTION,
        )
    )


def _settle_unfinished(run: Run, error: BaseException | str | None) -> None:
    """LangChain reports no end for some calls that are cancelled. End them with the agent run, or with the
    cancelled run around them. Otherwise hand them to the next run outside: they may still be working."""
    if run.parent:
        run.parent.unfinished.discard(run)
    unfinished, run.unfinished = run.unfinished, set()
    cancelled = isinstance(error, (asyncio.CancelledError, GeneratorExit))
    for child in unfinished:
        if cancelled or run.kind == "agent":
            end_run(child, asyncio.CancelledError())
        elif run.parent:
            run.parent.unfinished.add(child)


@_safe
def end_run(run: Run, error: BaseException | str | None = None, message: str | None = None) -> None:
    """End the span once. A cancelled or paused run is not an error."""
    if run.ended:
        return
    run.ended = True
    try:
        _settle_unfinished(run, error)
        if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
            run.span.set_attribute(semconv.CUGA_CANCELLED, True)
        elif isinstance(error, BaseException) and _is_pause(error):
            if run.kind in ("tool", "code"):
                run.span.set_attribute(semconv.CUGA_TOOL_PAUSED, True)
        elif (error := run.failure or error) is not None:
            error_type = _error_type(error)
            run.metric[ERROR_TYPE] = error_type
            run.span.set_attribute(ERROR_TYPE, error_type)
            if isinstance(error, BaseException):
                _record_exception(run, error, error_type)
                message = str(error)
            message = message or run.failure_message
            policy = bootstrap.content()
            text = clean(message, policy.max_length) if policy.capture and message else None
            run.span.set_status(Status(StatusCode.ERROR, text))
        _record_duration(run)
    finally:
        run.span.end()


# --- Metrics


@functools.lru_cache(maxsize=None)
def _histogram(name: str) -> Any:
    unit, buckets = ("{token}", _TOKEN_BUCKETS) if name.endswith("_tokens") else ("s", _DURATION_BUCKETS)
    return get_meter().create_histogram(name, unit=unit, explicit_bucket_boundaries_advisory=buckets)


def record_metric(run: Run, name: str, value: float) -> None:
    if bootstrap.metrics_enabled():
        _histogram(name).record(value, run.metric)


def _record_duration(run: Run) -> None:
    if run.kind == "chat":
        name = semconv.GEN_AI_CLIENT_INFERENCE_DURATION
    elif run.kind in ("tool", "code"):
        name = semconv.GEN_AI_EXECUTE_TOOL_DURATION
        if run.agent_name:
            run.metric[semconv.GEN_AI_AGENT_NAME] = run.agent_name
    else:
        return
    record_metric(run, name, time.perf_counter() - run.started)


# --- Tools and code


def _named_arguments(call: Callable[..., Any], args: tuple, kwargs: dict[str, Any]) -> dict[str, Any]:
    if not args:
        return kwargs
    try:
        signature = inspect.signature(call)
        bound = signature.bind(*args, **kwargs).arguments
    except (TypeError, ValueError):  # the call itself reports wrong arguments
        return {"args": list(args), **kwargs}
    named: dict[str, Any] = {}
    for name, value in bound.items():
        if signature.parameters[name].kind is inspect.Parameter.VAR_KEYWORD:
            named.update(value)
        else:
            named[name] = value
    return named


@_safe
def open_tool(
    name: str,
    arguments: Callable[[], Any],
    *,
    kind: str = "tool",
    tool_type: str | None = None,
    from_callback: bool = False,
) -> Run:
    attributes = {semconv.GEN_AI_OPERATION_NAME: "execute_tool", semconv.GEN_AI_TOOL_NAME: name}
    if tool_type:
        attributes[semconv.GEN_AI_TOOL_TYPE] = tool_type
    metric = {k: v for k, v in attributes.items() if k != semconv.GEN_AI_OPERATION_NAME}
    if (parent := current_run()) and parent.agent_name:
        attributes[semconv.GEN_AI_AGENT_NAME] = parent.agent_name
    run = open_run(kind, f"execute_tool {name}", attributes, name=name, from_callback=from_callback)
    run.metric = metric
    if bootstrap.content().capture:
        set_content(run, semconv.GEN_AI_TOOL_CALL_ARGUMENTS, arguments())
    return run


def _reported_error(result: Any) -> tuple[bool, str | None]:
    """Whether a tool returned an error as data: ``{"error": ...}`` or ``{"status": "exception"}``."""
    if isinstance(result, list) and len(result) == 1:  # MCP: the data is JSON text
        text = getattr(result[0], "text", None)
        if isinstance(text, str) and text.startswith("{") and ('"error"' in text or '"exception"' in text):
            try:
                result = json.loads(text)
            except ValueError:
                pass
    if isinstance(result, dict):
        if result.get("status") == "exception":
            return True, str(result.get("message") or "")
        if result.get("error"):
            return True, str(result["error"])
    return False, None


@_safe
def end_tool(run: Run, result: Any) -> None:
    set_content(run, semconv.GEN_AI_TOOL_CALL_RESULT, result)
    failed, message = _reported_error(result)
    end_run(run, _TOOL_ERROR if failed else None, message)


async def run_tool(
    name: str,
    call: Callable[..., Any],
    args: tuple,
    kwargs: dict[str, Any],
    *,
    arguments: Any = None,
    tool_type: str | None = None,
) -> Any:
    """``arguments``: what to record instead of ``args`` and ``kwargs``."""
    recorded = (lambda: _named_arguments(call, args, kwargs)) if arguments is None else (lambda: arguments)
    run = open_tool(name, recorded, tool_type=tool_type)
    if run is None:
        return await call(*args, **kwargs)
    token = attach(run)
    try:
        result = await call(*args, **kwargs)
    except BaseException as e:
        end_run(run, e)
        raise
    finally:
        detach(token)
    end_tool(run, result)
    return result


async def run_code(call: Callable[..., Any], code: str) -> Any:
    """``call`` runs a code block and returns ``(output, new variables)``."""
    run = open_tool(_EXECUTE_CODE, lambda: {"code": code}, kind="code", tool_type="extension")
    if run is None:
        return await call()
    token = attach(run)
    try:
        output, new_vars = await call()
    except BaseException as e:
        end_run(run, e)
        raise
    finally:
        detach(token)
    end_tool(run, output)
    return output, new_vars


def _code_run() -> Run | None:
    # Only the innermost run: a fact about a block of a sub-agent must not reach the block that called it.
    run = current_run()
    return run if run and run.kind == "code" else None


@_safe
def code_runs_in(sandbox: str) -> None:
    if run := _code_run():
        run.span.set_attribute(semconv.CUGA_SANDBOX_KIND, sandbox)


@_safe
def code_failed(error: BaseException | str) -> None:
    run = _code_run()
    if run and run.failure is None:  # the first report is the most precise one
        run.failure = error


# --- Agents


def _agent_name(entry: str, parent: Run | None) -> str | None:
    """The name of a sub-agent is known only from the tool that started it. A spawned agent has none."""
    if parent and parent.kind == "tool" and parent.name:
        if parent.name.startswith(_DELEGATE):
            return parent.name.removeprefix(_DELEGATE)
        if parent.name == "spawn_agent":
            return None
    return "CugaSupervisor" if entry == "cuga.supervisor" else "CugaAgent"


def _user_turn(message: Any) -> Any:
    if isinstance(message, (list, tuple)):  # the history: only its last message is the turn
        message = message[-1] if message else None
    return getattr(message, "content", message)


def _text_message(role: str, text: Any, **more: str) -> list[dict[str, Any]]:
    return [{"role": role, "parts": [{"type": "text", "content": text}], **more}]


def note_conversation(run: Run, thread_id: Any) -> None:
    """Complete an agent run that began without a thread ID; the graph always has one."""
    while run.kind != "agent" and run.parent:
        run = run.parent
    if run.kind == "agent" and not run.conversation_id and isinstance(thread_id, str):
        run.conversation_id = thread_id
        run.span.set_attribute(semconv.GEN_AI_CONVERSATION_ID, thread_id)


class AgentRun:
    """One ``invoke_agent`` span. ``close`` works from any context: it does not touch the current span."""

    def __init__(self, run: Run) -> None:
        self._run = run

    @_safe
    def end(self, output: Any = None, error: str | None = None) -> None:
        """What the run returned; the span stays open until ``close``. The last call counts."""
        if self._run.ended:
            return
        if output and isinstance(output, str):
            answer = _text_message("assistant", output, finish_reason="stop")
            set_content(self._run, semconv.GEN_AI_OUTPUT_MESSAGES, answer)
        if error and error.startswith("cancelled"):  # as the SDK words it
            self.close(asyncio.CancelledError())
        elif error:
            self._run.failure, self._run.failure_message = _AGENT_ERROR, error

    def close(self, error: BaseException | None = None) -> None:
        end_run(self._run, error)


@_safe
def start_agent(
    entry: str, message: Any, thread_id: str | None, *, agent_steps: bool = False
) -> AgentRun | None:
    """Open the span of an agent run, and record its graph. Changes the current context.

    None when this call is already part of a run: ``invoke`` calls itself again when a hook sends an answer back.
    """
    from cuga.backend.observability.otel.langchain_handler import CugaTracingHandler, active_handler

    parent = current_run()
    if parent and parent.kind == "agent" and not parent.ended:
        return None
    name = _agent_name(entry, parent)
    attributes = {semconv.GEN_AI_OPERATION_NAME: "invoke_agent"}
    if name:
        attributes[semconv.GEN_AI_AGENT_NAME] = name
    if parent is None:
        attributes[semconv.CUGA_AGENT_VERSION] = bootstrap.cuga_version()
    span_name = f"invoke_agent {name}" if name else "invoke_agent"
    run = open_run("agent", span_name, attributes, conversation_id=thread_id)
    run.agent_name, run.agent_steps = name, agent_steps
    if turn := _user_turn(message):
        set_content(run, semconv.GEN_AI_INPUT_MESSAGES, _text_message("user", turn))
    attach(run)
    if active_handler.get() is None:  # a sub-agent inherits the handler: a second one would record all twice
        active_handler.set(CugaTracingHandler())
    return AgentRun(run)


@contextmanager
def agent_run(entry: str, message: Any, thread_id: str | None) -> Iterator[Any]:
    """An ``invoke_agent`` span around the block. After it, the caller has its own context again."""
    from cuga.backend.observability.otel.hooks import NO_AGENT_RUN
    from cuga.backend.observability.otel.langchain_handler import active_handler

    context, handler = otel_context.get_current(), active_handler.get()
    token = otel_context.attach(context)
    run = start_agent(entry, message, thread_id)
    try:
        yield run or NO_AGENT_RUN
    except BaseException as e:
        if run:
            run.close(e)
        raise
    finally:
        if run:
            run.close()
        active_handler.set(handler)
        otel_context.detach(token)


@_safe
def _read_event(run: AgentRun, event: Any) -> None:
    """The answer or the error in an event of the server's stream (``event: <name>``, then ``data: <data>``)."""
    if not isinstance(event, str) or not event.startswith(
        ("event: Answer", "event: Error", "event: Stopped")
    ):
        return
    name, _, rest = event.partition("\n")
    data = "\n".join(line.removeprefix("data: ") for line in rest.strip().split("\n"))
    if name == "event: Error":
        run.end(error=data)
    elif name == "event: Stopped":
        run.close(asyncio.CancelledError())
    elif name == "event: Answer":
        try:
            answer = json.loads(data)
        except ValueError:
            answer = data
        run.end(answer.get("data") if isinstance(answer, dict) else data)


@types.coroutine
def _in_context(context: contextvars.Context, awaitable: Any) -> Any:
    """Await in the caller's task, but with ``context`` as the current one."""
    iterator = awaitable.__await__()
    step, value = iterator.send, None
    while True:
        try:
            waiting = context.run(step, value)
        except StopIteration as done:
            return done.value
        try:
            step, value = iterator.send, (yield waiting)
        except BaseException as e:
            step, value = iterator.throw, e


async def trace_stream(stream: Any, message: Any, thread_id: str | None) -> Any:
    """The events of ``stream``, recorded as one agent run.

    A generator has no context of its own: it runs in that of whoever asks for the next event, and an early close
    can come from another task. So all its steps run in one saved context.
    """
    context = contextvars.copy_context()
    run = context.run(start_agent, "cuga.stream", message, thread_id, agent_steps=True)
    error = None
    try:
        while True:
            try:
                event = await _in_context(context, stream.__anext__())
            except StopAsyncIteration:
                return
            if run:
                _read_event(run, event)
            yield event
    except BaseException as e:
        error = e
        raise
    finally:
        try:
            await _in_context(context, stream.aclose())
        finally:
            if run:
                run.close(error)


# --- HTTP


@_safe
def _open_request(scope: dict[str, Any]) -> Any:
    """Continue the caller's trace. A missing or malformed ``traceparent`` starts a new one."""
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope["headers"]}
    context = otel_context.get_current()
    if (
        not trace.get_current_span(context).get_span_context().is_valid
    ):  # else a host's own server span is open
        context = TraceContextTextMapPropagator().extract(headers, context)
    attributes = {
        "http.request.method": scope["method"],
        "http.route": scope["path"],
        "url.path": scope["path"],
        "url.scheme": scope.get("scheme", "http"),
    }
    name = f"{scope['method']} {scope['path']}"
    span = get_tracer().start_span(name, context, kind=SpanKind.SERVER, attributes=attributes)
    context = otel_context.set_value(_CALLER_HAS_TOOL_SPAN, headers.get(_TOOL_SPAN_HEADER) == "1", context)
    return span, trace.set_span_in_context(span, context)


@_safe
def _end_request(span: Any, status: int | None, error: BaseException | None) -> None:
    if isinstance(error, asyncio.CancelledError):
        span.set_attribute(semconv.CUGA_CANCELLED, True)
    elif error is not None:
        span.set_attribute(ERROR_TYPE, _error_type(error))
        span.set_status(Status(StatusCode.ERROR))
    elif status is not None and status >= 500:
        span.set_attribute(ERROR_TYPE, str(status))
        span.set_status(Status(StatusCode.ERROR))
    if status is not None:
        span.set_attribute("http.response.status_code", status)
    span.end()


async def run_request(app: Callable[..., Any], scope: dict[str, Any], receive: Any, send: Any) -> None:
    opened = _open_request(scope)
    if opened is None:
        return await app(scope, receive, send)
    span, context = opened
    status = error = None

    async def send_and_note(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        await send(message)

    token = otel_context.attach(context)
    try:
        await app(scope, receive, send_and_note)
    except BaseException as e:
        error = e
        raise
    finally:
        otel_context.detach(token)
        _end_request(span, status, error)


@_safe
def _registry_headers() -> dict[str, str]:
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    headers: dict[str, str] = {}
    context = _live_context()
    TraceContextTextMapPropagator().inject(headers, context)
    run = context.get(_RUN)
    if run and run.kind == "tool":
        headers[_TOOL_SPAN_HEADER] = "1"
    return headers


def registry_headers() -> dict[str, str]:
    return _registry_headers() or {}


async def run_registry_call(call: Callable[[], Any], name: str, arguments: Any) -> Any:
    if otel_context.get_value(_CALLER_HAS_TOOL_SPAN):
        return await call()
    return await run_tool(name, call, (), {}, arguments=arguments, tool_type="extension")


def in_this_context(function: Callable[..., Any]) -> Callable[..., Any]:
    from cuga.backend.observability.otel import langchain_handler

    context, handler = otel_context.get_current(), langchain_handler.active_handler.get()

    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        token = otel_context.attach(context)
        handler_token = langchain_handler.active_handler.set(handler)
        try:
            return function(*args, **kwargs)
        finally:
            langchain_handler.active_handler.reset(handler_token)
            otel_context.detach(token)

    return wrapped
