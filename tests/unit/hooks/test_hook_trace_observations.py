"""Which trace observations the hook registry and the tool wrappers open (#1277). The observations themselves are
checked with the real Langfuse exporter in tests/unit/test_langfuse_hook_nesting.py."""

from contextlib import contextmanager

import pytest
from langchain_core.tools import tool

from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import (
    ToolCallTracker,
    make_recording_awaitable,
    tracked_tool,
)
from cuga.backend.hooks import AgentHooks, HookBlocked, HookRegistry, wrap_tools_with_hooks
from cuga.backend.hooks import registry as registry_module
from cuga.backend.observability import langfuse_sdk as lf

pytestmark = pytest.mark.unit


class _Span:
    def __init__(self, name, input):
        self.name, self.input, self.updates, self.recorded = name, input, [], False

    def __bool__(self):
        return True

    def update(self, **fields):
        self.updates.append(fields)


@pytest.fixture
def spans(monkeypatch):
    opened = []

    @contextmanager
    def hook_observation(hook_name, hook, input):
        opened.append(_Span(f"hook.{hook_name}", input))
        yield opened[-1]

    monkeypatch.setattr(registry_module, "hook_observation", hook_observation)
    return opened


def test_only_implemented_hooks_get_an_observation_with_input_and_output(spans):
    class Notes(AgentHooks):
        def after_tool_call(self, tool, args, result):
            return "noted"

    class HostBase:  # a host library's own base class: defaults that only return None, with or without a docstring
        def before_tool_call(self, tool, args):
            """Called before each tool call."""

        def after_tool_call(self, tool, args, result):
            return None

    class HostHooks(HostBase):
        def before_reply(self, answer):
            pass

    registry = HookRegistry([AgentHooks(), HostHooks(), Notes()])
    registry.before_tool_call("lookup", {"value": 1})
    assert spans == []
    assert registry.after_tool_call("lookup", {"value": 1}, {"ok": True}) == "noted"
    assert [(s.name, s.input) for s in spans] == [
        ("hook.after_tool_call", {"tool": "lookup", "args": {"value": 1}, "result": {"ok": True}})
    ]
    assert spans[0].updates == [{"output": {"outcome": "note", "message": "noted"}}]


def test_a_class_named_agent_hooks_that_overrides_a_hook_gets_its_observation(spans):
    class Base:
        def before_tool_call(self, tool, args):
            return None

    class AgentHooks(Base):  # the name of the class does not decide
        def before_tool_call(self, tool, args):
            return "stop"

    assert HookRegistry([AgentHooks()]).before_tool_call("lookup", {}) == "stop"
    assert [s.name for s in spans] == ["hook.before_tool_call"]
    assert spans[0].updates == [{"output": {"outcome": "block", "message": "stop"}}]


def test_a_hook_that_raises_is_an_error_and_a_raised_block_is_a_decision(spans):
    class Broken(AgentHooks):
        def before_reply(self, answer):
            raise ValueError("boom")

        def before_tool_call(self, tool, args):
            raise HookBlocked("not allowed")

    registry = HookRegistry([Broken()])
    registry.before_reply("hi")
    assert spans[0].updates == [{"error": "ValueError: boom"}]
    with pytest.raises(HookBlocked):
        registry.before_tool_call("lookup", {})
    assert spans[1].updates == [{"output": {"outcome": "block", "message": "not allowed"}}]


def test_before_reply_answer_is_in_the_output(spans):
    class Rewrite(AgentHooks):
        def before_reply(self, answer):
            from cuga.backend.hooks import HookResult

            return HookResult(answer="new", details=[{"rule": "r"}])

    HookRegistry([Rewrite()]).before_reply("old")
    assert spans[0].input == {"answer": "old"}
    assert spans[0].updates == [
        {"output": {"outcome": "rewrite", "answer": "new", "details": [{"rule": "r"}]}}
    ]


class _Client:
    """Records which observations are opened and which are made when a call ends."""

    def __init__(self):
        self.opened, self.recorded, self.updates, self.late = [], [], [], []

    @contextmanager
    def start_as_current_observation(self, **fields):
        self.opened.append(fields["name"])
        yield self

    def update(self, **fields):
        self.updates.append(fields)

    def start_observation(self, **fields):
        self.recorded.append(fields["name"])
        self.late.append(fields)
        return self

    def end(self):
        pass


@pytest.fixture
def client(monkeypatch):
    fake = _Client()
    monkeypatch.setattr(lf, "enabled", lambda: True)
    monkeypatch.setattr(lf, "_client", lambda: fake)
    monkeypatch.setattr(lf, "_has_current_span", lambda: True)
    return fake


@tool
async def lookup(value: int) -> dict:
    """Return the value."""
    return {"value": value}


@pytest.mark.asyncio
async def test_hooked_tool_opens_one_tool_observation_and_a_record_fills_it(client):
    class Watch(AgentHooks):
        def before_tool_call(self, tool, args):
            ToolCallTracker.record_call("helper", {}, "x")  # a tool the hook calls: its own observation
            return None

    hooked = wrap_tools_with_hooks([lookup], HookRegistry([Watch()]), record=True)[0]
    assert await hooked.coroutine(value=2) == {"value": 2}
    assert client.opened == ["lookup", "hook.before_tool_call (Watch)"]
    assert client.recorded == ["helper"]  # the wrapper's record of "lookup" filled the open observation


@pytest.mark.asyncio
async def test_no_tool_observation_is_opened_next_to_a_stock_handler(client, monkeypatch):
    monkeypatch.setattr(lf, "_stock_handler_in_run", lambda: True)
    hooked = wrap_tools_with_hooks([lookup], HookRegistry([AgentHooks()]), record=True)[0]
    assert await hooked.coroutine(value=2) == {"value": 2}
    assert client.opened == []
    assert client.recorded == ["lookup"]  # recorded when the call ends, as before


@pytest.mark.asyncio
async def test_tracing_off_opens_nothing(client, monkeypatch):
    monkeypatch.setattr(lf, "enabled", lambda: False)

    class Watch(AgentHooks):
        def before_tool_call(self, tool, args):
            return None

    hooked = wrap_tools_with_hooks([lookup], HookRegistry([Watch()]), record=True)[0]
    assert await hooked.coroutine(value=2) == {"value": 2}
    assert client.opened == [] and client.recorded == []


@pytest.mark.asyncio
async def test_a_same_named_tool_called_inside_a_tool_does_not_fill_the_outer_observation(client):
    @tracked_tool(app_name="inner_app")
    async def lookup(value):
        return value

    async def outer(value):
        return (await lookup(value)) * 2

    wrapped = make_recording_awaitable(outer, "lookup", app_name="outer_app", param_names=["value"])
    assert await wrapped(3) == 6
    assert client.opened == ["lookup"]
    # the inner call is an observation of its own; the outer one is filled in with the outer call
    assert [(o["metadata"]["app"], o["output"]) for o in client.late] == [("inner_app", 3)]
    assert [(u["metadata"]["app"], u["output"]) for u in client.updates if "output" in u] == [
        ("outer_app", 6)
    ]


@pytest.mark.asyncio
async def test_a_tracked_tool_under_the_recorder_fills_the_open_observation(client):
    @tracked_tool(app_name="shop")
    async def lookup(value):
        return value

    wrapped = make_recording_awaitable(lookup, "lookup", app_name="shop", param_names=["value"])
    assert await wrapped(3) == 3
    assert client.opened == ["lookup"] and client.late == []
    assert [u["output"] for u in client.updates if "output" in u] == [3]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ok", "error"])
async def test_find_tools_is_recorded_at_the_end_next_to_a_stock_handler(client, monkeypatch, outcome):
    monkeypatch.setattr(lf, "_stock_handler_in_run", lambda: True)

    async def find(query):
        if outcome == "error":
            raise ValueError("no index")
        return [query]

    traced = lf.traced_tool(find, "find_tools", ["query"])
    if outcome == "ok":
        assert await traced("orders") == ["orders"]
    else:
        with pytest.raises(ValueError):
            await traced("orders")
    assert client.opened == []
    assert [(o["name"], o["input"], o["output"], o["level"]) for o in client.late] == [
        (
            "find_tools",
            {"query": "orders"},
            ["orders"] if outcome == "ok" else None,
            None if outcome == "ok" else "ERROR",
        )
    ]
