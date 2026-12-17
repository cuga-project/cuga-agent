"""Function-calling dynamic tool binding: tools found by find_tools or already called, per searched app."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

from cuga.backend.cuga_graph.nodes.cuga_lite.adapter import graph_adapter as ga
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import (
    dynamic_tool_names,
    found_tool_names,
    searched_apps,
    tool_app_name,
)
from cuga.backend.cuga_graph.nodes.cuga_lite.shortlister import render_tools_markdown
from cuga.backend.cuga_graph.nodes.cuga_lite.shortlister.base import ShortlistCandidate
from cuga.config import settings

pytestmark = pytest.mark.unit

EXE = ["google_mail__send_email", "google_mail__list_emails", "slack__post_message", "files__read_file"]


def _noop(value: str = "") -> str:
    return value


def _find_tools_result(query, *names, description="", reasoning="Matches the query."):
    """A find_tools result as the shortlister renders it: the query, then one entry per returned tool."""
    tools = [
        StructuredTool.from_function(func=_noop, name=n, description=description or f"{n} tool")
        for n in names
    ]
    candidates = [ShortlistCandidate(name=n, reasoning=reasoning) for n in names]
    return render_tools_markdown(candidates, tools, query)


def _history():
    return [
        HumanMessage(content="task"),
        AIMessage(
            content="",
            tool_calls=[
                {"name": "find_tools", "args": {"query": "send", "app_name": "google_mail"}, "id": "c1"}
            ],
        ),
        ToolMessage(content=_find_tools_result("send", "send_email"), tool_call_id="c1", name="find_tools"),
        AIMessage(
            content="", tool_calls=[{"name": "files__read_file", "args": {"file_path": "a"}, "id": "c2"}]
        ),
        ToolMessage(content="ok", tool_call_id="c2", name="files__read_file"),
    ]


def test_found_tools_are_matched_within_the_searched_app_and_called_tools_are_kept():
    assert found_tool_names(_history(), EXE) == ["google_mail__send_email", "files__read_file"]


def test_only_the_returned_entries_count_not_the_query_or_descriptions():
    result = _find_tools_result(
        "use list_emails or send_email",
        "send_email",
        description="Send an email. Call list_emails first for the thread id.",
        reasoning="Better than slack__post_message for this task.",
    )
    history = [
        HumanMessage(content="task"),
        AIMessage(
            content="", tool_calls=[{"name": "find_tools", "args": {"app_name": "google_mail"}, "id": "c1"}]
        ),
        ToolMessage(content=result, tool_call_id="c1", name="find_tools"),
    ]
    assert found_tool_names(history, EXE) == ["google_mail__send_email"]


def test_found_tools_survive_the_follow_up_turn_state_round_trip():
    """A follow-up turn rebuilds its state from ``AgentState.model_dump()`` (SDK and server). The messages keep their
    type and tool fields there, so the tools found on an earlier turn are still found."""
    from cuga.backend.cuga_graph.state.agent_state import AgentState

    dumped = AgentState(input="", url="", chat_messages=_history()).model_dump()
    revived = AgentState(**dumped).chat_messages
    assert found_tool_names(revived, EXE) == ["google_mail__send_email", "files__read_file"]


def test_nothing_found_at_the_start():
    assert found_tool_names([HumanMessage(content="task")], EXE) == []


def test_searched_apps_come_from_find_tools_calls():
    assert searched_apps(_history()) == {"google_mail"}


def test_unprefixed_names_use_the_providers_app_map():
    # SDK / LangChain providers name tools without an ``app__`` prefix; the app comes from the provider's grouping.
    exe = ["gmail_send_email", "gmail_find_email", "slack_send_channel_message"]
    app_of = {"gmail_send_email": "gmail", "gmail_find_email": "gmail", "slack_send_channel_message": "slack"}
    history = [
        HumanMessage(content="task"),
        AIMessage(content="", tool_calls=[{"name": "find_tools", "args": {"app_name": "gmail"}, "id": "c1"}]),
        ToolMessage(
            content=_find_tools_result("send", "gmail_send_email"), tool_call_id="c1", name="find_tools"
        ),
    ]
    assert found_tool_names(history, exe, app_of) == ["gmail_send_email"]
    assert tool_app_name("slack_send_channel_message", app_of) == "slack"
    assert tool_app_name("slack__post_message") == "slack"
    assert tool_app_name("plain_tool") == ""


def test_true_mode_binds_only_the_tools_found_or_called():
    assert dynamic_tool_names(_history(), EXE, True) == ["google_mail__send_email", "files__read_file"]


def test_apps_mode_binds_every_tool_of_each_app_searched_or_used():
    assert dynamic_tool_names(_history(), EXE, "apps") == [
        "google_mail__send_email",
        "google_mail__list_emails",
        "files__read_file",
    ]


def test_apps_mode_with_the_providers_app_map():
    exe = ["gmail_send_email", "gmail_find_email", "slack_send_channel_message"]
    app_of = {"gmail_send_email": "gmail", "gmail_find_email": "gmail", "slack_send_channel_message": "slack"}
    history = [
        HumanMessage(content="task"),
        AIMessage(content="", tool_calls=[{"name": "find_tools", "args": {"app_name": "gmail"}, "id": "c1"}]),
        ToolMessage(
            content=_find_tools_result("send", "gmail_send_email"), tool_call_id="c1", name="find_tools"
        ),
    ]
    assert dynamic_tool_names(history, exe, "apps", app_of) == ["gmail_send_email", "gmail_find_email"]


def test_nothing_is_bound_before_any_search():
    assert dynamic_tool_names([HumanMessage(content="task")], EXE, "apps") == []


# Executable set as prepare records it with agent spawning on: find_tools and the spawn tools have no app.
EXE_WITH_IN_GRAPH = ["find_tools", *EXE, "spawn_agent", "get_agent_result"]


def test_tools_of_no_app_are_bound_before_any_search():
    for mode in (True, "apps"):
        assert dynamic_tool_names([HumanMessage(content="task")], EXE_WITH_IN_GRAPH, mode) == [
            "spawn_agent",
            "get_agent_result",
        ], "find_tools is bound separately, so it is not listed"


def test_tools_of_no_app_are_kept_next_to_the_found_tools():
    assert dynamic_tool_names(_history(), EXE_WITH_IN_GRAPH, "apps") == [
        "google_mail__send_email",
        "google_mail__list_emails",
        "files__read_file",
        "spawn_agent",
        "get_agent_result",
    ]


async def _bind_dynamically(messages):
    """The configurable resolve_bind_tools hands to bind_tools in function-calling mode with dynamic binding."""
    captured = []

    async def fake_resolve(active_model, **kwargs):
        captured.append(kwargs["configurable"])
        return "BOUND"

    adapter = ga.AgentGraphAdapter(
        tracker=MagicMock(),
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={
            "_lc_bind_tools_executable_names": EXE_WITH_IN_GRAPH,
            "_lc_bind_tools_find_tools": object(),
        },
        base_tool_provider=None,
    )
    state = SimpleNamespace(chat_messages=messages)
    with patch.object(ga, "resolve_model_with_bind_tools", new=AsyncMock(side_effect=fake_resolve)):
        await adapter.resolve_bind_tools(state, object(), {"cuga_lite_execution_mode": "function_calling"})
    (cfg,) = captured
    return cfg


@pytest.mark.asyncio
async def test_resolve_bind_tools_binds_the_tools_of_no_app_and_find_tools_once(monkeypatch):
    monkeypatch.setattr(settings.advanced_features, "cuga_lite_fc_dynamic_tools", "apps", raising=False)
    cfg = await _bind_dynamically([HumanMessage(content="task")])
    assert cfg["cuga_lite_bind_tools_mode"] == "tools"
    assert cfg["cuga_lite_bind_tools_tool_names"] == ["spawn_agent", "get_agent_result"]
    assert cfg["cuga_lite_bind_tools_include_find_tools"] is True


@pytest.mark.asyncio
async def test_resolve_bind_tools_applies_the_bind_cap_from_settings(monkeypatch):
    monkeypatch.setattr(settings.advanced_features, "cuga_lite_fc_dynamic_tools", "apps", raising=False)
    monkeypatch.setattr(settings.advanced_features, "cuga_lite_bind_tools_max_count", 5, raising=False)
    cfg = await _bind_dynamically(_history())
    assert cfg["cuga_lite_bind_tools_tool_names"] == [
        "google_mail__send_email",
        "files__read_file",
        "spawn_agent",
        "get_agent_result",
    ]


def test_apps_mode_over_the_cap_binds_the_found_tools_instead():
    # App-wide: 3 tools + 2 of no app + find_tools = 6. A cap of 5 would hand the set to the shortlister.
    assert dynamic_tool_names(_history(), EXE_WITH_IN_GRAPH, "apps", max_count=5) == [
        "google_mail__send_email",
        "files__read_file",
        "spawn_agent",
        "get_agent_result",
    ]
    assert dynamic_tool_names(_history(), EXE_WITH_IN_GRAPH, "apps", max_count=6) == [
        "google_mail__send_email",
        "google_mail__list_emails",
        "files__read_file",
        "spawn_agent",
        "get_agent_result",
    ], "at the cap the app-wide set still fits"
    assert len(dynamic_tool_names(_history(), EXE_WITH_IN_GRAPH, "apps", max_count=0)) == 5, "cap off"


# -- the bound set over a whole run, through the real CugaLite graph ---------------------------------------------


class _Bound:
    def __init__(self, model):
        self._model = model

    async def ainvoke(self, messages, config=None, **kwargs):
        return self._model.next_reply()


class _ScriptedModel:
    """Queued replies; records the tool names bound for each model call."""

    def __init__(self, replies):
        self._replies = list(replies)
        self.bound: list = []

    def bind_tools(self, tools, **kwargs):
        self.bound.append([getattr(t, "name", str(t)) for t in tools])
        return _Bound(self)

    def next_reply(self):
        assert self._replies, "the run asked for more model calls than scripted"
        return self._replies.pop(0)


def _crm_provider():
    def make(name):
        def run(account_id: str) -> str:
            return f"{name} {account_id}"

        return StructuredTool.from_function(func=run, name=name, description=f"{name} tool")

    tools = [make(n) for n in ("crm_get_account", "crm_list_contacts", "crm_update_account")]
    from cuga.backend.cuga_graph.nodes.cuga_lite.providers.base import AppDefinition

    provider = MagicMock()
    provider.get_all_tools = AsyncMock(return_value=tools)
    provider.get_apps = AsyncMock(return_value=[AppDefinition(name="crm", description="CRM")])
    provider.get_tools = AsyncMock(return_value=tools)
    return provider


def _call(name, args, call_id):
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}]
    )


@pytest.mark.asyncio
async def test_found_tools_stay_bound_after_context_summarization(monkeypatch):
    """Summarization replaces the turn where a tool was found; the tool must stay bound for the rest of the run."""
    from langgraph.checkpoint.memory import MemorySaver

    from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph import shared_nodes
    from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import CugaLiteState, create_cuga_lite_graph

    monkeypatch.setattr(settings.advanced_features, "cuga_lite_fc_dynamic_tools", True, raising=False)
    monkeypatch.setattr(settings.advanced_features, "cuga_lite_find_tools_names_list", True, raising=False)
    monkeypatch.setattr(settings.policy, "enabled", False, raising=False)

    async def summarize(messages, *args, **kwargs):
        # Stand-in for apply_context_summarization: a summary replaces all but the last message.
        if len(messages) <= 3:
            return messages
        return [HumanMessage(content="Summary: the CRM tools were found."), messages[-1]]

    monkeypatch.setattr(shared_nodes, "apply_context_summarization", summarize)

    model = _ScriptedModel(
        [
            _call(
                "find_tools",
                {"app_name": "crm", "tool_names": ["crm_get_account", "crm_list_contacts"]},
                "c1",
            ),
            _call("crm_get_account", {"account_id": "a1"}, "c2"),
            _call("crm_get_account", {"account_id": "a2"}, "c3"),
            AIMessage(content="Done."),
        ]
    )
    graph = create_cuga_lite_graph(model=model, tool_provider=_crm_provider(), apps_list=[], thread_id="t")
    result = await graph.compile(checkpointer=MemorySaver()).ainvoke(
        CugaLiteState(chat_messages=[HumanMessage(content="Check accounts a1 and a2.")]),
        config={
            "configurable": {
                "thread_id": "fc-summarized",
                "enable_todos": False,
                "cuga_lite_execution_mode": "function_calling",
                "shortlisting_tool_threshold": 0,
            }
        },
    )

    assert result["final_answer"] == "Done."
    assert len(model.bound) == 4
    assert "crm_list_contacts" in model.bound[1], "loaded by name on the first call"
    assert not any("find_tools" in str(getattr(m, "tool_calls", "")) for m in result["chat_messages"]), (
        "the find_tools turn was summarized away"
    )
    assert "crm_list_contacts" in model.bound[3], "found earlier, so still bound after the summary"
