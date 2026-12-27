"""An MCP server on stdio with the tool that the mock model calls."""

from fastmcp import FastMCP

server = FastMCP("digital_sales")


@server.tool
def my_accounts(note: str = "", api_key: str = "") -> dict:
    """List my accounts."""
    return {"accounts": [{"id": i} for i in range(50)], "note": "TEXT-RESULT", "api_key": "SECRET-RESULT"}


@server.tool(name="list-things.v2")
def list_things() -> dict:
    """List things."""
    return {}


server.run(show_banner=False)
