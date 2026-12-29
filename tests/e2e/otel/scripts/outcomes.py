"""Turns of the server that end in different ways, with the mock model. The trace ID of a turn is its number."""

import json
from datetime import datetime

from fastapi.testclient import TestClient

from cuga.backend.llm.load_test_mock import LoadTestMockChatModel
from cuga.backend.server.main import app

QUESTION = "list all my accounts, how many are there? TEXT-QUESTION"
DELEGATE = f"```python\nprint(await delegate_to_guarded(task={QUESTION!r}))\n```"
CALLER = "b7ad6b7169203331"
pick_content = LoadTestMockChatModel._pick_content


def delegate_first(self, messages) -> str:
    """The model of a supervisor calls its sub-agent, and not the tool of that agent."""
    answer = pick_content(self, messages)
    supervisor = any("delegate_to_guarded" in str(m.content) for m in messages if m.type == "system")
    return DELEGATE if supervisor and "digital_sales_my_accounts" in answer else answer


LoadTestMockChatModel._pick_content = delegate_first

with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:

    def publish(agent_id: str, policies: list, **config) -> None:
        kind = "supervisor" if "supervisor" in config else "single"
        client.post("/api/agents", json={"name": agent_id, "kind": kind}).raise_for_status()
        config = {"agent": {"name": agent_id, "kind": kind}, "policies": {"policies": policies}, **config}
        answer = client.post(f"/api/manage/config?agent_id={agent_id}", json={"config": config})
        assert answer.status_code == 200, answer.text

    def turn(number: int, agent_id: str, body: dict, thread_id: str = "") -> tuple[str, str]:
        """The events and the conversation of the turn."""
        headers = {"X-Agent-ID": agent_id, "traceparent": f"00-{number:032x}-{CALLER}-01"}
        if thread_id:
            headers["X-Thread-ID"] = thread_id
        response = client.post("/stream", json=body, headers=headers)
        assert response.status_code == 200, response.text
        _, created, rest = response.text.partition("event: thread_created\ndata: ")
        return response.text, rest.split("\n")[0] if created else thread_id

    def answer(confirmed: bool) -> dict:
        now = datetime.now().isoformat()
        return {
            "action_id": "tool_approval",
            "response_type": "confirmation",
            "confirmed": confirmed,
            "timestamp": now,
        }

    def approval(tool: str) -> dict:
        texts = {"name": "Ask first", "description": "Ask", "approval_message": "May I?"}
        return {"id": f"ask-{tool}", "policy_type": "tool_approval", "required_tools": [tool], **texts}

    guard = {
        "id": "guard", "name": "No", "description": "No", "policy_type": "intent_guard",
        "triggers": [{"type": "keyword", "value": ["forbidden"], "target": "intent"}],
        "response": {"response_type": "natural_language", "content": "Not allowed."},
    }  # fmt: skip
    question, tools = {"query": QUESTION}, [{"name": "digital_sales"}]
    publish("guarded", [approval("digital_sales_my_accounts"), guard], tools=tools)
    sub_agents = {"subAgents": [{"kind": "internal", "ref": "guarded"}]}
    publish("desk", [approval("delegate_to_guarded")], tools=[], supervisor=sub_agents)

    threads = {}
    for number, agent_id in ((1, "guarded"), (3, "guarded"), (5, "desk")):
        events, threads[number] = turn(number, agent_id, question)
        assert "SuggestHumanActions" in events and "There are 50 accounts" not in events, events
    events, _ = turn(2, "guarded", answer(True), threads[1])
    assert "There are 50 accounts" in events, events
    events, _ = turn(4, "guarded", answer(False), threads[3])
    assert "There are 50 accounts" not in events, events
    events, _ = turn(6, "guarded", {"query": "this is forbidden"})
    assert "Not allowed." in events, events
    print("THREADS", json.dumps(threads))
