"""Dynamic tool binding in function-calling mode (``advanced_features.cuga_lite_fc_dynamic_tools``).

Pure functions of the thread's message history: which tools ``find_tools`` returned or the model called, which apps
it searched, and which tools to bind next to ``find_tools``.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from langchain_core.messages import ToolMessage
from loguru import logger


def _content_text(m: Any) -> str:
    content = getattr(m, "content", None)
    if content is None:
        return ""
    return content if isinstance(content, str) else str(content)


def dynamic_tool_names(
    messages: Any,
    executable: List[str],
    mode: Any,
    app_of: Optional[Dict[str, str]] = None,
    max_count: int = 0,
    found: Optional[List[str]] = None,
) -> List[str]:
    """Tools to bind next to find_tools: ``True`` = the tools found or called so far; ``"apps"`` = every
    executable tool of each app searched (find_tools ``app_name``) or used so far. Executable tools of no app
    are always included.

    ``found`` is the thread's found and called tools when the caller keeps them (they can outlive the history
    turns that named them); by default they are read from ``messages``.

    When the ``"apps"`` set plus find_tools would exceed the bind cap ``max_count`` (> 0), the found and called
    tools are bound instead: over the cap, the shortlister re-ranks against the first user message and could
    drop a tool the thread has already found or used.
    """
    if found is None:
        found = found_tool_names(messages, executable, app_of)
    else:
        found = [n for n in found if n in executable]
    # Tools of no app (spawn_agent, get_agent_result and other in-graph tools) are never found by an app
    # search, so they are bound always; without this the prompt names a tool the model cannot call.
    # find_tools itself is bound through cuga_lite_bind_tools_include_find_tools.
    no_app = [n for n in executable if n != "find_tools" and not tool_app_name(n, app_of)]
    if str(mode).lower() == "apps":
        apps = {tool_app_name(n, app_of) for n in found} | searched_apps(messages)
        apps.discard("")
        app_wide = [n for n in executable if tool_app_name(n, app_of) in apps]
        if max_count > 0 and len(app_wide) + len(no_app) + 1 > max_count:
            logger.warning(
                "[fc] dynamic tools: the {} tool(s) of the searched apps do not fit the bind cap {}; "
                "binding the {} found or called tool(s) instead",
                len(app_wide),
                max_count,
                len(found),
            )
        else:
            found = app_wide
    return found + [n for n in no_app if n not in found]


def tool_app_name(name: str, app_of: Optional[Dict[str, str]] = None) -> str:
    """The app a tool belongs to: the provider's grouping when known, else the ``app__`` name prefix, else ''."""
    if app_of and app_of.get(name):
        return str(app_of[name])
    return name.split("__", 1)[0] if "__" in name else ""


# One tool entry of a find_tools result, as ``_render_find_tools_markdown`` writes it: "## 1. `tool_name`".
_FIND_TOOLS_ENTRY = re.compile(r"^## \d+\. `([^`\n]+)`", re.MULTILINE)


def found_tool_names(
    messages: Any, executable: List[str], app_of: Optional[Dict[str, str]] = None
) -> List[str]:
    """Executable tool names the thread has found (find_tools results) or called so far, in first-seen order.

    A find_tools result is matched to the app it searched (its ``app_name`` argument): a tool counts as found when its
    full name, or its name without the ``app__`` prefix, is one of the result's tool entries. The query, descriptions
    and reasoning in the result do not count. ``app_of`` maps tool name to app for providers whose names carry no
    prefix.
    """
    exe = list(executable)
    by_app: Dict[str, List[str]] = {}
    for n in exe:
        by_app.setdefault(tool_app_name(n, app_of), []).append(n)
    calls: Dict[str, Dict[str, Any]] = {}
    out: List[str] = []

    def add(n: str) -> None:
        if n in exe and n not in out:
            out.append(n)

    for m in messages or []:
        for tc in getattr(m, "tool_calls", None) or []:
            name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
            if name and "find_tools" in str(name):
                calls[str(tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", ""))] = (
                    tc.get("args") if isinstance(tc, dict) else {}
                )
            elif name:
                add(str(name))
        if isinstance(m, ToolMessage) and "find_tools" in str(getattr(m, "name", "") or ""):
            returned = set(_FIND_TOOLS_ENTRY.findall(_content_text(m)))
            app = str((calls.get(str(getattr(m, "tool_call_id", ""))) or {}).get("app_name") or "")
            pool = by_app.get(app) or exe
            for n in pool:
                short = n.split("__", 1)[1] if "__" in n else n
                if n in returned or short in returned:
                    add(n)
    return out


def searched_apps(messages: Any) -> set:
    """The ``app_name`` arguments of the find_tools calls in the history."""
    out = set()
    for m in messages or []:
        for tc in getattr(m, "tool_calls", None) or []:
            name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
            args = tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", None)
            if name and "find_tools" in str(name) and isinstance(args, dict) and args.get("app_name"):
                out.add(str(args["app_name"]))
    return out
