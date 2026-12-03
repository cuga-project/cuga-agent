"""Hybrid mode end to end: function calling plus ``execute_python``, the real CugaLite graph.

Hybrid is function calling with one more native tool. These runs pin what that
tool adds — its code runs in the same sandbox block as the turn's native calls,
it can call every tool and read earlier results as variables, its reply is what
the code printed — and what it leaves alone: function-calling mode never binds
or runs it, and code in reply text is still never executed.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import MemorySaver

from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.execute_python import (
    EXECUTE_PYTHON_NAME,
    EXTRA_CODE_CALL_REPLY,
    MISSING_CODE_REPLY,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import (
    HYBRID_MODE_VIOLATION_CORRECTION,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import CugaLiteState, create_cuga_lite_graph
from cuga.backend.cuga_graph.nodes.cuga_lite.model_runtime_profile import (
    EXECUTION_MODE_HYBRID,
    is_native_execution_mode,
    normalize_execution_mode,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.prompt_utils import render_fc_prompt
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking import tracker as tracker_module

pytestmark = pytest.mark.unit

CALLS: list = []


class _Bound:
    def __init__(self, model):
        self._model = model

    async def ainvoke(self, messages, config=None, **kwargs):
        return await self._model.ainvoke(messages, config=config, **kwargs)


class _ScriptedModel:
    """Queued responses; an entry may be a callable that receives the outbound messages."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.invocations = 0
        self.seen: list = []
        self.bound_tool_names: list = []

    def bind_tools(self, tools, **kwargs):
        self.bound_tool_names = [getattr(t, "name", str(t)) for t in tools]
        return _Bound(self)

    async def ainvoke(self, messages, config=None, **kwargs):
        self.invocations += 1
        self.seen.append(list(messages))
        if not self._responses:
            raise AssertionError(
                f"model asked for response #{self.invocations} — the run did not end when it should"
            )
        nxt = self._responses.pop(0)
        return nxt(messages) if callable(nxt) else nxt


def _provider(*tools):
    provider = MagicMock()
    provider.get_all_tools = AsyncMock(return_value=list(tools))
    provider.get_apps = AsyncMock(return_value=[])
    provider.get_tools = AsyncMock(return_value=[])
    provider.app_name = "test_app"
    return provider


def _page_tool():
    """Three pages of items, then an empty page — the shape native calls page one round trip at a time."""

    async def list_items(page: int) -> list:
        """List items, one page at a time; an empty page means there are no more."""
        CALLS.append(("list_items", page))
        pages = {0: [{"id": 1, "price": 5}, {"id": 2, "price": 7}], 1: [{"id": 3, "price": 11}], 2: []}
        return pages.get(page, [])

    return StructuredTool.from_function(coroutine=list_items, name="list_items", description="List items.")


def _echo_tool():
    async def echo(value: int) -> int:
        """Echo a value."""
        CALLS.append(("echo", value))
        return value

    return StructuredTool.from_function(coroutine=echo, name="echo", description="Echo a value.")


def _tc(name, args, call_id):
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _code(code, call_id="py_1"):
    return _tc(EXECUTE_PYTHON_NAME, {"code": code}, call_id)


def _config(thread_id, mode=EXECUTION_MODE_HYBRID, **extra):
    return {
        "configurable": {
            "thread_id": thread_id,
            "enable_todos": False,
            "cuga_lite_execution_mode": mode,
            **extra,
        }
    }


def _replies(messages):
    return {m.tool_call_id: m for m in messages if isinstance(m, ToolMessage)}


def _printed(reply):
    """What the code printed: the executor's output up to its variables summary, as CodeAct shows it."""
    return reply.content.split("## New Variables Created")[0].strip()


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    from cuga.config import settings

    monkeypatch.setattr(settings.policy, "enabled", False, raising=False)
    CALLS.clear()
    yield
    CALLS.clear()
    tracker_module._tool_call_budget_context.set(None)
    tracker_module._thread_tool_call_budget_context.set(None)
    tracker_module._block_tool_call_budget_context.set(None)
    tracker_module._block_tool_call_cap_override_context.set(None)


def _run(model, config, *tools):
    graph = create_cuga_lite_graph(
        model=model, tool_provider=_provider(*tools), apps_list=[], thread_id="t"
    ).compile(checkpointer=MemorySaver())
    return graph.ainvoke(CugaLiteState(chat_messages=[HumanMessage(content="use the tools")]), config=config)


# ── mode resolution and prompt ───────────────────────────────────────────────


def test_hybrid_is_a_native_mode():
    assert normalize_execution_mode("hybrid") == EXECUTION_MODE_HYBRID
    assert normalize_execution_mode(" Hybrid ") == EXECUTION_MODE_HYBRID
    assert is_native_execution_mode(EXECUTION_MODE_HYBRID)
    assert is_native_execution_mode("function_calling")
    assert not is_native_execution_mode("codeact")


def test_hybrid_prompt_teaches_execute_python_and_fc_prompt_does_not():
    hybrid = render_fc_prompt(hybrid=True)
    fc = render_fc_prompt()
    assert "`execute_python`" in hybrid and "Do NOT write Python code" not in hybrid
    assert "execute_python" not in fc and "Do NOT write Python code" in fc


# ── the loop ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_execute_python_pages_through_a_tool_in_one_call_and_replies_with_its_output():
    code = (
        "items, page = [], 0\n"
        "while True:\n"
        "    batch = await list_items(page=page)\n"
        "    if not batch:\n"
        "        break\n"
        "    items += batch\n"
        "    page += 1\n"
        "total = sum(i['price'] for i in items)\n"
        "print(len(items), total)\n"
    )
    model = _ScriptedModel(
        [AIMessage(content="", tool_calls=[_code(code)]), AIMessage(content="3 items, 23.")]
    )

    result = await _run(model, _config("hy-1"), _page_tool())

    assert CALLS == [("list_items", 0), ("list_items", 1), ("list_items", 2)]
    assert EXECUTE_PYTHON_NAME in model.bound_tool_names and "list_items" in model.bound_tool_names
    reply = _replies(result["chat_messages"])["py_1"]
    assert reply.name == EXECUTE_PYTHON_NAME and _printed(reply) == "3 23"
    assert "total" in reply.content, "the reply names the variables the code created, as CodeAct does"
    assert result["final_answer"] == "3 items, 23."
    assert isinstance(model.seen[0][0], SystemMessage) and "`execute_python`" in model.seen[0][0].content


@pytest.mark.asyncio
async def test_a_native_result_is_a_variable_the_next_execute_python_reads():
    def _second_turn(messages):
        # The first reply carries the native result; the code reads it by its variable name.
        assert _replies(messages)["call_1"].content.startswith("[")
        return AIMessage(content="", tool_calls=[_code("print(sum(i['price'] for i in tool_result_call_1))")])

    model = _ScriptedModel(
        [
            AIMessage(content="", tool_calls=[_tc("list_items", {"page": 0}, "call_1")]),
            _second_turn,
            AIMessage(content="12"),
        ]
    )

    result = await _run(model, _config("hy-2"), _page_tool())

    assert CALLS == [("list_items", 0)], "the code used the saved result instead of calling the tool again"
    assert _printed(_replies(result["chat_messages"])["py_1"]) == "12"
    assert result["final_answer"] == "12"


@pytest.mark.asyncio
async def test_native_calls_and_code_in_one_turn_all_run_and_each_id_is_answered():
    model = _ScriptedModel(
        [
            AIMessage(
                content="",
                tool_calls=[_code("print('from code')", "py_1"), _tc("echo", {"value": 4}, "call_1")],
            ),
            AIMessage(content="done"),
        ]
    )

    result = await _run(model, _config("hy-3"), _echo_tool())

    replies = _replies(result["chat_messages"])
    assert CALLS == [("echo", 4)]
    assert replies["call_1"].content == "4"
    assert _printed(replies["py_1"]) == "from code"


@pytest.mark.asyncio
async def test_code_that_does_not_parse_is_answered_and_its_sibling_call_still_runs():
    model = _ScriptedModel(
        [
            AIMessage(
                content="", tool_calls=[_code("for x in\n", "py_1"), _tc("echo", {"value": 9}, "call_1")]
            ),
            AIMessage(content="done"),
        ]
    )

    result = await _run(model, _config("hy-4"), _echo_tool())

    replies = _replies(result["chat_messages"])
    assert CALLS == [("echo", 9)] and replies["call_1"].content == "9"
    assert replies["py_1"].status == "error" and "syntax error" in replies["py_1"].content


@pytest.mark.asyncio
async def test_a_disallowed_import_is_answered_and_its_sibling_call_still_runs():
    model = _ScriptedModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    _code("import subprocess\nprint(1)", "py_1"),
                    _tc("echo", {"value": 9}, "call_1"),
                ],
            ),
            AIMessage(content="done"),
        ]
    )

    result = await _run(model, _config("hy-import"), _echo_tool())

    replies = _replies(result["chat_messages"])
    assert CALLS == [("echo", 9)] and replies["call_1"].content == "9"
    assert replies["py_1"].status == "error" and "subprocess" in replies["py_1"].content


@pytest.mark.asyncio
async def test_code_that_only_computes_runs():
    """execute_python may compute from values the model already has, without calling a tool."""
    model = _ScriptedModel(
        [AIMessage(content="", tool_calls=[_code("print(2 * 21)")]), AIMessage(content="42")]
    )

    result = await _run(model, _config("hy-compute"), _echo_tool())

    assert _printed(_replies(result["chat_messages"])["py_1"]) == "42"


@pytest.mark.asyncio
async def test_a_large_code_output_does_not_crowd_out_a_native_result(monkeypatch):
    from cuga.config import settings

    monkeypatch.setattr(settings.advanced_features, "execution_output_max_length", 300, raising=False)
    model = _ScriptedModel(
        [
            AIMessage(
                content="",
                tool_calls=[_code("print('x' * 5000)", "py_1"), _tc("echo", {"value": 4}, "call_1")],
            ),
            AIMessage(content="done"),
        ]
    )

    result = await _run(model, _config("hy-budget"), _echo_tool())

    assert _replies(result["chat_messages"])["call_1"].content == "4"


@pytest.mark.asyncio
async def test_missing_code_and_a_second_code_call_are_answered_without_running():
    model = _ScriptedModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    _tc(EXECUTE_PYTHON_NAME, {}, "py_empty"),
                    _code("print(await echo(value=1))", "py_1"),
                    _code("print(await echo(value=2))", "py_2"),
                ],
            ),
            AIMessage(content="done"),
        ]
    )

    result = await _run(model, _config("hy-5"), _echo_tool())

    replies = _replies(result["chat_messages"])
    assert CALLS == [("echo", 1)]
    assert replies["py_empty"].content == MISSING_CODE_REPLY
    assert _printed(replies["py_1"]) == "1"
    assert replies["py_2"].content == EXTRA_CODE_CALL_REPLY


@pytest.mark.asyncio
async def test_code_that_prints_nothing_is_told_so():
    model = _ScriptedModel(
        [AIMessage(content="", tool_calls=[_code("x = await echo(value=3)")]), AIMessage(content="done")]
    )

    result = await _run(model, _config("hy-6"), _echo_tool())

    assert CALLS == [("echo", 3)]
    assert "no output" in _replies(result["chat_messages"])["py_1"].content


@pytest.mark.asyncio
async def test_a_failing_code_run_replies_with_the_error():
    model = _ScriptedModel(
        [
            AIMessage(content="", tool_calls=[_code("print(await echo(value=1) / 0)")]),
            AIMessage(content="it failed"),
        ]
    )

    result = await _run(model, _config("hy-7"), _echo_tool())

    assert "ZeroDivisionError" in _replies(result["chat_messages"])["py_1"].content


@pytest.mark.asyncio
async def test_a_code_block_in_reply_text_is_corrected_not_executed():
    model = _ScriptedModel(
        [
            AIMessage(content="```python\nprint(await echo(value=5))\n```"),
            AIMessage(content="", tool_calls=[_code("print(await echo(value=5))")]),
            AIMessage(content="5"),
        ]
    )

    result = await _run(model, _config("hy-8"), _echo_tool())

    assert CALLS == [("echo", 5)], "the fence was not run; the execute_python call was"
    corrections = [
        m
        for m in result["chat_messages"]
        if isinstance(m, HumanMessage) and m.content == HYBRID_MODE_VIOLATION_CORRECTION
    ]
    assert len(corrections) == 1


# ── what the model is told about partial pages and found tools ───────────────


def _rows_tool():
    """A paged listing: page_index / page_limit, five rows in all. Records its call as registry tools do."""
    from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import ToolCallTracker

    async def list_rows(page_index: int = 0, page_limit: int = 2) -> list:
        """List rows, page_limit per page."""
        CALLS.append(("list_rows", page_index, page_limit))
        rows = [{"id": i} for i in range(5)][page_index * page_limit : (page_index + 1) * page_limit]
        ToolCallTracker.record_call(
            tool_name="list_rows",
            arguments={"page_index": page_index, "page_limit": page_limit},
            result=rows,
            app_name="test_app",
        )
        return rows

    return StructuredTool.from_function(coroutine=list_rows, name="list_rows", description="List rows.")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [EXECUTION_MODE_HYBRID, "function_calling"])
async def test_a_full_page_from_a_native_call_is_flagged_in_its_reply(mode):
    """The pagination audit's note reaches the model in native modes too, not only in CodeAct output."""
    model = _ScriptedModel(
        [
            AIMessage(
                content="", tool_calls=[_tc("list_rows", {"page_index": 0, "page_limit": 2}, "call_1")]
            ),
            AIMessage(content="2 rows"),
        ]
    )

    result = await _run(model, _config(f"page-{mode}", mode=mode), _rows_tool())

    reply = _replies(result["chat_messages"])["call_1"]
    assert "Pagination check" in reply.content and "page_index=1 was never requested" in reply.content
    assert "Pagination check" in _replies(model.seen[1])["call_1"].content, "the model read the note"


@pytest.mark.asyncio
async def test_the_pagination_note_goes_on_a_call_that_ran_not_on_a_rejected_one():
    model = _ScriptedModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    _tc("list_rows", {"page_index": 0, "page_limit": 2}, "call_1"),
                    _tc("no_such_tool", {}, "call_2"),
                ],
            ),
            AIMessage(content="2 rows"),
        ]
    )

    result = await _run(model, _config("page-target"), _rows_tool())

    replies = _replies(result["chat_messages"])
    assert "Pagination check" in replies["call_1"].content
    assert "Pagination check" not in replies["call_2"].content


@pytest.mark.asyncio
async def test_a_short_page_from_a_native_call_is_not_flagged():
    model = _ScriptedModel(
        [
            AIMessage(
                content="", tool_calls=[_tc("list_rows", {"page_index": 2, "page_limit": 2}, "call_1")]
            ),
            AIMessage(content="1 row"),
        ]
    )

    result = await _run(model, _config("page-short"), _rows_tool())

    assert "Pagination check" not in _replies(result["chat_messages"])["call_1"].content


@pytest.mark.asyncio
@pytest.mark.parametrize("code_hint", [True, False])
async def test_find_tools_points_hybrid_at_execute_python(monkeypatch, code_hint):
    from cuga.backend.cuga_graph.nodes.cuga_lite.helpers import find_tools as find_tools_module

    listing = "# Found 1 Matching Tool(s)\n\n**Query:** list rows\n\n## 1. `list_rows`"
    monkeypatch.setattr(find_tools_module.PromptUtils, "find_tools", AsyncMock(return_value=listing))
    tool = await find_tools_module.create_find_tools_tool(
        all_tools=[_rows_tool()], all_apps=[], app_to_tools_map=None, code_hint=code_hint
    )

    result = await tool.func(query="list rows", app_name="test_app")

    assert result.startswith(listing)
    assert (find_tools_module.HYBRID_FIND_TOOLS_NOTE in result) is code_hint


# ── function calling is untouched ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_function_calling_mode_neither_binds_nor_runs_execute_python():
    model = _ScriptedModel(
        [AIMessage(content="", tool_calls=[_code("print(await echo(value=1))")]), AIMessage(content="ok")]
    )

    result = await _run(model, _config("fc-1", mode="function_calling"), _echo_tool())

    assert EXECUTE_PYTHON_NAME not in model.bound_tool_names
    assert CALLS == []
    reply = _replies(result["chat_messages"])["py_1"]
    assert reply.status == "error" and reply.content.startswith(f"Unknown tool '{EXECUTE_PYTHON_NAME}'")
    assert "execute_python" not in model.seen[0][0].content
