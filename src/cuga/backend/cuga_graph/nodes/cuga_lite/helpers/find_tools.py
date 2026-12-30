"""Helper functions for natural language tool shortlisting (find_tools)."""

from __future__ import annotations

import json as _json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.tools import StructuredTool
from loguru import logger
from pydantic import BaseModel, create_model

from cuga.config import settings
from cuga.backend.cuga_graph.nodes.cuga_lite.model_runtime_profile import EXECUTION_MODE_FUNCTION_CALLING
from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import PromptUtils

_BUNDLED_FIND_TOOLS_FEW_SHOT_JSON = (
    Path(__file__).resolve().parent.parent / "prompts" / "find_tools_few_shot_examples.json"
)


# Names list (experiment, ``advanced_features.cuga_lite_find_tools_names_list``): a find_tools result ends with the
# names of the app's tools that the search did not return, and ``tool_names`` loads any of them by exact name. Text
# after the marker is a list of names only, so ``found_tool_names`` does not count those tools as found.
NAMES_LIST_MARKER = "### Other tools in"
_RESULT_TOOL_HEADER = re.compile(r"^## \d+\. `([^`]+)`", re.M)


def names_list_enabled(execution_mode: Optional[str]) -> bool:
    """Whether this run's find_tools offers the names list and ``tool_names``.

    True only when the setting is on and the run's resolved execution mode is function calling. There only the
    found tools are bound, so a tool the model has not loaded cannot be called yet. In CodeAct every tool can be
    called from code, so the result stays as it was.
    """
    return (
        bool(getattr(settings.advanced_features, "cuga_lite_find_tools_names_list", False))
        and execution_mode == EXECUTION_MODE_FUNCTION_CALLING
    )


def names_list_section(app_name: str, app_tools: List[StructuredTool], result_text: str) -> str:
    """The names of ``app_tools`` that ``result_text`` does not describe, with how to load them; '' when none."""
    shown = set(_RESULT_TOOL_HEADER.findall(result_text or ""))
    others = [t.name for t in app_tools if t.name not in shown]
    if not others:
        return ""
    return (
        f"\n{NAMES_LIST_MARKER} `{app_name}` (names only, not loaded)\n\n"
        + ", ".join(others)
        + "\n\nYou cannot call these yet. To load any of them, call find_tools with the same app_name and "
        'tool_names=["<exact name>", ...]; no new search is needed.\n'
    )


def render_tools_by_name(
    app_name: str, app_tools: List[StructuredTool], tool_names: List[str], compact: bool = False
) -> str:
    """The find_tools markdown for the tools named in ``tool_names`` (exact name, with or without the app prefix).

    ``compact`` as for a search result (see ``find_tools_compact_enabled``)."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.shortlister import ShortlistCandidate, render_tools_markdown

    by_name = {t.name: t for t in app_tools}
    by_short = {t.name.split("__", 1)[1]: t for t in app_tools if "__" in t.name}
    picked: List[str] = []
    unknown: List[str] = []
    for raw in tool_names:
        name = str(raw).strip()
        tool = by_name.get(name) or by_short.get(name)
        if tool is None:
            unknown.append(name)
        elif tool.name not in picked:
            picked.append(tool.name)
    notes = (
        [f"Not a tool of `{app_name}`: {', '.join(unknown)}. Use the exact names from the list."]
        if unknown
        else []
    )
    return render_tools_markdown(
        [ShortlistCandidate(name=n, reasoning="Loaded by name.") for n in picked],
        app_tools,
        "load by name: " + ", ".join(str(n) for n in tool_names),
        notes,
        compact=compact,
    )


def _first_user_message_text(chat_messages: Optional[List[BaseMessage]]) -> Optional[str]:
    if not chat_messages:
        return None
    for msg in chat_messages:
        if isinstance(msg, HumanMessage):
            raw = msg.content
            text = raw.strip() if isinstance(raw, str) else str(raw).strip()
            return text or None
    return None


def _find_tools_with_names_args_schema(doc: Optional[str]) -> type[BaseModel]:
    """The inferred find_tools schema, except that ``query`` is optional: a call that loads tools by
    ``tool_names`` needs no search, and the names-list text tells the model to pass only ``app_name``
    and ``tool_names``. ``app_name`` stays required. Title and description match the inferred schema."""
    return create_model(
        "find_tools",
        __doc__=doc,
        query=(str, ""),
        app_name=(str, ...),
        tool_names=(Optional[List[str]], None),
    )


def _compose_find_tools_shortlister_query(query: str, initial_user_message: Optional[str]) -> str:
    q = query.strip()
    init = (initial_user_message or "").strip()
    if not init:
        return q
    return f"Query: {q}\nTask context (initial user message): {init}"


def _web_search_enabled() -> bool:
    return bool(getattr(settings.advanced_features, "enable_web_search", False))


def _ensure_web_app(apps: List[Any], all_apps: List[Any]) -> List[Any]:
    if not _web_search_enabled() or any(getattr(app, "name", None) == "web" for app in apps):
        return apps
    web_app = next((app for app in all_apps if getattr(app, "name", None) == "web"), None)
    if web_app:
        return [*apps, web_app]
    return apps


def find_tools_compact_enabled(execution_mode: Optional[str]) -> bool:
    """Whether this run's find_tools returns the compact result.

    True only when ``advanced_features.cuga_lite_find_tools_compact`` is on and the run's resolved execution mode is
    function calling. There the found tools are bound to the model with their full schema, so the result can leave
    the schemas out. In CodeAct nothing is bound and the model writes code from this text alone, so the result stays
    full whatever the setting says.
    """
    features = getattr(settings, "advanced_features", None)
    return (
        bool(getattr(features, "cuga_lite_find_tools_compact", False))
        and execution_mode == EXECUTION_MODE_FUNCTION_CALLING
    )


async def create_find_tools_tool(
    all_tools,
    all_apps: List[Any],
    app_to_tools_map: Optional[Dict[str, List[StructuredTool]]] = None,
    llm: Optional[Any] = None,
    initial_user_message: Optional[str] = None,
    compact: bool = False,
    names_list: bool = False,
    is_executable: Optional[Callable[[str], bool]] = None,
) -> StructuredTool:
    """Create a find_tools StructuredTool for tool discovery.

    Args:
        all_tools: All available tools to search through
        all_apps: All available app definitions
        app_to_tools_map: Optional mapping of app_name -> list of tools. If provided, used for filtering by app_name.
        initial_user_message: First human message in the session; combined with the tool `query` for shortlisting.
        compact: Return the compact result (name, short description, parameter names). Pass
            ``find_tools_compact_enabled(execution_mode)``; the default keeps the full result.
        names_list: End a result with the names of the app's other tools and accept ``tool_names``. Pass
            ``names_list_enabled(execution_mode)``; the default keeps the plain find_tools.
        is_executable: With ``names_list``, the names list and a load by name offer only the tools for which this
            returns true, read when find_tools runs. Function calling binds only executable tools.

    Returns:
        StructuredTool configured for finding relevant tools
    """

    async def find_tools_func(query: str, app_name: str):
        """Search for relevant tools from the connected applications based on a natural language query.

        Args:
            query: Natural language query describing what tools are needed to accomplish the task can include also which parameters are needed or the output expected
            app_name: Name of a specific app to filter tools from. Only searches tools from that app.

        Returns:
            Relevant matching tools for the query (no fixed count)
        """
        return await _search(query, app_name)

    # Defaults keep positional CodeAct calls (find_tools("<query>", "<app_name>")) working; the
    # args schema below keeps app_name required for validation and the model-facing schema.
    async def find_tools_with_names_func(
        query: str = "", app_name: str = "", tool_names: Optional[List[str]] = None
    ):
        """Search for relevant tools from the connected applications based on a natural language query.

        Args:
            query: Natural language query describing what tools are needed to accomplish the task can include also which parameters are needed or the output expected. Not needed when tool_names is given.
            app_name: Name of a specific app to filter tools from. Only searches tools from that app.
            tool_names: Optional. Exact tool names to load, taken from the "Other tools" list at the end of an earlier find_tools result. When given, these tools are returned with their parameters and no search is made.

        Returns:
            Relevant matching tools for the query (no fixed count), then the names of the other tools of the app
        """
        app_tools = [
            t
            for t in (app_to_tools_map or {}).get(app_name) or []
            if is_executable is None or is_executable(t.name)
        ]
        if tool_names:
            return render_tools_by_name(app_name, app_tools, list(tool_names), compact=compact)
        result = await _search(query, app_name)
        return str(result) + names_list_section(app_name, app_tools, str(result))

    async def _search(query: str, app_name: str):
        if app_to_tools_map and app_name in app_to_tools_map:
            filtered_tools = app_to_tools_map[app_name]
        elif app_to_tools_map is None:
            filtered_tools = all_tools
        else:
            logger.warning(
                f"App '{app_name}' not found in app_to_tools_map. Available apps: {list(app_to_tools_map.keys()) if app_to_tools_map else 'N/A'}"
            )
            filtered_tools = []

        filtered_apps = [app for app in all_apps if hasattr(app, 'name') and app.name == app_name]

        if not filtered_apps:
            logger.warning(
                f"App '{app_name}' not found in available apps. Available apps: {[app.name if hasattr(app, 'name') else str(app) for app in all_apps]}"
            )

        # Kept for the log/except paths below, which report on the full text.
        shortlister_query = _compose_find_tools_shortlister_query(query, initial_user_message)

        from cuga.backend.cuga_graph.utils.langfuse_tracing import nested_langgraph_invoke_config

        try:
            # Query and task context travel separately so a non-LLM strategy can
            # weight them; the LLM strategy re-joins them into the same string
            # `_compose_find_tools_shortlister_query` produces above.
            return await PromptUtils.find_tools(
                query=query,
                all_tools=filtered_tools,
                all_apps=filtered_apps,
                llm=llm,
                run_config=nested_langgraph_invoke_config(),
                task_context=initial_user_message,
                compact=compact,
            )
        except OutputParserException as e:
            logger.bind(
                query_len=len(shortlister_query),
                error_type=type(e).__name__,
            ).opt(exception=True).warning(
                "Tool shortlisting failed due to parser error; returning error to agent"
            )
            return (
                f"Tool shortlisting failed due to malformed response: {e}. "
                "Please retry with a different query."
            )
        except Exception as e:
            logger.bind(
                query_len=len(shortlister_query),
                error_type=type(e).__name__,
            ).opt(exception=True).warning("Tool shortlisting failed unexpectedly; returning error to agent")
            return (
                f"Tool shortlisting failed due to an internal error: {e}. "
                "Please retry with a different query."
            )

    with_names = bool(names_list and app_to_tools_map)
    return StructuredTool.from_function(
        func=find_tools_with_names_func if with_names else find_tools_func,
        name="find_tools",
        description="Search for relevant tools from a specific connected application based on a natural language query. Use this when you need to discover what tools are available for a specific task within a specific application.",
        args_schema=_find_tools_with_names_args_schema(find_tools_with_names_func.__doc__)
        if with_names
        else None,
    )


def _resolve_find_tools_few_shot_json_path() -> Optional[Path]:
    if _BUNDLED_FIND_TOOLS_FEW_SHOT_JSON.is_file():
        return _BUNDLED_FIND_TOOLS_FEW_SHOT_JSON
    return None


def _load_default_find_tools_few_shot_examples() -> List[Dict[str, str]]:
    from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import normalize_mcp_few_shot_examples

    path = _resolve_find_tools_few_shot_json_path()
    if path is None:
        logger.debug(
            "Find-tools few-shot JSON not found (expected packaged %s or repo samples copy); skipping",
            _BUNDLED_FIND_TOOLS_FEW_SHOT_JSON,
        )
        return []
    try:
        raw = _json.loads(path.read_text(encoding="utf-8"))
        normalized = normalize_mcp_few_shot_examples(raw)
        if normalized:
            logger.info(f"Loaded {len(normalized)} find_tools MCP few-shot turn(s) from {path}")
        return normalized
    except (OSError, _json.JSONDecodeError) as e:
        logger.warning(f"Could not load find_tools few-shot JSON from {path}: {e}")
        return []
