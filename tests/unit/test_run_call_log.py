"""``/run`` can report which tools a run called (``record_tool_calls``), for the eventing service.

The eventing service turns a chat poll's first agent run into a code check when that run made one
simple tool call (events/poll_compile.py). It needs the app, tool and arguments of each call — not
the results — and only when it asks for them.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import RunCallLog, ToolCallTracker
from cuga.backend.server import config_store, run_routes

pytestmark = pytest.mark.unit


def _call(tool="list_issues", args=None, error=None):
    ToolCallTracker.record_call(
        tool_name=tool,
        arguments=args or {"repo": "o/r"},
        result={"secret": "x"},
        app_name="github",
        error=error,
    )


def test_the_log_records_calls_even_when_tracking_is_off_and_never_results():
    token = RunCallLog.start()
    _call()
    _call("search", {"q": "x"}, error="boom")
    calls = RunCallLog.stop(token)
    assert calls == [
        {"app": "github", "tool": "list_issues", "args": {"repo": "o/r"}, "ok": True},
        {"app": "github", "tool": "search", "args": {"q": "x"}, "ok": False},
    ]
    _call()  # not open: nothing is kept
    assert RunCallLog.calls() == []


def test_the_log_is_capped_and_copies_arguments():
    token = RunCallLog.start()
    args = {"repo": "o/r"}
    for _ in range(80):
        _call(args=args)
    args["repo"] = "changed"
    calls = RunCallLog.stop(token)
    assert len(calls) == 50 and calls[0]["args"] == {"repo": "o/r"}


@pytest.fixture
def run_app(monkeypatch):
    config_store.reset_config_db()
    run_routes._supervisor_shutting_down = False

    async def invoke(query, **kw):
        await asyncio.create_task(asyncio.to_thread(lambda: None))  # some hops, like a real run
        await asyncio.create_task(_acall())
        return SimpleNamespace(answer="done", sources=[], variables={})

    async def _acall():
        _call()

    owner = SimpleNamespace(invoke=invoke, _cuga_roster=[])
    monkeypatch.setattr(run_routes, "_run_auth_failure", AsyncMock(return_value=None))
    monkeypatch.setattr(run_routes, "_authenticated_user_id", AsyncMock(return_value=None))
    monkeypatch.setattr(run_routes, "_ASSERT_THREAD_ACCESS", AsyncMock())
    monkeypatch.setattr(run_routes, "_get_supervisor", AsyncMock(return_value=owner))
    monkeypatch.setattr(run_routes, "_release_supervisor", AsyncMock())
    monkeypatch.setattr(run_routes.events_bridge, "forwards_to_events", lambda *_: False)
    app = FastAPI()
    app.add_api_route("/run", run_routes.run_sync, methods=["POST"])
    return app


@pytest.mark.asyncio
async def test_run_returns_the_tool_calls_only_when_asked(run_app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=run_app), base_url="http://t") as c:
        asked = (await c.post("/run", json={"query": "q", "record_tool_calls": True})).json()
        plain = (await c.post("/run", json={"query": "q"})).json()
    assert asked["answer"] == "done"
    assert asked["tool_calls"] == [
        {"app": "github", "tool": "list_issues", "args": {"repo": "o/r"}, "ok": True}
    ]
    assert "tool_calls" not in plain
