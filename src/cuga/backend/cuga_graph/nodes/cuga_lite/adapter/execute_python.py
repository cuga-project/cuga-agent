"""The ``execute_python`` tool that ``cuga_lite_execution_mode = "hybrid"`` adds to function calling.

The bound tool is a schema only. ``plan_tool_calls`` (``fc_actions``) splices its
``code`` argument into the turn's sandbox block, after the turn's native calls, so
the code goes through the same approval check, VERIFY gate, budgets and timeout
as any other block. Inside the code every tool is an async function, earlier
results are variables, and the reply is what the code printed.
"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.benchmark_mode import is_relaxed_execution
from cuga.backend.cuga_graph.nodes.cuga_lite.executors.common.security import SecurityValidator

EXECUTE_PYTHON_NAME = "execute_python"

EXECUTE_PYTHON_DESCRIPTION = (
    "Run Python code with every tool available as an async function (`result = await tool_name(arg=...)`). "
    "Use it for anything iterative — paginating through results, looping over items, filtering, counting, "
    "summing, or acting on every item of a list — instead of many separate tool calls. Results of earlier tool "
    "calls are available as variables by name, and variables you create persist. End with print() of what you "
    "need: printed output is what you get back. Print a sample of unfamiliar data before filtering on it; if the "
    "code fails or finds nothing, inspect, fix and rerun rather than concluding. To delete, move or change items "
    "of a paged list, fetch every page first and then act on the collected ids. When the code computes content "
    "an action needs, call that action from the same code instead of retyping the data."
)

NO_OUTPUT_REPLY = "(The code ran and printed nothing. End the code with print() of what you need.)"

MISSING_CODE_REPLY = (
    "execute_python needs a non-empty `code` argument with the Python to run. Re-issue the call with it."
)

EXTRA_CODE_CALL_REPLY = (
    "Not executed: only one execute_python call runs per turn, and an earlier one in this turn ran. "
    "Put all the code in one call."
)


def _imports_sentence() -> str:
    """What the code may import on the local executor, which runs every native-mode block."""
    if is_relaxed_execution():
        return " Any standard-library module can be imported."
    allowed = sorted(m for m in SecurityValidator.ALLOWED_IMPORTS if not m.startswith("_"))
    return f" Allowed imports: {', '.join(allowed)}."


def execute_python_description() -> str:
    return EXECUTE_PYTHON_DESCRIPTION + _imports_sentence()


class ExecutePythonInput(BaseModel):
    code: str = Field(..., description="Python code to run. Await tool calls; end with print().")


async def _not_called_directly(code: str) -> str:  # pragma: no cover
    raise RuntimeError("execute_python runs inside the sandbox block; it is never called directly")


def create_execute_python_tool() -> StructuredTool:
    """The bindable ``execute_python`` schema."""
    return StructuredTool.from_function(
        coroutine=_not_called_directly,
        name=EXECUTE_PYTHON_NAME,
        description=execute_python_description(),
        args_schema=ExecutePythonInput,
    )


def call_code(args: Any) -> str:
    """The ``code`` argument of an ``execute_python`` call, or ``""`` when it is missing or blank."""
    code = args.get("code") if isinstance(args, dict) else None
    return code if isinstance(code, str) and code.strip() else ""
