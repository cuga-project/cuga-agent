"""Child process: run the real SDK init path (CugaAgent.initialize), then emit a probe.

Exits non-zero with the traceback on stderr if initialize() raises (E3).
"""

from __future__ import annotations

import asyncio

from _probe import emit_probe, print_report
from langchain_core.tools import tool


@tool
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


async def main() -> None:
    from cuga import CugaAgent

    agent = CugaAgent(tools=[add])
    await agent.initialize()
    print("E2E_SDK_INITIALIZED", flush=True)
    print_report()
    emit_probe()


if __name__ == "__main__":
    asyncio.run(main())
