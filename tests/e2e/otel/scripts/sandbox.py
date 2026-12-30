"""Model code in an "E2B" sandbox. Only the sandbox is replaced: the program that CUGA generates for it runs in a
process of its own, without CUGA and without any OpenTelemetry setting."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace

from probe import flush

from cuga.backend.cuga_graph.nodes.cuga_agent_core.execution.code_extraction import make_tool_awaitable
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.code_executor import CodeExecutor
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.registry import create_tool_from_api_dict
from cuga.backend.cuga_graph.state.agent_state import VariablesManager
from cuga.backend.observability.otel import hooks
from cuga.backend.observability.otel.bootstrap import init_otel
from cuga.backend.tools_env.code_sandbox import e2b_sandbox


class Sandbox:
    sandbox_id = "sandbox-1"

    @classmethod
    def create(cls, timeout: int) -> "Sandbox":
        return cls()

    def run_code(self, code: str) -> SimpleNamespace:
        main = "import ast, asyncio, sys, types\n"
        main += "cell = compile(sys.stdin.read(), 'cell', 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)\n"
        main += "result = types.FunctionType(cell, {'__name__': '__main__'})()\n"
        main += "result is None or asyncio.run(result)\n"
        command = [sys.executable, "-I", "-c", main]
        done = subprocess.run(command, input=code, env={}, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert "OTEL" not in code and "opentelemetry" not in code
        return SimpleNamespace(error=None, logs=SimpleNamespace(stdout=[done.stdout], stderr=[]))


async def main() -> None:
    init_otel()
    e2b_sandbox.E2B_AVAILABLE, e2b_sandbox.Sandbox = True, Sandbox
    state = SimpleNamespace(variables_manager=VariablesManager(), service_scope=None)
    tool = create_tool_from_api_dict("digital_sales_my_accounts", {}, "digital_sales")
    code = "print(await digital_sales_my_accounts(note='TEXT-ARGUMENT', api_key='SECRET-ARGUMENT'))"
    with hooks.agent_run("cuga.invoke", "TEXT-QUESTION", "thread-1"):
        output, _ = await CodeExecutor.eval_with_tools_async(
            code,
            {tool.name: make_tool_awaitable(tool.func)},
            state,
            "thread-1",
            ["digital_sales"],
            mode="e2b",
        )
    assert "TEXT-RESULT" in output, output
    print("SANDBOX DONE")


asyncio.run(main())
flush()
