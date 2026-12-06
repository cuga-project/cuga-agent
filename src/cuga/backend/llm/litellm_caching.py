"""LiteLLM prompt-caching breakpoint selection helpers.

Kept free of ``litellm`` / ``langchain_litellm`` imports so cold-start import
time stays flat (see ``docs/contributing/lazy-imports.md``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from cuga.backend.cuga_graph.utils.tool_result_text import is_rendered_tool_result

MAX_CACHE_BREAKPOINTS = 4

_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})
_TOOL_RESULT_BLOCK_TYPES = frozenset({"tool_result"})


_CLAUDE_ID = re.compile(r"claude-(?:(?:haiku|sonnet|opus|fable|mythos)-\d|[3-9](?:[-.]|$))")
_BEDROCK_REGION = re.compile(r"^(?:[a-z]{2,4}|global)\.(?=anthropic\.|amazon\.)")
_BEDROCK_NOVA_ID = re.compile(r"amazon\.nova-(?:micro|lite|pro|2-lite)-v1:0$")


def litellm_prompt_caching_capabilities(model_name: str | None) -> tuple[str, bool] | None:
    """Return the native LiteLLM provider and whether tools can carry a breakpoint."""
    if not isinstance(model_name, str):
        return None
    name = model_name.strip().lower()
    bedrock_id = name.removeprefix("bedrock/")
    if name != bedrock_id:
        bedrock_id = bedrock_id.removeprefix("converse/")
    bedrock_id = _BEDROCK_REGION.sub("", bedrock_id)
    if bedrock_id.startswith("anthropic.") and _CLAUDE_ID.match(bedrock_id.removeprefix("anthropic.")):
        return "bedrock", True
    if _BEDROCK_NOVA_ID.fullmatch(bedrock_id):
        # Nova accepts explicit cache points on system and messages only.
        return "bedrock", False
    if _CLAUDE_ID.match(name.removeprefix("anthropic/")):
        return "anthropic", True
    return None


def supports_litellm_prompt_caching(model_name: str | None) -> bool:
    return litellm_prompt_caching_capabilities(model_name) is not None


def _has_non_empty_content(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return len(content) > 0
    return False


def _is_cacheable_history_message(message: Mapping[str, Any]) -> bool:
    """Return True if a non-system message is safe to mark with cache_control.

    Never marks tool results (``role == "tool"`` / ``"function"`` or
    ``tool_result`` blocks) or thinking blocks (``thinking`` /
    ``redacted_thinking`` or empty/reasoning-only messages).
    """
    role = (message.get("role") or "").strip().lower()
    if role not in {"user", "assistant"}:
        return False

    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip()) and (role != "user" or not is_rendered_tool_result(content))

    if isinstance(content, list):
        if not content:
            return False
        has_cacheable_block = False
        last_block_is_thinking = False
        for block in content:
            if isinstance(block, Mapping):
                block_type = str(block.get("type") or "").strip().lower()
                if block_type in _TOOL_RESULT_BLOCK_TYPES:
                    return False
                if block_type in _THINKING_BLOCK_TYPES:
                    last_block_is_thinking = True
                    continue
                if block_type == "text" and not str(block.get("text") or "").strip():
                    continue
                has_cacheable_block = True
                last_block_is_thinking = False
            elif isinstance(block, str) and block.strip():
                has_cacheable_block = True
                last_block_is_thinking = False
        return has_cacheable_block and not last_block_is_thinking

    return False


def build_cache_control_injection_points(
    message_dicts: Sequence[Mapping[str, Any]],
    *,
    has_tools: bool = False,
    max_breakpoints: int = MAX_CACHE_BREAKPOINTS,
) -> list[dict[str, Any]]:
    """Build up to *max_breakpoints* LiteLLM ``cache_control_injection_points``.

    Places breakpoints at:
    1. The end of the system prompt (last non-empty ``system`` message),
    2. Optionally the tool list (``location: "tool_config"``) when *has_tools*,
    3. Up to two eligible points in conversation history (the two most recent
       cacheable ``user``/``assistant`` messages), never marking tool results
       or thinking blocks.
    """
    if max_breakpoints <= 0:
        return []

    points: list[dict[str, Any]] = []

    last_system_idx: Optional[int] = None
    eligible_history_indices: list[int] = []

    for idx, msg in enumerate(message_dicts):
        if not isinstance(msg, Mapping):
            continue
        role = (msg.get("role") or "").strip().lower()
        if role == "system":
            if _has_non_empty_content(msg.get("content")):
                last_system_idx = idx
        elif _is_cacheable_history_message(msg):
            eligible_history_indices.append(idx)

    if last_system_idx is not None and len(points) < max_breakpoints:
        points.append({"location": "message", "index": last_system_idx})

    if has_tools and len(points) < max_breakpoints:
        points.append({"location": "tool_config"})

    remaining_slots = max_breakpoints - len(points)
    history_budget = min(2, remaining_slots)
    if history_budget > 0 and eligible_history_indices:
        selected = eligible_history_indices[-history_budget:]
        for idx in selected:
            points.append({"location": "message", "index": idx})

    return points
