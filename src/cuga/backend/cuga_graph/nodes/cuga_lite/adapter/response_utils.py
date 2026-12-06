"""Response and metadata helpers for the Lite graph adapter."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from langchain_core.messages import AIMessage, HumanMessage

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import (
    EMPTY_RESPONSE_CORRECTION,
    EMPTY_RESPONSE_CORRECTION_KEY,
    EXECUTION_OUTPUT_PREFIX,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.bind_tools.tool_names import PROVIDER_TOOL_NAME_RE
from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.verify_result import VERIFY_BLOCKED_PREFIX


def clean_empty_response_retry_meta(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cleaned = {**(meta or {})}
    cleaned.pop(EMPTY_RESPONSE_CORRECTION_KEY, None)
    return cleaned


def reflection_current_task(state: Any) -> str:
    """Prefer ``sub_task``; else last user message that is not sandbox or VERIFY feedback."""
    if (state.sub_task or "").strip():
        return state.sub_task.strip()
    if state.chat_messages:
        feedback_prefixes = (
            EXECUTION_OUTPUT_PREFIX,
            VERIFY_BLOCKED_PREFIX,
            EMPTY_RESPONSE_CORRECTION,
        )
        for msg in reversed(state.chat_messages):
            if isinstance(msg, HumanMessage):
                content = (msg.content or "").strip()
                if content and not content.startswith(feedback_prefixes):
                    return content
    return ""


def _replay_tool_name(name: Optional[str]) -> str:
    return name if name and PROVIDER_TOOL_NAME_RE.fullmatch(name) else "unknown"


def replay_tool_call_updates(message: AIMessage) -> dict[str, Any]:
    """Get provider-safe call fields while retaining IDs for their paired replies."""
    calls: list[dict[str, Any]] = []
    changed = bool(message.invalid_tool_calls)
    for index, call in enumerate(message.tool_calls):
        name = _replay_tool_name(call.get("name"))
        if call.get("id") and name == call.get("name"):
            calls.append(call)
        else:
            calls.append({**call, "id": call.get("id") or f"call_{index}", "name": name})
            changed = True

    # Malformed arguments are replaced for replay only. Their error replies
    # still match the original call IDs.
    for index, call in enumerate(message.invalid_tool_calls):
        calls.append(
            {
                "id": call.get("id") or f"invalid_{index}",
                "name": _replay_tool_name(call.get("name")),
                "args": {},
                "type": "tool_call",
            }
        )

    if not changed:
        return {}

    updates: dict[str, Any] = {"tool_calls": calls, "invalid_tool_calls": []}
    if "tool_calls" in message.additional_kwargs:
        updates["additional_kwargs"] = {
            key: value for key, value in message.additional_kwargs.items() if key != "tool_calls"
        }
    if isinstance(message.content, list):
        updates["content"] = [
            block
            for block in message.content
            if not (isinstance(block, dict) and block.get("type") in {"tool_use", "tool_call"})
        ]
    return updates


def tool_call_kwarg_literal(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return repr(value)


def extract_code_from_response_tool_calls(response: Any) -> Optional[str]:
    """Recover fenced Python from AIMessage.tool_calls when content is empty."""
    tool_calls = getattr(response, "tool_calls", None) or (
        getattr(response, "additional_kwargs", None) or {}
    ).get("tool_calls")
    if not tool_calls:
        return None

    tool_call = tool_calls[0]
    if not isinstance(tool_call, dict):
        return None

    name = tool_call.get("name") or (tool_call.get("function") or {}).get("name")
    args = tool_call.get("args") or (tool_call.get("function") or {}).get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}

    if not name:
        return None

    args_str = ", ".join(
        f"{k}={tool_call_kwarg_literal(v)}" for k, v in (args if isinstance(args, dict) else {}).items()
    )
    return f"```python\nresult = await {name}({args_str})\nprint(result)\n```"
