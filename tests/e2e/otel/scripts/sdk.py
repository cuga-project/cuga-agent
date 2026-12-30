"""Initialize a CugaAgent, then send the probe."""

import asyncio

from langchain_core.tools import tool
from probe import emit_probe

from cuga import CugaAgent


@tool
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


asyncio.run(CugaAgent(tools=[add]).initialize())
emit_probe()
print("SDK READY")
