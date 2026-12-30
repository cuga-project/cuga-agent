"""Traces across processes: the span of an HTTP request, and the headers that carry the trace to the registry.

A request span is a child of the caller's span. It holds the method, the route and the status, never headers, a query
string or a body. When the host application already has a span for the request, there is no second one.

A request that fails before its login has passed can come from anybody. So its span is not in the trace that the caller
names: it starts a trace of its own, and holds only the method, the route and the status.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, unquote

from opentelemetry import trace
from opentelemetry import context as otel_context
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from cuga.backend.observability.otel import semconv
from cuga.backend.observability.otel.facade import get_tracer
from cuga.backend.observability.otel.spans import (
    CANCELLED,
    ERROR_TYPE,
    SESSION_ID,
    SESSION_OF_CALLER,
    STATE_OF_REQUEST,
    USER_ID,
    error_name,
    is_cancelled,
    live_context,
    run_in,
    run_tool,
    safe,
    session_id,
    user_id,
)

# The tool whose span the caller already has: the registry must not record it again. A forged one only hides a span.
_TOOL_SPAN_HEADER = "x-cuga-tool-span"
_TOOL_OF_CALLER = otel_context.create_key("cuga-tool-of-caller")
# Recorded for a tool that the registry does not have: the name in the request can be any text.
UNKNOWN_TOOL = "unknown_tool"


def _is_of_this_request(span: Any) -> bool:
    """Whether instrumentation around CUGA's app, or a host that mounts it, already records the request.

    Not a span of the caller, one that ended, one that is sampled out (what is below it is not recorded either), or
    one that a host opened for something else.
    """
    if not span.is_recording():
        return False
    attributes = getattr(span, "attributes", None) or {}
    # The instrumentation of a mounted app has the kind INTERNAL when that of the host is around it. The kind SERVER
    # is not enough: FastMCP opens such a span for a tool, and can call the application in the same process.
    return getattr(span, "kind", None) in (SpanKind.SERVER, SpanKind.INTERNAL) and (
        "http.request.method" in attributes or "http.method" in attributes
    )


def _sent_session(headers: list[tuple[bytes, bytes]]) -> str | None:
    """The session ID in the ``baggage`` headers. The OpenTelemetry parser writes entries it cannot read to the log."""
    found = None
    for name, header in headers:  # W3C allows several of them
        for entry in header.split(b",") if name.lower() == b"baggage" else ():
            key, _, value = entry.partition(b";")[0].partition(b"=")  # "key=value;property"
            if key.strip() == SESSION_ID.encode() and value.isascii():
                found = unquote(value.decode()).strip()
    return found


def _request_context(scope: dict[str, Any]) -> Any:
    """Mark that this is a request: a user in the baggage does not count in it (see ``user_id``)."""
    return otel_context.set_value(STATE_OF_REQUEST, scope.setdefault("state", {}))


@safe
def _open_request(scope: dict[str, Any], route: str, trust_state: bool, from_users: bool) -> Any:
    """Continue the caller's trace. A missing or malformed ``traceparent`` starts a new one.

    The span is None when the request already has one. Nothing is written on that.
    """
    headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope["headers"]}
    if not trust_state:
        headers.pop("tracestate", None)
    current = trace.get_current_span()
    context = otel_context.set_value(_TOOL_OF_CALLER, headers.get(_TOOL_SPAN_HEADER), _request_context(scope))
    if from_users:  # only this value: the rest of the baggage must not reach other services
        context = otel_context.set_value(SESSION_OF_CALLER, _sent_session(scope["headers"]), context)
    if _is_of_this_request(current):
        return None, context
    if not current.get_span_context().is_valid:
        context = TraceContextTextMapPropagator().extract(headers, context)
    attributes = {
        "http.request.method": scope["method"],
        "http.route": route,
        "url.path": scope["path"],
        "url.scheme": scope.get("scheme", "http"),
    }
    span = get_tracer().start_span(
        f"{scope['method']} {route}", context, kind=SpanKind.SERVER, attributes=attributes
    )
    return span, trace.set_span_in_context(span, context)


@safe
def _end_request(
    span: Any, status: int | None, error: BaseException | None, ids: dict[str, str | None]
) -> None:
    for name, value in ids.items():
        if value:  # not at the start: a span processor of the host sees a request that is refused later
            span.set_attribute(name, value)
    if is_cancelled(error):
        span.set_attribute(semconv.CUGA_OUTCOME, CANCELLED)
    elif error is not None or (status or 0) >= 500:
        span.set_attribute(ERROR_TYPE, str(status) if error is None else error_name(error))
        span.set_status(Status(StatusCode.ERROR))
        status = status or 500  # what the server answers to an error that nobody caught
    if status is not None:
        span.set_attribute("http.response.status_code", status)
    span.end()


@safe
def _is_trusted(scope: dict[str, Any], status: int | None) -> bool:
    """Whether the IDs of the sender count: the request succeeded, or its login has passed or is off."""
    if status in (401, 403):
        return False
    if status is not None and status < 400:
        return True
    from cuga.backend.server.auth.dependencies import _auth_enabled

    state = scope.get("state") or {}
    return "auth_token_hash" in state or "run_token_passed" in state or not _auth_enabled()


@safe
def _record_refused(
    method: str, route: str, status: int | None, error: BaseException | None, started: int
) -> None:
    span = get_tracer().start_span(
        f"{method} {route}",
        otel_context.Context(),  # no parent: not the caller's trace, and not the caller's choice to record nothing
        kind=SpanKind.SERVER,
        attributes={"http.request.method": method, "http.route": route},
        start_time=started,
    )
    _end_request(span, status, error, {})


async def run_request(
    app: Callable[..., Any],
    scope: dict[str, Any],
    receive: Any,
    send: Any,
    *,
    route: str,
    trust_state: bool,
    from_users: bool,
) -> None:
    started = time.time_ns()
    opened = _open_request(scope, route, trust_state, from_users)
    span, context = opened or (None, _request_context(scope))  # None: it failed, and the request goes on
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
        if span and from_users and not _is_trusted(scope, status):
            # The first span never ends, so nobody gets it.
            _record_refused(scope["method"], route, status, error, started)
        elif span:
            ids = {SESSION_ID: session_id(context), USER_ID: user_id(context)}
            _end_request(span, status, error, ids)


@safe
def registry_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    context = live_context()
    TraceContextTextMapPropagator().inject(headers, context)
    run = run_in(context)
    if run and run.kind == "tool":
        headers[_TOOL_SPAN_HEADER] = quote(run.name)
    return headers


async def run_registry_call(
    call: Callable[[], Any], name: str, arguments: Any, is_known: Callable[[], bool]
) -> Any:
    if otel_context.get_value(_TOOL_OF_CALLER) == quote(name):
        return await call()
    recorded_name = name if safe(is_known)() else UNKNOWN_TOOL
    return await run_tool(recorded_name, call, lambda: arguments, tool_type="extension")
