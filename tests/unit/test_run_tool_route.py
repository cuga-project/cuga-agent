"""``POST /run/tool`` — one registered tool, called directly (no agent, no LLM).

The events layer's POLL pre-check calls this every few minutes to ask "did anything change?". It
must be guarded like /run, pass the call to the registry unchanged, and turn every failure into a
clean ``ok: false`` instead of a stack trace.
"""

import asyncio
import json

import pytest
from fastapi.responses import JSONResponse
from starlette.requests import Request

from cuga.backend.server import run_routes

pytestmark = pytest.mark.unit


def _request(body) -> Request:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/run/tool", "headers": []}, receive)


class _Resp:
    def __init__(self, status, text):
        self.status, self._text = status, text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _fake_session(calls, status=200, text='{"ok": true, "data": {"total": 7}}'):
    class _Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, json=None, headers=None, timeout=None):
            calls.append((url, json))
            return _Resp(status, text)

    return _Session


@pytest.fixture
def open_gate(monkeypatch):
    async def ok(request):
        return None

    monkeypatch.setattr(run_routes, "_run_auth_failure", ok)


def _call(body):
    out = asyncio.run(run_routes.run_tool(_request(body)))
    if isinstance(out, JSONResponse):
        return out.status_code, json.loads(out.body)
    return 200, out


def test_calls_the_registry_and_returns_the_parsed_result(open_gate, monkeypatch):
    import aiohttp

    calls = []
    monkeypatch.setattr(aiohttp, "ClientSession", _fake_session(calls))
    status, body = _call({"app": "repo_pulse", "tool": "repo_pulse_stars", "args": {"repo": "o/r"}})
    assert status == 200 and body == {"ok": True, "result": {"ok": True, "data": {"total": 7}}}
    url, payload = calls[0]
    assert url.endswith("/functions/call")
    assert payload == {"function_name": "repo_pulse_stars", "app_name": "repo_pulse", "args": {"repo": "o/r"}}


def test_a_registry_error_is_a_clean_502(open_gate, monkeypatch):
    import aiohttp

    monkeypatch.setattr(aiohttp, "ClientSession", _fake_session([], status=500, text="Traceback ..."))
    status, body = _call({"app": "a", "tool": "a_t"})
    assert status == 502 and body["ok"] is False and "Traceback" not in body["error"]


@pytest.mark.parametrize(
    "bad", [{"tool": "x"}, {"app": "a"}, {"app": "a", "tool": "t", "args": [1]}, [1], b"not json"]
)
def test_a_bad_body_is_refused(open_gate, bad):
    status, body = _call(bad)
    assert status == 400 and body["ok"] is False


def test_the_route_is_guarded_like_run(monkeypatch):
    async def deny(request):
        return JSONResponse({"ok": False, "error": "unauthorized"}, 401)

    monkeypatch.setattr(run_routes, "_run_auth_failure", deny)
    status, _ = _call({"app": "a", "tool": "a_t"})
    assert status == 401
