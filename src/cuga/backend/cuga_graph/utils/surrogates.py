"""Repair lone UTF-16 surrogates in a model reply so it can be encoded as UTF-8 (#963).

A lone surrogate (``"\\ud83d"``, half of an emoji) is a valid Python ``str``
but cannot be encoded as UTF-8, so ``compile()``, the next request body,
pydantic's ``model_dump_json()`` and the trajectory file all fail on it. A model
reply holds one when the provider sends a JSON ``\\udXXX`` escape.

The reply is repaired before anything reads it, so the history stays encodable:

- a split pair is joined back into the character it encodes
  (``"\\ud83d\\ude00"`` becomes ``"😀"``);
- a truly lone half becomes U+FFFD (``"caf\\ud800"`` becomes ``"caf�"``).

Text with no surrogate is returned unchanged (the same object), and the
``isascii`` fast path keeps the common case cheap.
"""

from __future__ import annotations

import copy
import re
from typing import Any

_SURROGATE = re.compile("[\ud800-\udfff]")

# The reply fields that hold model text: content (a string or a list of content
# blocks), additional_kwargs (where reasoning_content lives) and tool-call arguments.
_MESSAGE_FIELDS = ("content", "additional_kwargs", "tool_calls", "invalid_tool_calls")

MAX_TOOL_ARG_DEPTH = 64
DEEP_NESTING_PLACEHOLDER = f"[truncated: nesting depth > {MAX_TOOL_ARG_DEPTH}]"


def _cap_nesting_iterative(value: Any, max_depth: int = MAX_TOOL_ARG_DEPTH) -> tuple[Any, bool]:
    """Iteratively cap dict/list/tuple nesting at *max_depth* levels without Python recursion.

    Returns ``(new_value, changed)``. Depth 0 is the root value passed in (e.g. a tool
    call's ``args`` dict); containers nested deeper than *max_depth* are replaced with
    ``DEEP_NESTING_PLACEHOLDER``.
    """
    if not isinstance(value, (dict, list, tuple)):
        return value, False
    if max_depth <= 0:
        return DEEP_NESTING_PLACEHOLDER, True

    changed = False
    # Post-order traversal using an explicit stack so arbitrarily deep payloads
    # (e.g. 5,000+ levels) never trigger RecursionError.
    root_slot: list[Any] = [value]
    # Stack entries: (container, depth, target_owner, target_key, expanded)
    stack: list[tuple[Any, int, Any, Any, bool]] = [(value, 0, root_slot, 0, False)]

    while stack:
        current, depth, owner, key, expanded = stack.pop()
        if not expanded:
            if isinstance(current, dict):
                if depth >= max_depth:
                    owner[key] = DEEP_NESTING_PLACEHOLDER
                    changed = True
                    continue
                new_dict: dict[Any, Any] = {}
                stack.append((new_dict, depth, owner, key, True))
                # Push children in reverse so iteration order is preserved
                for k, v in reversed(list(current.items())):
                    if isinstance(v, (dict, list, tuple)):
                        if depth + 1 >= max_depth:
                            new_dict[k] = DEEP_NESTING_PLACEHOLDER
                            changed = True
                        else:
                            new_dict[k] = v
                            stack.append((v, depth + 1, new_dict, k, False))
                    else:
                        new_dict[k] = v
            elif isinstance(current, (list, tuple)):
                if depth >= max_depth:
                    owner[key] = DEEP_NESTING_PLACEHOLDER
                    changed = True
                    continue
                new_list: list[Any] = [None] * len(current)
                stack.append(((new_list, isinstance(current, tuple)), depth, owner, key, True))
                for idx in range(len(current) - 1, -1, -1):
                    v = current[idx]
                    if isinstance(v, (dict, list, tuple)):
                        if depth + 1 >= max_depth:
                            new_list[idx] = DEEP_NESTING_PLACEHOLDER
                            changed = True
                        else:
                            new_list[idx] = v
                            stack.append((v, depth + 1, new_list, idx, False))
                    else:
                        new_list[idx] = v
        else:
            if isinstance(current, tuple) and len(current) == 2 and isinstance(current[0], list):
                seq, was_tuple = current
                owner[key] = tuple(seq) if was_tuple else seq
            else:
                owner[key] = current

    if not changed:
        return value, False
    return root_slot[0], True


def remove_raw_tool_call_updates(message: Any) -> dict[str, Any]:
    """Remove provider payloads that would override sanitized LangChain calls on replay."""
    update: dict[str, Any] = {}
    kwargs = getattr(message, "additional_kwargs", None) or {}
    if "tool_calls" in kwargs:
        update["additional_kwargs"] = {key: value for key, value in kwargs.items() if key != "tool_calls"}
    content = getattr(message, "content", None)
    if isinstance(content, list):
        update["content"] = [
            block
            for block in content
            if not (
                isinstance(block, dict) and block.get("type") in {"tool_use", "tool_call", "function_call"}
            )
        ]
    return update


def cap_tool_call_nesting(message: Any, max_depth: int = MAX_TOOL_ARG_DEPTH) -> tuple[Any, set[int]]:
    """Cap tool-call argument nesting depth on *message* before reply repair or serialization.

    Inspects ``tool_calls`` and ``invalid_tool_calls`` without mutating the original
    message. Returns the sanitized message and the positions of capped valid
    calls, which must be answered with an error instead of executed.
    """
    update: dict[str, Any] = {}
    capped_calls: set[int] = set()
    for field in ("tool_calls", "invalid_tool_calls"):
        calls = getattr(message, field, None)
        if not isinstance(calls, list) or not calls:
            continue
        new_calls = []
        field_changed = False
        for index, call in enumerate(calls):
            if not isinstance(call, dict):
                new_calls.append(call)
                continue
            call_copy = dict(call)
            call_changed = False
            if "args" in call_copy and isinstance(call_copy["args"], (dict, list, tuple)):
                capped, was_capped = _cap_nesting_iterative(call_copy["args"], max_depth=max_depth)
                if was_capped:
                    call_copy["args"] = capped
                    call_changed = True
            fn = call_copy.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), (dict, list, tuple)):
                capped, was_capped = _cap_nesting_iterative(fn["arguments"], max_depth=max_depth)
                if was_capped:
                    fn_copy = dict(fn)
                    fn_copy["arguments"] = capped
                    call_copy["function"] = fn_copy
                    call_changed = True
            if call_changed:
                field_changed = True
                if field == "tool_calls":
                    capped_calls.add(index)
                new_calls.append(call_copy)
            else:
                new_calls.append(call)
        if field_changed:
            update[field] = new_calls

    if not update:
        return message, capped_calls

    # Some providers keep a second copy of the same deeply nested arguments
    # in their raw tool-call payload or as structured content blocks.
    update.update(remove_raw_tool_call_updates(message))
    if hasattr(message, "model_copy"):
        return message.model_copy(update=update), capped_calls
    copied = copy.copy(message)
    for field, val in update.items():
        setattr(copied, field, val)
    return copied, capped_calls


def repair_surrogates(text: str) -> str:
    """Return ``text`` with split pairs joined and lone surrogates replaced by U+FFFD."""
    if not isinstance(text, str) or text.isascii() or not _SURROGATE.search(text):
        return text
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _repair_reply_value(value: Any) -> Any:
    """Repair the strings in one reply field: a string, or JSON-like lists and dict values.

    Reply fields are parsed from the provider's JSON, so they hold only strings,
    lists and dicts, with no cycles. Dict keys are not changed. Returns the same
    object when nothing needed repair.
    """
    if isinstance(value, str):
        return repair_surrogates(value)
    if isinstance(value, list):
        items = [_repair_reply_value(v) for v in value]
        return value if all(n is o for n, o in zip(items, value)) else items
    if isinstance(value, dict):
        items = {k: _repair_reply_value(v) for k, v in value.items()}
        return value if all(items[k] is v for k, v in value.items()) else items
    return value


def repair_message(message: Any) -> Any:
    """Repair a model reply without mutating it.

    Returns the same object when nothing needed repair, otherwise a copy. An
    object without ``model_copy`` (``_FakeResponse`` in ``ainvoke_model``) gets
    a shallow copy.
    """
    update = {}
    for field in _MESSAGE_FIELDS:
        current = getattr(message, field, None)
        if current is None:
            continue
        repaired = _repair_reply_value(current)
        if repaired is not current:
            update[field] = repaired
    if not update:
        return message
    if hasattr(message, "model_copy"):
        return message.model_copy(update=update)
    repaired = copy.copy(message)
    for field, value in update.items():
        setattr(repaired, field, value)
    return repaired
