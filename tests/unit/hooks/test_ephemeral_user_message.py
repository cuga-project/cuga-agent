"""Text that a hook wants sent after the history: ``HookResult(ephemeral_user_message=...)`` from ``before_llm_call``.

The registry keeps it apart from the text for the system prompt. In the real CugaAgent loop (SDK), in CodeAct
and in function calling, it is the last message of the model call it was said for, and it is never kept: the
next call has its own, and the history holds none. Scripted models, no network.
"""

from __future__ import annotations

from typing import Any, List, Optional

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool

from cuga.backend.hooks import AgentHooks, HookRegistry, HookResult
from cuga.sdk import CugaAgent

pytestmark = pytest.mark.unit

MARKER = "AFTER-HISTORY-MARKER"
NOW = "STATE-NOW-7f3"


class _State(AgentHooks):
    """Says one thing for the system prompt, and something new for after the history of every call."""

    def __init__(self) -> None:
        self.calls = 0

    def before_llm_call(self, thread_id):
        self.calls += 1
        return HookResult(message=MARKER, ephemeral_user_message=f"{NOW} call {self.calls}")


class _Says(AgentHooks):
    def __init__(self, said: Any) -> None:
        self.said = said

    def before_llm_call(self, thread_id):
        return self.said

    def after_tool_call(self, tool, args, result):
        return self.said


# ── The registry ─────────────────────────────────────────────────────────────


def test_the_registry_keeps_the_two_kinds_of_text_apart():
    registry = HookRegistry(
        [
            _Says("for the system prompt"),
            _Says(HookResult(ephemeral_user_message="after the history")),
            _Says(HookResult(message="both: system", ephemeral_user_message="both: after")),
            _Says(None),
        ]
    )

    system, ephemeral_user_message = registry.before_llm_call_parts("t1")

    assert system == "for the system prompt\n\nboth: system"
    assert ephemeral_user_message == "after the history\n\nboth: after"


def test_a_caller_with_no_place_after_the_history_loses_nothing():
    registry = HookRegistry([_Says(HookResult(message="system", ephemeral_user_message="after"))])

    assert registry.before_llm_call("t1") == "system\n\nafter"
    assert HookRegistry([_Says(HookResult(ephemeral_user_message="after"))]).before_llm_call("t1") == "after"
    assert HookRegistry([_Says(None)]).before_llm_call_parts("t1") == (None, None)


def test_the_event_tells_all_that_was_said_wherever_it_goes():
    registry = HookRegistry([_Says(HookResult(ephemeral_user_message="after"))])
    events: list = []
    registry.add_listener(events.append)

    registry.before_llm_call_parts("t1")

    assert [(e.hook, e.outcome, e.message) for e in events] == [("before_llm_call", "inject", "after")]


def test_only_the_hook_before_a_model_call_has_a_place_after_the_history():
    registry = HookRegistry([_Says(HookResult(ephemeral_user_message="after"))])
    events: list = []
    registry.add_listener(events.append)

    note = registry.after_tool_call("touch", {}, "done")

    assert note is None and [(e.hook, e.outcome, e.message) for e in events] == [
        ("after_tool_call", "observe", None)
    ]


def test_the_trace_of_a_hook_call_tells_it_as_well(monkeypatch):
    """With tracing on, every call of a hook is one observation, and its output is what the hook decided.
    What a hook wants sent after the history stands there next to its text for the system prompt, and only
    for the hook before a model call."""
    from contextlib import contextmanager

    from cuga.backend.hooks import registry as registry_module

    outputs: list = []

    class _Span:
        def update(self, **fields):
            outputs.append(fields["output"])

    @contextmanager
    def observation(hook_name, hook, input):
        yield _Span()

    monkeypatch.setattr(registry_module, "hook_observation", observation)
    registry = HookRegistry(
        [
            _Says(HookResult(ephemeral_user_message="after")),
            _Says(HookResult(message="system", ephemeral_user_message="both")),
        ]
    )

    registry.before_llm_call_parts("t1")
    registry.after_tool_call("touch", {}, "done")

    assert outputs == [
        {"outcome": "inject", "ephemeral_user_message": "after"},
        {"outcome": "inject", "message": "system", "ephemeral_user_message": "both"},
        {"outcome": "observe"},
        {"outcome": "note", "message": "system"},
    ]


# ── CodeAct ──────────────────────────────────────────────────────────────────

TOUCHED: List[str] = []


async def _touch(name: str) -> str:
    """Record a name and return it."""
    TOUCHED.append(name)
    return f"touched {name}"


def _tool() -> StructuredTool:
    return StructuredTool.from_function(coroutine=_touch, name="touch", description="Record a name.")


class _CodeActModel(BaseChatModel):
    """Replies with the next script entry on each agent-loop call, and keeps the messages of each."""

    script: List[str]
    given: List[List[BaseMessage]] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "_CodeActModel":
        return self

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        system = next((m.content for m in messages if isinstance(m, SystemMessage)), "")
        if MARKER not in str(system):  # a helper call, for example a summarizer
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="helper reply"))])
        self.given.append(list(messages))
        text = self.script[min(len(self.given), len(self.script)) - 1]
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


@pytest.fixture(autouse=True)
def _no_services(monkeypatch):
    from cuga.config import settings

    monkeypatch.setenv("OPENAI_API_KEY", "scripted-run-no-calls")  # helper clients are built, never called
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/unused")
    monkeypatch.setattr(settings.policy, "enabled", False, raising=False)
    monkeypatch.setattr(settings.evolve, "enabled", False, raising=False)
    TOUCHED.clear()


def _texts(messages: List[BaseMessage]) -> List[str]:
    return [str(m.content) for m in messages]


async def test_in_codeact_the_text_is_the_last_message_of_its_call_and_is_not_kept():
    hooks = _State()
    model = _CodeActModel(script=['```python\nprint(await touch(name="a"))\n```', "done"], given=[])
    agent = CugaAgent(
        tools=[_tool()], model=model, hooks=[hooks], auto_load_policies=False, filesystem_sync=False
    )

    result = await agent.invoke("Touch a.", thread_id="after-history-codeact")

    first, second = model.given
    assert TOUCHED == ["a"] and result.answer == "done"
    assert isinstance(first[-1], HumanMessage) and first[-1].content == f"{NOW} call 1"
    assert isinstance(second[-1], HumanMessage) and second[-1].content == f"{NOW} call 2"
    assert not any(NOW in text for text in _texts(second[:-1])), (
        "what was said for the first call was not kept"
    )
    assert any("touched a" in text for text in _texts(second[:-1])), "the history itself is there"
    assert MARKER in _texts(first)[0] and NOW not in _texts(first)[0], (
        "the system prompt holds only its own part"
    )
    told = [e for e in result.hook_events if e["hook"] == "before_llm_call"]
    assert [e["outcome"] for e in told] == ["inject", "inject"] and NOW in told[0]["message"]


# ── Function calling ─────────────────────────────────────────────────────────


class _Bound:
    def __init__(self, model: Any) -> None:
        self._model = model

    async def ainvoke(self, messages: Any, config: Any = None, **kwargs: Any) -> Any:
        return await self._model.ainvoke(messages, config=config, **kwargs)


class _CallingModel:
    def __init__(self, replies: List[AIMessage]) -> None:
        self._replies = list(replies)
        self.given: List[List[BaseMessage]] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Bound:
        return _Bound(self)  # a real bind returns a new runnable, never the model itself

    async def ainvoke(self, messages: Any, config: Any = None, **kwargs: Any) -> Any:
        self.given.append(list(messages))
        return self._replies.pop(0)


def _call(name: str, call_id: str) -> dict:
    return {"name": "touch", "args": {"name": name}, "id": call_id, "type": "tool_call"}


async def test_in_function_calling_the_text_comes_after_the_tool_reply_and_is_not_kept():
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import FC_VARIABLES_NOTE

    hooks = _State()
    model = _CallingModel(
        [
            AIMessage(content="", tool_calls=[_call("a", "call_1")]),
            AIMessage(content="Touched a."),
            AIMessage(content="Nothing more to do."),
        ]
    )
    agent = CugaAgent(tools=[_tool()], model=model, hooks=[hooks], execution_mode="function_calling")

    first_turn = await agent.invoke("Touch a.", thread_id="after-history-fc")
    second_turn = await agent.invoke("Anything else?", thread_id="after-history-fc")

    first, second, third = model.given
    assert (
        TOUCHED == ["a"] and first_turn.answer == "Touched a." and second_turn.answer == "Nothing more to do."
    )
    assert [type(m) for m in first] == [SystemMessage, HumanMessage, HumanMessage]
    assert first[-1].content == f"{NOW} call 1"
    assert isinstance(second[-2], ToolMessage) and isinstance(second[-1], HumanMessage)
    assert second[-1].content == f"{NOW} call 2", "after the reply of the tool, where the conversation ends"
    assert third[-1].content == f"{NOW} call 3"
    for given in (second, third):
        assert not any(NOW in text for text in _texts(given[:-1])), (
            "none of an earlier call is in the history"
        )
    # What CUGA itself adds to the user's request stays with that request, not with the hook's text.
    assert FC_VARIABLES_NOTE in second[1].content and FC_VARIABLES_NOTE not in second[-1].content
