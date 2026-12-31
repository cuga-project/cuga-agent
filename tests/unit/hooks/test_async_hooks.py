"""Hooks that are ``async def``: CUGA awaits them, and a call that cannot wait for them does not run."""

import asyncio
import threading
from typing import Any, List

import pytest
from langchain_core.callbacks import AsyncCallbackManager
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tools import StructuredTool

from cuga.backend.hooks import (
    AgentHooks,
    HookBlocked,
    HookRegistry,
    HookResult,
    HooksCallback,
    wrap_tools_with_hooks,
)
from cuga.sdk import CugaAgent
from tests.unit.hooks.test_agent_loop import MARKER, ONE_TOUCH, SEND_BACK, TOUCHED, ScriptedModel, touch

pytestmark = pytest.mark.unit


def _hooked(*hooks: Any) -> tuple:
    """A tool that notes its calls, with an async and a sync way to call it."""
    ran: List[str] = []

    def send(to: str) -> str:
        ran.append(to)
        return f"sent to {to}"

    async def asend(to: str) -> str:
        return send(to)

    tool = StructuredTool.from_function(func=send, coroutine=asend, name="send", description="Send.")
    return wrap_tools_with_hooks([tool], HookRegistry(list(hooks)))[0], ran


class _Check(AgentHooks):
    def __init__(self, reason: str = ""):
        self.reason, self.blocked = reason, []

    async def before_tool_call(self, tool, args):
        await asyncio.sleep(0)
        return self.reason or None

    async def after_tool_call(self, tool, args, result):
        await asyncio.sleep(0)
        return "Tell the user."

    async def tool_blocked(self, tool, args, message):
        await asyncio.sleep(0)
        self.blocked.append(message)


async def test_an_async_hook_can_stop_a_call_or_add_a_note():
    stop = _Check("Not allowed.")
    tool, ran = _hooked(stop)
    with pytest.raises(HookBlocked, match="Not allowed."):
        await tool.ainvoke({"to": "a"})
    assert (ran, stop.blocked) == ([], ["Not allowed."])

    tool, ran = _hooked(_Check())
    assert await tool.ainvoke({"to": "a"}) == "sent to a\n\nTell the user."


async def test_calls_wait_at_the_same_time():
    class Together(AgentHooks):
        waiting, everybody = 0, asyncio.Event()

        async def before_tool_call(self, tool, args):
            self.waiting += 1
            if self.waiting == 3:
                self.everybody.set()
            await self.everybody.wait()  # goes on only when the three calls wait together

    tool, ran = _hooked(Together())
    await asyncio.wait_for(asyncio.gather(*(tool.ainvoke({"to": name}) for name in "abc")), timeout=5)
    assert sorted(ran) == ["a", "b", "c"]


async def test_a_call_that_is_cancelled_during_the_check_does_not_run():
    class Slow(AgentHooks):
        on_error = "continue"

        async def before_tool_call(self, tool, args):
            await asyncio.Event().wait()

    tool, ran = _hooked(Slow())
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(tool.ainvoke({"to": "a"}), timeout=0.05)
    assert ran == []


def test_a_synchronous_call_is_stopped_when_a_check_is_async():
    tool, ran = _hooked(_Check())
    with pytest.raises(HookBlocked, match="the check of _Check failed"):
        tool.invoke({"to": "a"})
    assert ran == []


@pytest.mark.parametrize(("on_error", "runs"), [("continue", True), ("block", False)])
@pytest.mark.parametrize("is_async", [True, False])
async def test_a_failed_check_stops_the_call_only_when_the_hook_wants_this(on_error, runs, is_async):
    class Sync(AgentHooks):
        def before_tool_call(self, tool, args):
            raise TimeoutError("http://internal-address")

    class Async(AgentHooks):
        async def before_tool_call(self, tool, args):
            raise TimeoutError("http://internal-address")

    hook = Async() if is_async else Sync()
    hook.on_error = on_error
    tool, ran = _hooked(hook)
    if runs:
        await tool.ainvoke({"to": "a"})
    else:
        with pytest.raises(HookBlocked) as stopped:
            await tool.ainvoke({"to": "a"})
        assert "internal-address" not in str(stopped.value)  # the model sees this text
    assert ran == (["a"] if runs else [])


async def test_a_failed_hook_that_only_observes_never_stops_a_call():
    class Audit(AgentHooks):
        on_error = "block"

        async def after_tool_call(self, tool, args, result):
            raise TimeoutError

    tool, ran = _hooked(Audit())
    assert await tool.ainvoke({"to": "a"}) == "sent to a"
    assert ran == ["a"]


async def _model_answers(registry: HookRegistry, text: str) -> None:
    """What LangChain does when an async model call ends."""
    [run] = await AsyncCallbackManager(handlers=[HooksCallback(registry)]).on_llm_start({}, ["a prompt"])
    await run.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(text))]]))


async def test_a_slow_normal_after_llm_call_does_not_stop_the_event_loop():
    loop_went_on = threading.Event()

    class Audit(AgentHooks):
        def after_llm_call(self, text):
            # Only the event loop sets this, so a hook that runs on the loop waits in vain.
            self.seen = (text, loop_went_on.wait(timeout=5), registry.thread_id)

    audit = Audit()
    registry = HookRegistry([audit])
    with registry.run("t1"):
        asyncio.get_running_loop().call_later(0.01, loop_went_on.set)
        await _model_answers(registry, "Hello.")
        assert audit.seen == ("Hello.", True, "t1")  # the worker thread knows the run
        assert [event["hook"] for event in registry.run_events()] == ["after_llm_call"]


async def test_an_async_after_llm_call_runs_on_the_event_loop():
    class Audit(AgentHooks):
        async def after_llm_call(self, text):
            self.loop = asyncio.get_running_loop()

    audit = Audit()
    await _model_answers(HookRegistry([audit]), "Hello.")
    assert audit.loop is asyncio.get_running_loop()


class _Everywhere(AgentHooks):
    """All nine hooks are async."""

    def __init__(self):
        self.seen: List[str] = []

    async def _note(self, name: str) -> None:
        await asyncio.sleep(0)
        self.seen.append(name)

    async def session_start(self, thread_id):
        await self._note("session_start")

    async def on_user_message(self, message, thread_id):
        await self._note("on_user_message")
        return HookResult(answer="Hello.") if message == "Hi" else None

    async def before_llm_call(self, thread_id):
        await self._note("before_llm_call")
        return MARKER

    async def after_llm_call(self, text):
        await self._note("after_llm_call")

    async def after_plan(self, code):
        await self._note("after_plan")

    async def before_tool_call(self, tool, args):
        await self._note("before_tool_call")

    async def after_tool_call(self, tool, args, result):
        await self._note("after_tool_call")

    async def before_reply(self, answer):
        await self._note("before_reply")
        return SEND_BACK if answer == "first" else HookResult(answer=answer + "!")

    async def on_task_end(self, answer):
        await self._note("on_task_end")


async def test_every_hook_of_a_run_can_be_async(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "scripted-run-no-calls")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/unused")
    TOUCHED.clear()
    hooks = _Everywhere()
    model = ScriptedModel(script=[ONE_TOUCH, "ANSWER:first", "ANSWER:second"], seen=[])
    agent = CugaAgent(
        tools=[touch], model=model, hooks=[hooks], auto_load_policies=False, filesystem_sync=False
    )

    result = await agent.invoke("Touch a.")
    assert (result.answer, TOUCHED) == ("second!", ["a"])
    assert set(hooks.seen) == {
        "session_start", "on_user_message", "before_llm_call", "after_llm_call", "after_plan",
        "before_tool_call", "after_tool_call", "before_reply", "on_task_end",
    }  # fmt: skip
    assert (hooks.seen.count("before_reply"), hooks.seen.count("on_task_end")) == (2, 1)
    assert SEND_BACK in model.seen[2]

    steps = model.step
    assert (await agent.invoke("Hi")).answer == "Hello."
    assert model.step == steps  # the hook answered, so the model was not asked
