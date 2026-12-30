"""Code in a real execd sandbox: a turn of the server, then a tool that a hook blocks. Arguments: port, traceparent."""

import asyncio
import json
import sys
import urllib.request
from types import SimpleNamespace

import uvicorn
from langchain_core.tools import StructuredTool
from probe import flush

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.code_executor import CodeExecutor
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.execd.execd_executor import ExecdExecutor
from cuga.backend.cuga_graph.state.agent_state import VariablesManager
from cuga.backend.hooks import AgentHooks, HookRegistry, wrap_tools_with_hooks
from cuga.backend.observability.otel import hooks
from cuga.backend.server.main import app


def turn() -> None:
    headers = {"traceparent": sys.argv[2], "Content-Type": "application/json", "X-Disable-History": "true"}
    question = json.dumps({"query": "list all my accounts, how many are there? TEXT-QUESTION"}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{sys.argv[1]}/stream", question, headers)
    with urllib.request.urlopen(request, timeout=120) as response:
        answer = response.read().decode()
    assert "There are 50 accounts" in answer, answer


class Guard(AgentHooks):
    def before_tool_call(self, tool, args):
        return "not allowed"


async def blocked() -> None:
    async def delete() -> None:
        """Delete."""

    tools = [StructuredTool.from_function(coroutine=delete, name="delete")]
    (tool,) = wrap_tools_with_hooks(tools, HookRegistry([Guard()]))
    state = SimpleNamespace(variables_manager=VariablesManager(), service_scope=None)
    with hooks.agent_run("cuga.invoke", "x", "blocked"):
        output, _ = await CodeExecutor.eval_with_tools_async(
            "await delete()", {"delete": tool.coroutine}, state, "blocked", ["x"], mode="execd"
        )
    assert "not allowed" in output, output
    await ExecdExecutor.release_thread("blocked")


async def main() -> None:
    # A real port: the sandbox calls the tools through it.
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        assert not serving.done(), "the server did not start"
        await asyncio.sleep(0.2)
    try:
        await asyncio.to_thread(turn)
        await blocked()
    finally:
        server.should_exit = True
        await serving


asyncio.run(main())
flush()
print("EXECD DONE")
