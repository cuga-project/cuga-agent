"""Traces across processes: the span of an HTTP request, and the headers that carry the trace to the registry.

A request span is a child of the caller's span. It holds the method, the route and the status, never headers, a query
string or a body. When the host application already has a span for the request, there is no second one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from cuga.backend.observability.otel import semconv
from cuga.backend.observability.otel.facade import get_tracer
from cuga.backend.observability.otel.spans import (
    CANCELLED,
    ERROR_TYPE,
    error_name,
    is_cancelled,
    live_context,
    run_in,
    run_tool,
    safe,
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


@safe
def _open_request(scope: dict[str, Any], route: str, trust_state: bool) -> Any:
    """Continue the caller's trace. A missing or malformed ``traceparent`` starts a new one.

    The span is None when the request already has one. Nothing is written on that.
    """
    headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope["headers"]}
    if not trust_state:
        headers.pop("tracestate", None)
    current = trace.get_current_span()
    context = otel_context.set_value(_TOOL_OF_CALLER, headers.get(_TOOL_SPAN_HEADER))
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
def _end_request(span: Any, status: int | None, error: BaseException | None) -> None:
    if is_cancelled(error):
        span.set_attribute(semconv.CUGA_OUTCOME, CANCELLED)
    elif error is not None or (status or 0) >= 500:
        span.set_attribute(ERROR_TYPE, str(status) if error is None else error_name(error))
        span.set_status(Status(StatusCode.ERROR))
    if status is not None:
        span.set_attribute("http.response.status_code", status)
    span.end()


async def run_request(
    app: Callable[..., Any], scope: dict[str, Any], receive: Any, send: Any, *, route: str, trust_state: bool
) -> None:
    opened = _open_request(scope, route, trust_state)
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
        if span:
            _end_request(span, status, error)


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
