"""Response and metadata helpers for the Lite graph adapter."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from langchain_core.messages import AIMessage

from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import EMPTY_RESPONSE_CORRECTION_KEY
from cuga.backend.cuga_graph.nodes.cuga_lite.bind_tools.tool_names import PROVIDER_TOOL_NAME_RE
from cuga.backend.cuga_graph.utils.message_utils import active_user_task_text
from cuga.backend.cuga_graph.utils.surrogates import remove_raw_tool_call_updates
from cuga.backend.llm.finish_reason import is_response_truncated


def clean_empty_response_retry_meta(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cleaned = {**(meta or {})}
    cleaned.pop(EMPTY_RESPONSE_CORRECTION_KEY, None)
    return cleaned


def reflection_current_task(state: Any) -> str:
    """Prefer ``sub_task`` (the step a planner gave CugaLite); else the current user request."""
    return (state.sub_task or "").strip() or active_user_task_text(state.chat_messages) or ""


def _replay_tool_name(name: Optional[str]) -> str:
    return name if name and PROVIDER_TOOL_NAME_RE.fullmatch(name) else "unknown"


def tool_call_id_updates(message: AIMessage) -> tuple[dict[str, Any], list[str]]:
    """Assign unique call IDs and return the IDs used by existing replies in call order."""
    reserved = {call["id"] for call in [*message.tool_calls, *message.invalid_tool_calls] if call.get("id")}
    seen: set[str] = set()
    updates: dict[str, Any] = {}
    original_ids: list[str] = []
    for field, prefix in (("tool_calls", "call"), ("invalid_tool_calls", "invalid")):
        original = getattr(message, field)
        calls = []
        for index, call in enumerate(original):
            issued_id = call.get("id")
            fallback = f"{prefix}_{index}"
            call_id = issued_id or fallback
            original_ids.append(call_id)
            if call_id in seen or (not issued_id and call_id in reserved):
                call_id = fallback
                suffix = 1
                while call_id in seen or call_id in reserved:
                    call_id = f"{fallback}_{suffix}"
                    suffix += 1
            seen.add(call_id)
            calls.append(call if call_id == issued_id else {**call, "id": call_id})
        if calls != original:
            updates[field] = calls
    return updates, original_ids


def replay_tool_call_updates(message: AIMessage) -> tuple[dict[str, Any], list[str]]:
    """Get provider-safe call fields and IDs for matching any persisted replies."""
    id_updates, original_ids = tool_call_id_updates(message)
    calls: list[dict[str, Any]] = []
    changed = bool(id_updates or message.invalid_tool_calls)
    for call in id_updates.get("tool_calls", message.tool_calls):
        name = _replay_tool_name(call.get("name"))
        if name == call.get("name"):
            calls.append(call)
        else:
            calls.append({**call, "name": name})
            changed = True

    # Malformed arguments are replaced for replay only. Their error replies
    # still match the original call IDs.
    for call in id_updates.get("invalid_tool_calls", message.invalid_tool_calls):
        calls.append(
            {
                "id": call["id"],
                "name": _replay_tool_name(call.get("name")),
                "args": {},
                "type": "tool_call",
            }
        )

    if not changed and not (calls and is_response_truncated(message)):
        return {}, original_ids

    updates: dict[str, Any] = {"tool_calls": calls, "invalid_tool_calls": []}
    updates.update(remove_raw_tool_call_updates(message))
    return updates, original_ids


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
