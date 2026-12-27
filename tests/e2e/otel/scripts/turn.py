"""A turn of the server through ``/stream`` or ``/run``, with the mock model, which calls a tool of the registry."""

import sys

from fastapi.testclient import TestClient

from cuga.backend.server.main import app

with TestClient(app) as client:
    headers = {"traceparent": sys.argv[1], "X-Disable-History": "true"}
    question = {
        "query": "list all my accounts, how many are there? TEXT-QUESTION api_key=SECRET-QUESTION",
        "disable_history": True,
    }
    answer = client.post(sys.argv[2], json=question, headers=headers).text
    assert "There are 50 accounts" in answer, answer
    print("TURN DONE")
