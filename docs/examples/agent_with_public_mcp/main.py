"""A CugaAgent whose tools come from one public MCP server over streamable HTTP."""

import asyncio

from fastmcp import Client
from langchain.mcp import MCPAdapter

from cuga import CugaAgent

# The cuga-apps hosted "knowledge" server (Wikipedia / arXiv / Semantic Scholar tools). It scales to zero, so the
# first request after idle can take a few seconds.
MCP_URL = "https://cuga-apps-mcp-knowledge.1gxwxi8kos9y.us-east.codeengine.appdomain.cloud/mcp"


async def load_tools():
    async with MCPAdapter(Client(MCP_URL)) as adapter:
        return await adapter.list_tools()


async def main() -> None:
    tools = await load_tools()
    print("MCP tools:", [t.name for t in tools])
    agent = CugaAgent(tools=tools)
    result = await agent.invoke("Using Wikipedia, who was Alan Turing? Answer in two sentences.")
    print(result.answer)


if __name__ == "__main__":
    asyncio.run(main())
