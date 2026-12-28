"""What of a screen nobody but the application is shown.

A profile names it: the value of an element, or whatever a pattern matches. It is taken out of every
screen as the screen leaves the environment, so the model, the journal, the record of earlier screens
and the person who is asked to approve are all shown the same thing.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from cuga.backend.computer_use import (
    Action,
    Element,
    Environment,
    InvalidAction,
    MemoryJournal,
    Profile,
    make_observation,
)
from cuga.backend.computer_use.adapter import ComputerUse
from cuga.backend.computer_use.render import render, what_the_screen_holds
from cuga.backend.computer_use.masks import Masked
from cuga.backend.computer_use.testing import order_desk_profile as desk_data
from cuga.backend.computer_use.testing.order_desk import OrderDesk
from cuga.backend.computer_use.testing.text_screen import PRESS, TYPE, InMemoryTextScreen
from tests.unit.computer_use.test_adapter import SECRETS, Agent, no_sleep

pytestmark = pytest.mark.unit

CARD = r"\b\d{4} \d{4} \d{4} \d{4}\b"


def profile(*masks: Dict[str, Any]) -> Profile:
    return Profile(**{**desk_data.PROFILE, "masks": list(masks)})


def screen(**changes: Any) -> Any:
    given = {
        "version": 7,
        "stable": True,
        "title": "Customer 4111",
        "address": "CUSTOMER",
        "elements": [
            Element(id="e1", role="field", name="Name", value="Dana Levi"),
            Element(id="e2", role="field", name="Card number", value="4111 1111 1111 1111", editable=True),
            Element(id="e3", role="row", name="1182 paid with 4111 1111 1111 1111"),
            Element(id="e4", role="choice", name="Card", options=("4111 1111 1111 1111", "none")),
        ],
        "messages": ["Card 4111 1111 1111 1111 was charged."],
        "body": "Dana Levi\nCard on file: 4111 1111 1111 1111",
        **changes,
    }
    return make_observation(**given)


# ── What a profile may say ───────────────────────────────────────────────────


def test_a_mask_names_an_element_or_a_pattern_and_never_both():
    for wrong, why in (
        ({}, "give exactly one of: element, text"),
        ({"element": {"role": "field"}, "text": CARD}, "give exactly one of: element, text"),
        ({"text": "(unclosed"}, "text is not a valid regular expression"),
        ({"text": "x*"}, "text matches the empty text, and so every place on a screen"),
        ({"element": {"role": "field"}, "what": 1}, "Extra inputs are not permitted"),
    ):
        with pytest.raises(ValidationError, match=why):
            profile(wrong)

    with pytest.raises(ValidationError, match="masks name states that have no signature: customers"):
        profile({"state": "customers", "text": CARD})


def test_a_profile_without_masks_gives_the_screen_back_as_it_is():
    shown = screen()

    assert desk_data.profile().masked(shown) is shown


# ── What is taken out ────────────────────────────────────────────────────────


def test_the_value_of_a_named_element_is_hidden_and_nothing_else_of_it():
    masked = profile({"element": {"role": "field", "name": "Card number"}}).masked(screen())

    card = masked.element("e2")
    assert (card.value, card.name, card.editable, card.id) == ("(hidden)", "Card number", True, "e2")
    assert masked.element("e1").value == "Dana Levi"
    assert masked.messages == ("Card 4111 1111 1111 1111 was charged.",), "an element is not a pattern"

    empty = Element(id="e2", role="field", name="Card number", value="", editable=True)
    still_empty = profile({"element": {"name": "Card number"}}).masked(screen(elements=[empty]))
    assert still_empty.element("e2").value == "", "a field with nothing in it is seen to be empty"


def test_what_a_pattern_matches_is_hidden_wherever_it_stands():
    shown = screen()
    masked = profile({"text": CARD}).masked(shown)

    assert masked.element("e2").value == "(hidden)"
    assert masked.element("e3").name == "1182 paid with (hidden)"
    assert masked.element("e4").options == ("(hidden)", "none")
    assert masked.messages == ("Card (hidden) was charged.",)
    assert masked.body == "Dana Levi\nCard on file: (hidden)"
    assert "4111 1111" not in json.dumps([masked.elements, masked.messages, masked.body], default=str)
    # What the runtime goes by stays: the states are recognised by the title and the address, an action
    # names a version, and two screens that differ are still two screens.
    assert (masked.title, masked.address) == ("Customer 4111", "CUSTOMER")
    assert (masked.version, masked.digest, masked.stable) == (shown.version, shown.digest, True)


def test_a_line_that_changes_by_itself_is_masked_as_the_text_is():
    """Such a line is told a second time, under its own heading. What a mask hides in the text stays hidden
    there, and a person who approves is still not quoted the line."""
    shown = make_observation(
        version=1,
        stable=True,
        title="Order desk: payment",
        address="app://payment",
        elements=[],
        body="Card 4111 1111 1111 1111 was read 3 seconds ago\nThe payment waits",
        changing=["Card 4111 1111 1111 1111 was read 3 seconds ago"],
    )

    masked = profile({"text": CARD}).masked(shown)

    assert masked.changing == ("Card (hidden) was read 3 seconds ago",)
    assert "4111" not in render(masked).text and (masked.version, masked.digest) == (
        shown.version,
        shown.digest,
    )
    assert what_the_screen_holds(masked) == "The screen says: The payment waits."


def test_a_mask_of_one_state_holds_there_and_on_a_screen_that_is_not_recognised():
    """Nobody knows what a screen that is not recognised shows. It is treated as the one that is masked."""
    hides_the_order = Profile(
        name="desk",
        kind="fake",
        signatures=[{"state": "order", "address": "ORDER"}, {"state": "menu", "address": "MENU"}],
        masks=[{"state": "order", "element": {"role": "field", "name": "Customer"}}],
    )

    def customer_at(address: str) -> str:
        customer = Element(id="e1", role="field", name="Customer", value="Dana Levi")
        return hides_the_order.masked(screen(address=address, elements=[customer])).element("e1").value

    assert customer_at("ORDER") == "(hidden)"
    assert customer_at("MENU") == "Dana Levi", "another state that is known"
    assert customer_at("ELSEWHERE") == "(hidden)"


# ── The environment that the runtime is given ────────────────────────────────


class _Shows:
    kind = "fake"
    told = "something of its own"

    def __init__(self) -> None:
        self.acted: List[Action] = []

    def actions(self) -> Any:
        return ()

    async def open(self) -> Any:
        return screen(version=1)

    async def observe(self) -> Any:
        return screen(version=2)

    async def act(self, action: Action, *, expected_version: int) -> Any:
        self.acted.append(action)
        return screen(version=expected_version + 1)

    async def wait(self, *, timeout: float) -> Any:
        return screen(version=4)

    async def close(self) -> None:
        self.told = "closed"


async def test_every_screen_leaves_a_masked_environment_with_the_masks_applied():
    inner = _Shows()
    masked = Masked(inner, profile({"text": CARD}))

    shown = [
        await masked.open(),
        await masked.observe(),
        await masked.act(Action(name="press", args={"key": "enter"}), expected_version=2),
        await masked.wait(timeout=1.0),
    ]

    assert [one.version for one in shown] == [1, 2, 3, 4]
    assert all(one.body.endswith("Card on file: (hidden)") for one in shown)
    assert isinstance(masked, Environment) and masked.kind == "fake" and masked.actions() == ()
    assert inner.acted == [Action(name="press", args={"key": "enter"})], (
        "an action reaches it as it was given"
    )
    assert masked.told == "something of its own", "what else an environment has is still reached"
    await masked.close()
    assert inner.told == "closed"


class _Refuses(_Shows):
    """Refuses every action, and says why in the words of its own screen, as a real environment does."""

    def actions(self) -> Any:
        return (TYPE, PRESS)

    async def act(self, action: Action, *, expected_version: int) -> Any:
        raise InvalidAction("row '1182 paid with 4111 1111 1111 1111' cannot be typed into")


async def test_a_refusal_in_the_words_of_the_screen_leaves_a_masked_environment_masked():
    masked = Masked(_Refuses(), profile({"text": CARD}))

    with pytest.raises(InvalidAction) as refused:
        await masked.act(Action(name="type", args={"element": "e3", "text": "x"}), expected_version=1)

    assert str(refused.value) == "row '1182 paid with (hidden)' cannot be typed into"


async def test_a_refused_action_tells_the_model_and_the_journal_nothing_that_a_mask_hides():
    journal = MemoryJournal()
    use = ComputerUse(
        environment=_Refuses, profile=profile({"text": CARD}), journal=journal, settle_timeout=0.1
    )
    await use.attach(Agent())
    tools = {tool.name: tool for tool in use.tools()}
    await tools["screen_look"].coroutine()

    said = await tools["screen_type"].coroutine(element="e2", text="anything")

    entries = [entry.data for run in journal._entries.values() for entry in run]  # noqa: SLF001
    on_record = json.dumps([entries, list(journal._records.values())], default=str)  # noqa: SLF001
    assert said == "Not done: row '1182 paid with (hidden)' cannot be typed into."
    assert "4111 1111 1111 1111" not in on_record and "(hidden)" in on_record
    await use.aclose()


# ── Through the adapter: the model, the journal and the person who approves ──


class _Bench:
    def __init__(self, *masks: Dict[str, Any]) -> None:
        self.app = OrderDesk()
        self.journal = MemoryJournal()
        self.use = ComputerUse(
            environment=lambda: InMemoryTextScreen(
                self.app, credentials=SECRETS.__getitem__, settle_timeout=0.2, poll=0.05, sleep=no_sleep
            ),
            profile=profile(*masks),
            procedures=[
                desk_data.procedure(desk_data.CANCEL_ORDER),
                desk_data.procedure(desk_data.ORDER_STATUS),
            ],
            journal=self.journal,
            settle_timeout=0.1,
        )
        self.agent = Agent()
        self.tools = {tool.name: tool for tool in self.use.tools()}

    def screen(self) -> str:
        return self.use.hooks().before_llm_call(self.agent.hooks.thread_id).ephemeral_user_message

    def everything_on_record(self) -> str:
        entries = [entry for run in self.journal._entries.values() for entry in run]  # noqa: SLF001
        records = list(self.journal._records.values())  # noqa: SLF001
        return json.dumps([[entry.data for entry in entries], records], default=str)


async def test_the_model_the_journal_and_the_one_who_approves_are_shown_the_masked_screen():
    bench = _Bench({"text": "Dana Levi"}, {"state": "order", "element": {"role": "field", "name": "Total"}})
    await bench.use.attach(bench.agent)

    asked = await bench.tools["screen_run_cancel_order"].coroutine(order="1182", reason="the customer asked")

    assert "The screen says: Cancel order 1182 for (hidden)?" in asked, "what the user is asked to approve"
    assert "Cancel order 1182 for (hidden)?" in bench.screen(), "what the model is shown"
    told = asked + bench.screen() + bench.everything_on_record()
    assert "Dana Levi" not in told and "(hidden)" in told
    assert json.dumps(bench.use.audit("conversation-1"), default=str).count("Dana Levi") == 0
    await bench.use.aclose()


async def test_a_value_that_a_procedure_reads_from_a_masked_element_is_hidden_too():
    bench = _Bench({"state": "order", "element": {"role": "field", "name": "Total"}})
    await bench.use.attach(bench.agent)

    done = await bench.tools["screen_run_order_status"].coroutine(order="1183")

    assert done == "Done: order-status, 5 actions by code. Values: status=open, total=(hidden). State: menu."
    await bench.use.aclose()


async def test_a_deployments_own_record_of_the_screens_is_given_them_masked(tmp_path, monkeypatch):
    """``from_folder(wrap=...)`` passes every environment through a function of the deployment."""
    from cuga.backend.computer_use import kinds

    app, seen = OrderDesk(), []

    class Recording:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        async def open(self) -> Any:
            seen.append(await self._inner.open())
            return seen[-1]

        async def act(self, action: Action, *, expected_version: int) -> Any:
            seen.append(await self._inner.act(action, expected_version=expected_version))
            return seen[-1]

    kinds.register(
        "text_screen",
        lambda settings, credentials=None: kinds.Source(
            make=lambda: InMemoryTextScreen(
                app, credentials=SECRETS.__getitem__, settle_timeout=0.2, sleep=no_sleep
            )
        ),
    )
    folder = tmp_path / ".cuga" / "environments" / "order-desk"
    (folder / "procedures").mkdir(parents=True)
    (folder / "site.yaml").write_text("kind: text_screen\nsettle_seconds: 0.1\n")
    described = {key: desk_data.PROFILE[key] for key in ("signatures", "effects")}
    (folder / "profile.yaml").write_text(json.dumps({**described, "masks": [{"text": r"Signed on as \w+"}]}))
    (folder / "procedures" / "order-status.yaml").write_text(json.dumps(desk_data.ORDER_STATUS))
    try:
        use = ComputerUse.from_folder("order-desk", root=tmp_path, wrap=Recording)
        await use.attach(Agent())
        tools = {tool.name: tool for tool in use.tools()}
        looked = await tools["screen_look"].coroutine()
        await use.aclose()
    finally:
        kinds._registered.pop("text_screen", None)  # noqa: SLF001 - what this test registered

    assert looked.startswith("Shown. State: menu. Messages: (hidden).")
    assert [one.messages for one in seen] == [("(hidden)",)], (
        "the deployment's record holds what the model saw"
    )
