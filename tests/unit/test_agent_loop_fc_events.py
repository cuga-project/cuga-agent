"""Function-calling steps stream to the UI like code steps.

``get_event_message`` maps subgraph nodes to StreamEvents. A native tool-call turn
is shown as the code a block would have shown, and the sandbox step that answers it
appends ToolMessages instead of an "Execution output:" message — without the
tool-result branch the UI showed nothing between the question and the answer.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from cuga.backend.cuga_graph.utils.agent_loop import ENVIRONMENT_TOOLS, AgentLoop

pytestmark = pytest.mark.unit

_CALL = {"name": "echo", "args": {"value": 7}, "id": "c1", "type": "tool_call"}


_BLOCK = 'try:\n    tool_result_c1 = _fc_keep(await echo(**{"value": 7}))\n'


def _event(node, messages, script=None):
    return (
        ("CugaLiteSubgraph",),
        {node: {"chat_messages": messages, "script": script, "variables_storage": {}}},
    )


def test_native_tool_calls_stream_as_a_code_step_never_the_internal_block():
    """A function-calling turn carries the translated block in ``script``; the UI shows the calls."""
    messages = [HumanMessage(content="q"), AIMessage(content="", tool_calls=[_CALL])]
    ev = AgentLoop.get_event_message(MagicMock(), _event("call_model", messages, script=_BLOCK))
    assert ev.name == "CodeAgent"
    data = json.loads(ev.data)
    assert (
        data["code"] == 'echo({"value": 7})' and data["summary"] == "Tool calls issued, preparing to execute"
    )
    assert "_fc_keep" not in ev.data


def test_a_codeact_script_still_streams_as_generated_code():
    messages = [HumanMessage(content="q"), AIMessage(content="```python\nprint(1)\n```")]
    ev = AgentLoop.get_event_message(MagicMock(), _event("call_model", messages, script="print(1)"))
    data = json.loads(ev.data)
    assert data["code"] == "print(1)" and data["summary"] == "Code generated, preparing to execute"


def test_tool_results_from_the_sandbox_stream_as_execution_output():
    messages = [
        HumanMessage(content="q"),
        AIMessage(content="", tool_calls=[_CALL, {**_CALL, "id": "c2", "args": {"value": 8}}]),
        ToolMessage(content="7", tool_call_id="c1", name="echo"),
        ToolMessage(content="8", tool_call_id="c2", name="echo"),
    ]
    ev = AgentLoop.get_event_message(MagicMock(), _event("sandbox", messages))
    assert ev.name == "CodeAgent"
    data = json.loads(ev.data)
    assert data["execution_output"] == "echo: 7\necho: 8" and data["summary"] == "Tool calls completed"


def test_codeact_sandbox_output_is_unchanged():
    messages = [
        HumanMessage(content="q"),
        AIMessage(content="```python\nprint(1)\n```"),
        HumanMessage(content="Execution output:\n1"),
    ]
    ev = AgentLoop.get_event_message(MagicMock(), _event("sandbox", messages))
    assert ev.name == "CodeAgent"
    data = json.loads(ev.data)
    assert data["execution_output"] == "1" and data["summary"] == "Code execution completed"


def test_sandbox_step_without_results_is_an_empty_event():
    ev = AgentLoop.get_event_message(MagicMock(), _event("sandbox", [HumanMessage(content="q")]))
    assert ev.name == "" and ev.data == ""


# ── Steps that act on an environment ────────────────────────────────────────

_ON_THE_DESK = {ENVIRONMENT_TOOLS: {"web_click": ("desk", "click"), "web_look": ("desk", "look")}}
_CLICK = {"name": "web_click", "args": {"element": "e3"}, "id": "c1", "type": "tool_call"}


def _loop(run_configurable):
    """What ``get_event_message`` reads of the loop: the configuration every run of its graph carries."""
    return SimpleNamespace(run_configurable=run_configurable)


def _told(run_configurable, node, messages):
    return json.loads(AgentLoop.get_event_message(_loop(run_configurable), _event(node, messages)).data)


def test_a_step_that_acts_on_an_environment_names_it_and_each_action_for_the_chat_page():
    said = 'Done: click on button "Find".'
    asked = [HumanMessage(content="q"), AIMessage(content="", tool_calls=[_CLICK])]
    answered = [*asked, ToolMessage(content=said, tool_call_id="c1", name="web_click")]

    call = _told(_ON_THE_DESK, "call_model", asked)
    reply = _told(_ON_THE_DESK, "sandbox", answered)

    assert call["environment"] == reply["environment"] == "desk"
    assert call["actions"] == [{"action": "click", "args": {"element": "e3"}}]
    assert reply["actions"] == [{"action": "click", "said": said}]
    assert call["code"] == 'web_click({"element": "e3"})', "what the page showed before is all there"
    assert reply["execution_output"] == 'web_click: Done: click on button "Find".'


@pytest.mark.parametrize(
    "calls",
    [
        [_CALL],  # a tool of the agent's own
        [_CLICK, _CALL],  # one of each
        [_CLICK, {**_CLICK, "name": "screen_look", "id": "c2"}],  # two environments
    ],
    ids=["another tool", "one of each", "two environments"],
)
def test_a_step_that_is_not_all_one_environments_names_none(calls):
    on_two = {ENVIRONMENT_TOOLS: {**_ON_THE_DESK[ENVIRONMENT_TOOLS], "screen_look": ("terminal", "look")}}
    asked = [HumanMessage(content="q"), AIMessage(content="", tool_calls=calls)]
    answered = [*asked, *(ToolMessage(content="ok", tool_call_id=c["id"], name=c["name"]) for c in calls)]

    for node, messages in (("call_model", asked), ("sandbox", answered)):
        told = _told(on_two, node, messages)
        assert "environment" not in told and "actions" not in told, node


def test_a_run_that_operates_no_environment_streams_its_steps_as_before():
    asked = [HumanMessage(content="q"), AIMessage(content="", tool_calls=[_CLICK])]
    before = {"code", "execution_output", "steps_summary", "summary", "variables"}

    assert set(_told({}, "call_model", asked)) == before
