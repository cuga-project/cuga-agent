"""A hook asks the user for a yes before a tool call runs (``AskUser``): in the graph of the server and in the SDK."""

import json
from typing import Any, Dict, List, Optional

import pytest

from cuga import CugaAgent, InteractionResume
from cuga.backend.activity_tracker.tracker import ActivityTracker
from cuga.backend.cuga_graph.nodes.chat.chat_agent.chat_agent import ChatAgent
from cuga.backend.cuga_graph.nodes.human_in_the_loop.followup_model import ActionResponse
from cuga.backend.cuga_graph.nodes.human_in_the_loop.user_interaction import without_host_interactions
from cuga.backend.cuga_graph.state.agent_state import AgentState, default_state
from cuga.backend.cuga_graph.utils.agent_loop import AgentLoop, AgentLoopAnswer
from cuga.backend.hooks import AgentHooks, AskUser, HookBlocked, HookRegistry, wrap_tools_with_hooks
from tests.unit.hooks.test_agent_loop import MARKER, ONE_TOUCH, TOUCHED, ScriptedModel, touch
from tests.unit.hooks.test_server_hooks import _graph, configure  # noqa: F401

pytestmark = pytest.mark.unit

TOUCH_BOTH = 'import asyncio\nprint(await asyncio.gather(touch(name="b"), touch(name="a"), touch(name="c")))'


class Confirm(AgentHooks):
    """Asks before ``touch(name="a")`` and keeps the yes for exactly these arguments, for one call."""

    asks_user = True

    def __init__(self):
        self.yes: List[Dict[str, Any]] = []
        self.answers: List[bool] = []

    def before_llm_call(self, thread_id):
        return MARKER

    async def before_tool_call(self, tool, args):
        if args != {"name": "a"}:
            return None
        if args in self.yes:
            self.yes.remove(args)
            return None
        return AskUser("Touch a?", data={"args": args}, yes="Touch it")

    async def on_user_answer(self, data, answer):
        self.answers.append(answer)
        if answer:
            self.yes.append(data["args"])


class Choose(Confirm):
    """The same with a question that has two answers."""

    async def before_tool_call(self, tool, args):
        ask = await super().before_tool_call(tool, args)
        return ask and AskUser("Which touch?", data=ask.data, choices={"soft": "Softly", "hard": "Hard"})


def _loop(graph) -> AgentLoop:
    return AgentLoop(
        thread_id="t", langfuse_handler=None, graph=graph.graph, tracker=ActivityTracker(), agent_id="agent-1"
    )


async def _say(graph, text: str) -> List[Any]:
    state: AgentState = default_state(page=None, observation=None, goal="")
    state.input, state.thread_id = text, "t"
    return [e async for e in _loop(graph).run_stream(state)]


async def _click(graph, card: Dict[str, Any], yes: bool, value: Optional[str] = None) -> List[Any]:
    """What the page sends for a button of the card."""
    response = ActionResponse(
        action_id=card["action_id"],
        response_type=card["type"],
        timestamp="2030-01-01T00:00:00Z",
        confirmed=yes,
        selected_values=[value] if value else None,
        additional_data=card["additional_data"],
    )
    return [e async for e in _loop(graph).run_stream(resume=response)]


def _card(events: List[Any]) -> Dict[str, Any]:
    (event,) = [e for e in events if isinstance(e, str) and e.startswith("event: SuggestHumanActions")]
    return json.loads(event.split("data: ", 1)[1])


def _answer(events: List[Any]) -> str:
    return [e.answer for e in events if isinstance(e, AgentLoopAnswer)][-1]


async def test_after_a_yes_the_call_runs_once(configure, monkeypatch):  # noqa: F811
    hook = Confirm()
    configure(lambda: hook)
    graph = await _graph(monkeypatch, [ONE_TOUCH, ONE_TOUCH, "ANSWER:done"])

    card = _card(await _say(graph, "Touch a."))
    assert (card["type"], card["description"]) == ("confirmation", "Touch a?")
    assert (card["button_text"], card["cancel_text"]) == ("Touch it", "No")
    assert TOUCHED == []

    assert "done" in _answer(await _click(graph, card, yes=True))
    assert TOUCHED == ["a"]
    assert (hook.answers, hook.yes) == ([True], [])


async def test_after_a_no_the_call_does_not_run(configure, monkeypatch):  # noqa: F811
    """Also when the model makes the call again: the hook asks again."""
    hook = Confirm()
    configure(lambda: hook)
    graph = await _graph(monkeypatch, [ONE_TOUCH, ONE_TOUCH, "ANSWER:nothing done"])
    card = _card(await _say(graph, "Touch a."))
    second = _card(await _click(graph, card, yes=False))
    assert "nothing done" in _answer(await _click(graph, second, yes=False))
    assert TOUCHED == []
    assert hook.answers == [False, False]


async def test_the_hook_gets_the_choice_of_the_user(configure, monkeypatch):  # noqa: F811
    hook = Choose()
    configure(lambda: hook)
    graph = await _graph(monkeypatch, [ONE_TOUCH, ONE_TOUCH, "ANSWER:done"])
    card = _card(await _say(graph, "Touch a."))
    assert (card["type"], card["button_text"]) == ("single_select", None)
    assert [(option["value"], option["label"]) for option in card["options"]] == [
        ("soft", "Softly"),
        ("hard", "Hard"),
    ]
    assert "done" in _answer(await _click(graph, card, yes=True, value="hard"))
    assert (TOUCHED, hook.answers) == (["a"], ["hard"])


@pytest.mark.parametrize(("yes", "value"), [(False, None), (True, None), (True, "not a choice")])
async def test_without_a_valid_choice_the_call_does_not_run(configure, monkeypatch, yes, value):  # noqa: F811
    hook = Choose()
    configure(lambda: hook)
    graph = await _graph(monkeypatch, [ONE_TOUCH, "ANSWER:nothing done"])
    card = _card(await _say(graph, "Touch a."))
    assert "nothing done" in _answer(await _click(graph, card, yes=yes, value=value))
    assert (TOUCHED, hook.answers) == ([], [False])


async def test_a_new_message_drops_the_question(configure, monkeypatch):  # noqa: F811
    hook = Confirm()
    configure(lambda: hook)
    graph = await _graph(monkeypatch, [ONE_TOUCH, "ANSWER:hello", ONE_TOUCH, "ANSWER:asked again"])
    old = _card(await _say(graph, "Touch a."))
    events = await _say(graph, "Something else.")
    assert "hello" in _answer(events)
    assert not any(isinstance(e, str) and e.startswith("event: SuggestHumanActions") for e in events)

    # A click on the card of the first question does not answer the second one.
    _card(await _say(graph, "Touch a."))
    await _click(graph, old, yes=True)
    assert TOUCHED == []
    assert hook.answers == []


async def test_calls_at_the_same_time_do_not_run_during_the_question(configure, monkeypatch):  # noqa: F811
    configure(Confirm)
    graph = await _graph(monkeypatch, [TOUCH_BOTH, "ANSWER:done"])
    _card(await _say(graph, "Touch all."))
    assert TOUCHED == ["b"]


@pytest.mark.parametrize(
    ("hook", "text", "result"), [(Confirm, "Touch a?", True), (Choose, "Which touch?", "soft")]
)
async def test_the_sdk_gives_the_question_to_the_host(hook, text, result):
    TOUCHED.clear()
    hook = hook()
    model = ScriptedModel(script=[ONE_TOUCH, ONE_TOUCH, "ANSWER:done"], seen=[])
    agent = CugaAgent(
        tools=[touch],
        model=model,
        hooks=[hook],
        auto_load_policies=False,
        filesystem_sync=False,
        enable_knowledge=False,
    )
    pending = (await agent.invoke("Touch a.", thread_id="t")).pending_interaction
    assert (pending.kind, pending.data["text"], TOUCHED) == ("hook_question", text, [])
    done = await agent.invoke(
        None, thread_id="t", resume=InteractionResume(id=pending.id, status="resolved", result=result)
    )
    assert "done" in done.answer
    assert (TOUCHED, hook.answers) == (["a"], [result])


async def test_a_call_that_another_hook_blocks_needs_no_question():
    class Block(AgentHooks):
        def before_tool_call(self, tool, args):
            return "Not allowed."

    registry = HookRegistry([Confirm(), Block()])
    assert await registry.abefore_tool_call("touch", {"name": "a"}) == "Not allowed."


async def test_where_nobody_can_be_asked_the_call_does_not_run(configure):  # noqa: F811
    TOUCHED.clear()

    class NotDeclared(Confirm):
        asks_user = False

    (tool,) = wrap_tools_with_hooks([touch], HookRegistry([NotDeclared()]))
    with pytest.raises(HookBlocked, match="cannot be asked"):
        await tool.ainvoke({"name": "a"})

    (tool,) = wrap_tools_with_hooks([touch], HookRegistry([Confirm()]))
    with without_host_interactions(), pytest.raises(ValueError, match="delegated"):
        await tool.ainvoke({"name": "a"})

    configure(Confirm)
    chat = ChatAgent.__new__(ChatAgent)
    chat.__dict__.update(tools=[touch], base_tools=[], use_regular_chat=True, _is_setup=True)
    assert "cannot be asked" in await chat.execute_tool({"name": "touch", "args": {"name": "a"}})
    assert TOUCHED == []
