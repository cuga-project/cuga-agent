"""A turn of the server through ``/stream``, ``/run`` or ``/a2a``, with the mock model, which calls a tool of the registry."""

import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient

from cuga.backend.server.a2a.runner import build_a2a_router_for_settings
from cuga.backend.server.main import app, app_state, event_stream

if sys.argv[2] == "/a2a":  # off by default; this is the runner that uses the event stream of the server
    app.include_router(build_a2a_router_for_settings(SimpleNamespace(), app_state, event_stream))

with TestClient(app) as client:
    headers = {"traceparent": sys.argv[1], "X-Disable-History": "true"}
    question = {
        "query": "list all my accounts, how many are there? TEXT-QUESTION api_key=SECRET-QUESTION",
        "disable_history": True,
    }
    if sys.argv[2] == "/a2a":
        parts = [{"kind": "text", "text": question["query"]}]
        message = {"role": "user", "messageId": "m", "kind": "message", "parts": parts}
        question = {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": message}}
    answer = client.post(sys.argv[2], json=question, headers=headers).text
    assert "There are 50 accounts" in answer, answer
    print("TURN DONE")
