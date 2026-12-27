"""The text a person reads when a tool call waits for approval: the policy's message, with the call's own words."""

import pytest
from langchain_core.messages import AIMessage

from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.tool_approval_handler import approval_text

pytestmark = pytest.mark.unit


def called(*calls: tuple) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": f"c{i}"} for i, (name, args) in enumerate(calls)],
    )


def test_a_name_in_braces_is_the_value_of_that_argument_of_the_call():
    message = "Transfer {amount} to {account}?"

    text = approval_text(message, called(("transfer", {"amount": "40.00", "account": "Dana"})), ["transfer"])

    assert text == "Transfer 40.00 to Dana?"


def test_other_text_in_braces_is_left_as_it_is():
    message = 'Sends {"kind": "note"} with {note} to {nobody}.'

    text = approval_text(message, called(("send", {"note": "hello"})), ["send"])

    assert text == 'Sends {"kind": "note"} with hello to {nobody}.'


def test_a_value_is_put_in_once_and_not_read_again():
    text = approval_text("Run {code}.", called(("run", {"code": "{code} and {other}"})), ["run"])

    assert text == "Run {code} and {other}."


@pytest.mark.parametrize(
    "message, tools",
    [
        (None, ["send"]),
        (called(("other", {"note": "not this one"})), ["send"]),
        (called(("send", {"note": "one"}), ("send", {"note": "two"})), ["send"]),
    ],
    ids=["no call", "a call to another tool", "two calls the policy names"],
)
def test_without_exactly_one_call_that_the_policy_names_the_message_stays_as_it_is(message, tools):
    assert approval_text("Sends {note}.", message, tools) == "Sends {note}."


def test_a_policy_for_every_tool_takes_the_one_call():
    assert approval_text("Sends {note}.", called(("send", {"note": "hello"})), ["*"]) == "Sends hello."


def test_a_call_under_an_alias_is_the_call_of_the_real_tool_that_the_policy_names():
    reply = called(("send_note_1a2b3c4d", {"note": "hello"}))
    real = {"send_note_1a2b3c4d": "send.note"}

    # Without the real name the alias is no tool that the policy names.
    assert approval_text("Sends {note}.", reply, ["send.note"]) == "Sends {note}."
    assert approval_text("Sends {note}.", reply, ["send.note"], real.get) == "Sends hello."


def test_a_name_that_cannot_be_resolved_stays_the_name_that_was_issued():
    def two_tools(_issued):
        raise RuntimeError("the alias could mean two tools")

    reply = called(("send", {"note": "hello"}))

    assert approval_text("Sends {note}.", reply, ["send"], two_tools) == "Sends hello."
    assert approval_text("Sends {note}.", reply, ["other"], two_tools) == "Sends {note}."
