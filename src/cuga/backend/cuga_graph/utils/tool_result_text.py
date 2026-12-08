"""Text framing for tool results replayed as user messages."""

EXECUTION_OUTPUT_PREFIX = "Execution output:"
_TOOL_RESULT_PREFIX = "Tool result ("


def render_tool_result_text(name: str | None, content: object) -> str:
    return f"{_TOOL_RESULT_PREFIX}{name or 'tool'}):\n{content}"


def is_rendered_tool_result(content: str) -> bool:
    return content.startswith((EXECUTION_OUTPUT_PREFIX, _TOOL_RESULT_PREFIX))
