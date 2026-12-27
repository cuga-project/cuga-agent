"""The span of an HTTP request that starts agent work or a tool call, as a child of the caller's span.

Only the routes below get a span: the server also answers many small requests of its UI. The span holds the
method, the route and the status, never headers, a query string or a body.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from cuga.backend.observability.otel.facade import is_enabled

SERVER_ROUTES = frozenset({"/stream", "/run", "/extension/agent_query", "/a2a", "/"})  # the last two: A2A
REGISTRY_ROUTES = frozenset({"/functions/call"})


class RequestSpans:
    """ASGI middleware. While native OTel is off, it only passes the request on."""

    def __init__(self, app: Callable[..., Awaitable[None]], routes: frozenset[str]) -> None:
        self.app = app
        self.routes = routes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] not in self.routes
            or not is_enabled()
        ):
            await self.app(scope, receive, send)
            return
        from cuga.backend.observability.otel.spans import run_request

        await run_request(self.app, scope, receive, send)
