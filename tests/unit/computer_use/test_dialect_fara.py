"""The words of Fara: what such a model is sent, and how its answer is read.

The system message is the one the model was trained with. It is held here by its digest: a change of
one character of it is a change of what a real model does, and no test with a stand-in would show it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, List

import pytest

from cuga.backend.computer_use import dialect
from cuga.backend.computer_use.dialect import (
    ASK,
    BACK,
    CLICK,
    DONE,
    KEPT,
    KEYS,
    OTHER,
    READ,
    SCROLL,
    TYPE,
    WAIT,
    Said,
    Shown,
    Unreadable,
)
from cuga.backend.computer_use.dialect_fara import MEASURE, NEXT, Fara
from cuga.backend.computer_use.testing.picture_stand_in import said

pytestmark = pytest.mark.unit
PNG = b"\x89PNG\r\n\x1a\n a picture"


def words(message: Any) -> str:
    return "".join(part.get("text", "") for part in message["content"])


def images(message: Any) -> int:
    return sum(part["type"] == "image_url" for part in message["content"])


# ── What the model is sent ───────────────────────────────────────────────────


def test_the_system_message_is_the_one_the_model_was_trained_with():
    system = Fara().system()

    assert hashlib.sha256(system.encode("utf-8")).hexdigest() == (
        "74c9b10b72cc7aba1ff989cdf7bd039abddedc926d34216151426b1de1497751"  # pragma: allowlist secret
    ), "as its makers' own loop builds it, read on 2026-12-24"
    assert system.startswith("You are Fara, a computer use agent (CUA) specialized for web browsers.")
    assert f"* The screen's resolution is {MEASURE}x{MEASURE}." in system
    tool = json.loads(system.split("<tools>\n")[1].split("\n</tools>")[0])
    assert tool["function"]["name"] == "computer_use"
    assert tool["function"]["parameters"]["properties"]["action"]["enum"][:3] == ["key", "type", "mouse_move"]


def test_another_edition_of_the_model_is_told_who_it_is_in_its_own_words():
    system = Fara(identity="You are another edition.").system()

    assert system.startswith("You are another edition.\n\nA critical point is a situation")


def test_the_task_comes_with_the_first_picture_and_each_next_picture_with_its_own_words():
    moments = [
        Shown(said="Cancel order 1182.", image=PNG, address="https://desk.example/menu"),
        Said(
            'I click it.\n<tool_call>\n{"name": "computer_use", "arguments": {"action": "wait"}}\n</tool_call>'
        ),
        Shown(image=PNG, address="https://desk.example/find?order=1182&from=menu"),
        Said("Next."),
        Shown(
            note="Nothing that can be acted on is at that point.",
            image=PNG,
            address="https://desk.example/find",
        ),
        Said("Then."),
        Shown(
            said="Yes, go on.",
            note="The last action was not taken.",
            image=PNG,
            address="https://desk.example/x",
        ),
    ]

    sent = Fara().request(moments)

    assert [message["role"] for message in sent] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    assert words(sent[1]) == "Cancel order 1182.", "the task, and no address before it"
    assert sent[2]["content"] == moments[1].text, "what it said, as it said it"
    assert words(sent[3]) == f"Current URL: https://desk.example/find\n{NEXT}", (
        "an address without what it asks"
    )
    assert words(sent[5]) == (
        f"Current URL: https://desk.example/find\nNothing that can be acted on is at that point.\n{NEXT}"
    )
    assert (
        words(sent[7]) == "Current URL: https://desk.example/x\nThe last action was not taken.\nYes, go on."
    )
    assert [images(m) for m in sent if m["role"] == "user"] == [0, 1, 1, 1], "the three newest"
    assert sent[3]["content"][0] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,iVBORw0KGgogYSBwaWN0dXJl"},
    }, "the picture stands before its words"


def test_a_moment_without_a_picture_is_sent_as_words_and_a_long_note_is_cut():
    long = "The screen says: " + "x" * 3000
    moments: List[Any] = [Shown(said="A task.", image=PNG), Said("."), Shown(note=long, address="app://one")]

    sent = Fara().request(moments)

    assert images(sent[3]) == 0
    told = words(sent[3])
    assert told.startswith("Current URL: app://one\nThe screen says: xxx") and told.endswith(f"xxx\n{NEXT}")
    assert "characters left out] ..." in told and len(told) < 1200


def test_a_note_that_is_cut_is_no_longer_than_its_limit_with_the_line_that_says_what_was_left_out():
    long = "a" * 1000 + "b" * 1000
    moments: List[Any] = [Shown(said="A task.", image=PNG), Said("."), Shown(note=long)]

    told = words(Fara().request(moments)[3]).removesuffix(f"\n{NEXT}")

    assert len(told) == Fara.note_limit == 1000, "the limit is of what the model is told, not of what is kept"
    assert told.startswith("aaa") and told.endswith("bbb")
    assert "a\n... [1036 characters left out] ...\nb" in told
    assert len(dialect.cut("x" * 1001, 1000)) <= 1000, "a text was longer after it was cut than before"
    assert dialect.cut("abcdef", 1) == "a", "with no room to say what was left out, the beginning alone"
    assert dialect.cut("abcdef", 6) == "abcdef" and dialect.cut("abcdef", 0) == "abcdef"


def test_a_long_address_is_cut():
    moments = [
        Shown(said="A task.", image=PNG),
        Said("."),
        Shown(image=PNG, address="https://d.example/" + "a" * 200),
    ]

    assert (
        words(Fara().request(moments)[3]).splitlines()[0]
        == "Current URL: https://d.example/" + "a" * 82 + " ..."
    )


# ── How its answer is read ───────────────────────────────────────────────────


def read(text: str, size: Any = (1280, 720)) -> Any:
    return Fara().read(text, size)


def test_a_position_is_given_in_the_models_own_measure_and_comes_out_in_the_pixels_of_the_picture():
    chosen = read(said("I click the button.", action="left_click", coordinate=[500, 250]))

    assert (chosen.kind, chosen.x, chosen.y, chosen.selects) == (CLICK, 640.0, 180.0, False)
    assert read(said("", action="left_click", coordinate=[1000, 1000]), (400, 300)).x == 400
    twice = read(said("", action="triple_click", coordinate=[0, 0]))
    assert (twice.kind, twice.selects, twice.name) == (CLICK, True, "triple_click")


@pytest.mark.parametrize(
    "given, kind, holds",
    [
        ({"action": "type", "text": "1182"}, TYPE, {"text": "1182"}),
        ({"action": "type", "text": 7}, TYPE, {"text": "7"}),
        ({"action": "key", "keys": ["Enter"]}, KEYS, {"keys": ("enter",)}),
        ({"action": "key", "keys": ["PageDown"]}, KEYS, {"keys": ("page_down",)}),
        ({"action": "key", "keys": "Esc"}, KEYS, {"keys": ("escape",)}),
        ({"action": "key", "keys": ["Control", "a"]}, KEYS, {"keys": ("control", "a")}),
        ({"action": "scroll", "pixels": -300}, SCROLL, {"amount": 300.0}),
        ({"action": "scroll", "pixels": 120}, SCROLL, {"amount": -120.0}),
        ({"action": "history_back"}, BACK, {}),
        ({"action": "wait", "time": 2}, WAIT, {"amount": 2.0}),
        ({"action": "wait"}, WAIT, {"amount": 3.0}),
        (
            {"action": "terminate", "answer": "Order 1182 is cancelled."},
            DONE,
            {"text": "Order 1182 is cancelled."},
        ),
        ({"action": "ask_user_question", "question": "Which order?"}, ASK, {"text": "Which order?"}),
        (
            {"action": "pause_and_memorize_fact", "fact": "the total is 129.00"},
            KEPT,
            {"text": "the total is 129.00"},
        ),
        (
            {"action": "read_page_answer_question", "question": "What is the total?"},
            READ,
            {"text": "What is the total?"},
        ),
    ],
)
def test_each_action_of_the_model_is_one_action_in_no_models_words(given, kind, holds):
    chosen = read(said("A thought.", **given))

    assert chosen.kind == kind and chosen.name == given["action"]
    for name, value in holds.items():
        assert getattr(chosen, name) == value


def test_an_end_without_an_answer_is_what_the_model_thought():
    assert read(said("The order is cancelled.", action="terminate")).text == "The order is cancelled."


@pytest.mark.parametrize(
    "name, told",
    [
        ("visit_url", "starts at its own address"),
        ("web_search", "searches nothing else"),
        ("mouse_move", "A click on the heading of a menu shows what is under it"),
        ("left_click_drag", "nothing can be dragged here"),
        ("right_click", "Click with the left one"),
        ("hscroll", "not scrolled sideways"),
        ("open_the_pod_bay_doors", "there is no such action"),
    ],
)
def test_an_action_that_no_environment_has_is_read_with_what_to_do_in_its_place(name, told):
    chosen = read(said("", action=name, coordinate=[1, 2], url="https://elsewhere.example"))

    assert chosen.kind == OTHER and chosen.name == name and told in chosen.text


def test_an_answer_is_read_as_its_makers_loop_reads_it():
    loose = "I click.\n<tool_call>\n{'name': 'computer_use', 'arguments': {'action': 'left_click', 'coordinate': [10, 20]}}\n</tool_call>"
    cut_off = 'I type.\n<tool_call>\n{"name": "computer_use", "arguments": {"action": "type", "text": "a}b"}}'

    assert read(loose).kind == CLICK, "not quite JSON: read as the model's own loop reads it"
    assert read(cut_off).text == "a}b", "the tag that ends it may be missing"


@pytest.mark.parametrize(
    "text, why",
    [
        ("I think I should click the button.", "it holds no action between <tool_call> and </tool_call>"),
        ("<tool_call>\n{not json at all}\n</tool_call>", "is not JSON"),
        ('<tool_call>\n{"name": "computer_use"}\n</tool_call>', '"arguments": {"action": ...}'),
        (
            '<tool_call>\n{"name": "computer_use", "arguments": {"action": 3}}\n</tool_call>',
            '{"action": ...}',
        ),
        (said("", action="left_click"), "left_click needs coordinate: [x, y]"),
        (said("", action="left_click", coordinate=[1]), "left_click needs coordinate: [x, y]"),
        (said("", action="left_click", coordinate=["a", "b"]), "left_click needs coordinate: [x, y]"),
        (said("", action="left_click", coordinate=[1200, 5]), "a coordinate is between 0 and 1000"),
        (said("", action="type"), "type needs text"),
        (said("", action="key"), "key needs keys"),
        (said("", action="scroll", pixels="far"), "scroll needs pixels"),
    ],
)
def test_what_is_not_one_action_cannot_be_read_and_says_why(text, why):
    with pytest.raises(Unreadable, match=why.replace("[", r"\[").replace("{", r"\{").replace(".", r"\.")):
        read(text)


def test_what_the_model_reasoned_to_itself_is_no_part_of_its_thought_and_is_not_sent_back():
    """A model service may leave the model's reasoning in its answer, up to ``</think>``. The model's own
    template leaves it out of the earlier answers that are sent again, and so does this."""
    answer = (
        "The task is to cancel an order. <I> see a link for it. So the next step is a click.\n</think>\n\n"
        + said("I click the link.", action="left_click", coordinate=[100, 200])
    )

    chosen = read(answer)
    sent = Fara().request([Shown(said="A task.", image=PNG), Said(answer), Shown(image=PNG)])

    assert (chosen.kind, chosen.said) == (CLICK, "I click the link.")
    assert sent[2]["content"] == said("I click the link.", action="left_click", coordinate=[100, 200])
    assert read(said("Only a thought.", action="history_back")).said == "Only a thought."
    ended = "Reasoning.\n</think>\n\nThe order is cancelled.\n" + said("", action="terminate").lstrip("\n")
    assert read(ended).text == "The order is cancelled.", (
        "an end without an answer is the thought, not the reasoning"
    )


def test_an_action_that_the_model_only_weighed_while_it_reasoned_is_not_the_one_it_chose():
    """What stands before ``</think>`` is not sent back as the model's answer. An action that was taken from
    it would be one that the model's own answer does not hold."""
    weighed = said("I could click the first field.", action="left_click", coordinate=[100, 200])
    reasoning = f"<think>\n{weighed}\nNo: the order has to be found first.\n</think>\n\n"

    chosen = read(reasoning + said("I type the number.", action="type", text="1182"))

    assert (chosen.kind, chosen.text, chosen.said) == (TYPE, "1182", "I type the number.")
    with pytest.raises(Unreadable, match="it holds no action between <tool_call> and </tool_call>"):
        read(reasoning + "Which field do you mean?")


# ── A dialect by its name ────────────────────────────────────────────────────


def test_a_dialect_is_found_by_its_name_or_is_the_object_that_was_given():
    own = Fara()

    assert dialect.of(None) is None and dialect.of(False) is None, "off, as it is when nothing is said"
    assert isinstance(dialect.of("fara"), Fara) and dialect.of(own) is own
    assert "fara" in dialect.known()
    with pytest.raises(
        dialect.UnknownDialect, match="there is no picture model named 'clippy'. Known: .*fara"
    ):
        dialect.of("clippy")
    with pytest.raises(ValueError, match="is the name of a dialect, such as fara"):
        dialect.of(3)


def test_code_adds_a_dialect_of_its_own(monkeypatch):
    monkeypatch.setattr(dialect, "_registered", {})
    dialect.register("ours", lambda: Fara(identity="You are ours."))

    assert "ours" in dialect.known() and dialect.of("ours").system().startswith("You are ours.")
