"""Several agents on one server, and the same question to an SDK agent, with the mock model.

The trace ID of a turn of the server is its number. The turn of the SDK is the only other trace.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from cuga import CugaAgent
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.combined import CombinedToolProvider
from cuga.backend.llm.load_test_mock import LoadTestMockChatModel
from cuga.backend.server.main import app

QUESTION = "list all my accounts, how many are there? TEXT-QUESTION"
DELEGATE = f"```python\nprint(await delegate_to_sales(task={QUESTION!r}))\n```"
CALLER = "b7ad6b7169203331"

pick_content = LoadTestMockChatModel._pick_content


def delegate_first(self, messages) -> str:
    """The model of a supervisor calls its sub-agent, and not the tool of that agent."""
    answer = pick_content(self, messages)
    supervisor = any("delegate_to_sales" in str(m.content) for m in messages if m.type == "system")
    return DELEGATE if supervisor and "digital_sales_my_accounts" in answer else answer


LoadTestMockChatModel._pick_content = delegate_first


with TestClient(
    app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)
) as client:  # manage: local callers only

    def post(path: str, body: dict, **headers: str) -> str:
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 200, response.text
        return response.text

    def publish(agent_id: str, name: str, **config) -> None:
        agent = {"name": name, "kind": "supervisor" if "supervisor" in config else "single"}
        if agent_id != "cuga-default" and f'"{agent_id}"' not in client.get("/api/agents").text:
            post("/api/agents", {**agent, "name": agent_id})
        body = {"agent": agent, "tools": [{"name": "digital_sales"}], **config}
        post(f"/api/manage/config?agent_id={agent_id}", {"config": body})

    def turn(number: int, agent_id: str, **headers: str) -> None:
        headers = {"X-Agent-ID": agent_id, "traceparent": f"00-{number:032x}-{CALLER}-01", **headers}
        answer = post("/stream", {"query": QUESTION}, **headers)
        assert "There are 50 accounts" in answer, answer

    turn(1, "cuga-default")  # nothing is stored: no name, no version
    publish("sales", "Sales one")
    publish("sales", "Sales two")
    publish("support", "Support")
    with ThreadPoolExecutor() as pool:  # at the same time
        list(pool.map(turn, (2, 3), ("sales", "support")))
    publish("sales", "Sales three")
    turn(4, "sales")
    turn(5, "sales", **{"X-Use-Draft": "true"})
    publish("desk", "Desk", supervisor={"subAgents": [{"kind": "internal", "ref": "sales"}]}, tools=[])
    turn(6, "desk")
    publish("cuga-default", "Main")
    turn(7, "cuga-default")
    # A stored supervisor with the ID "cuga" answers every /run.
    publish("cuga", "Front desk", supervisor={"subAgents": [{"kind": "internal", "ref": "sales"}]}, tools=[])
    publish(
        "cuga", "Front desk two", supervisor={"subAgents": [{"kind": "internal", "ref": "sales"}]}, tools=[]
    )
    answer = post("/run", {"query": QUESTION}, traceparent=f"00-{8:032x}-{CALLER}-01")
    assert "There are 50 accounts" in answer, answer

    agent = CugaAgent(tool_provider=CombinedToolProvider(app_names=["digital_sales"]))
    result = asyncio.run(agent.invoke(QUESTION, thread_id="sdk"))
    assert "There are 50 accounts" in result.answer, result
    print("TURNS DONE")
