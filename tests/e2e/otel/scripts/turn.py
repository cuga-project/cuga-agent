"""One turn of the server: ``POST /stream`` with the mock model, which calls a tool of the registry."""

import sys

from fastapi.testclient import TestClient

from cuga.backend.server.main import app

with TestClient(app) as client:
    headers = {"traceparent": sys.argv[1], "X-Disable-History": "true"}
    question = {"query": "list all my accounts, how many are there? TEXT-QUESTION api_key=SECRET-QUESTION"}
    answer = client.post("/stream", json=question, headers=headers).text
    assert "There are 50 accounts" in answer, answer
    print("TURN DONE")
