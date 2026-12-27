"""The text a person reads when a tool call waits for approval: the policy's message, with the call's own words."""

import pytest

from cuga.backend.cuga_graph.nodes.cuga_agent_core.policy.tool_approval_handler import approval_text

pytestmark = pytest.mark.unit


def test_a_name_in_braces_is_the_value_of_that_argument_of_the_call():
    message = "Transfer {amount} to {account}?"

    text = approval_text(message, [("transfer", {"amount": "40.00", "account": "Dana"})], ["transfer"])

    assert text == "Transfer 40.00 to Dana?"


def test_other_text_in_braces_is_left_as_it_is():
    message = 'Sends {"kind": "note"} with {note} to {nobody}.'

    text = approval_text(message, [("send", {"note": "hello"})], ["send"])

    assert text == 'Sends {"kind": "note"} with hello to {nobody}.'


def test_an_argument_is_found_by_its_whole_name_when_the_name_is_not_a_word():
    # A tool that comes from an OpenAPI file or an MCP server may name an argument like this.
    calls = [("refund", {"customer-id": "C-7", "order.id": 1183})]

    assert approval_text("Refund {order.id} for {customer-id}?", calls, ["refund"]) == "Refund 1183 for C-7?"


def test_a_value_is_put_in_once_and_not_read_again():
    text = approval_text("Run {code}.", [("run", {"code": "{code} and {other}"})], ["run"])

    assert text == "Run {code} and {other}."


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [("other", {"note": "not this one"})],
        [("send", {"note": "one"}), ("send", {"note": "two"})],
    ],
    ids=["no call", "a call to another tool", "two calls the policy names"],
)
def test_without_exactly_one_call_that_the_policy_names_the_message_stays_as_it_is(calls):
    assert approval_text("Sends {note}.", calls, ["send"]) == "Sends {note}."


def test_a_policy_for_every_tool_takes_the_one_call():
    assert approval_text("Sends {note}.", [("send", {"note": "hello"})], ["*"]) == "Sends hello."
