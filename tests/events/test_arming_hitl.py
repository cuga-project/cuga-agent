"""HITL arming — nothing is armed until the human approves the exact prompt.

Covers the whole dialogue over the real HTTP surface: propose → (clarify) → CONFIRM →
yes / edit / cancel, plus the two properties that make it trustworthy — the parked dialogue is
DURABLE (survives a process restart) and an unclear reply never counts as approval.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cuga.backend.events.agent_store import AgentStore
from cuga.backend.events.app import register_events_routes
from cuga.backend.events.arming import (
    ARMED,
    CANCELLED,
    CONFIRM,
    NEEDS_INPUT,
    compose_prompt,
    read_reply,
    validate,
)
from cuga.backend.events.concierge import Concierge
from cuga.backend.events.principal import DEFAULT as DEFAULT_PRINCIPAL
from cuga.backend.events.runtime import AgentSpec, AgentStoreRuntime, StubRuntime
from cuga.backend.events.subscriptions import SubscriptionStore


def _client(db=":memory:", stub=False):
    """stub=True swaps in the deterministic runtime — used by the tests that send PLAIN CHAT,
    which would otherwise build the real CUGA worker graph (slow, needs a live model).

    The agent MUST be registered under ``Principal.agent_scope`` (``<tenant>/<instance>``), which is
    where the concierge's NOW fast-path looks it up — not under a bare ``"default"``. Registering it
    anywhere else makes the fast-path miss, and the concierge then *silently falls back to the real
    LLM*: locally that quietly succeeds on the developer's key, so the stub looks like it works while
    every plain-chat test is making a live model call. In CI, with no valid key, the same fallback
    returns 401 and the test fails — which is how this was found. Derived from the code rather than
    hardcoded so the two can't drift apart again.
    """
    rt = StubRuntime() if stub else AgentStoreRuntime(agent_store=AgentStore(":memory:"))
    rt.upsert_agent(AgentSpec(name="cuga", prompt="c", integrations=[]), scope=DEFAULT_PRINCIPAL.agent_scope)
    store = SubscriptionStore(db)
    cg = Concierge(rt, store=store, engine=None)
    app = FastAPI()
    register_events_routes(app, runtime=rt, store=store, concierge=cg, engine=None, gateway_token="")
    return TestClient(app), store


def _say(c, text, thread="web:local"):
    r = c.post("/api/concierge", json={"text": text, "thread_id": thread})
    assert r.status_code == 200, r.text
    return r.json()


# ── the pure state machine ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text,action",
    [
        ("yes", "yes"),
        ("Yes.", "yes"),
        ("ok", "yes"),
        ("arm it", "yes"),
        ("lgtm", "yes"),
        ("cancel", "cancel"),
        ("no", "cancel"),
        ("/cancel", "cancel"),
        ("never mind", "cancel"),
        ("change the prompt to fetch IBM", "edit"),
        ("edit schedule: every 9 minutes", "edit"),
        ("every 10 minutes", "edit"),
        ("what's the weather?", "unclear"),
        ("", "unclear"),
    ],
)
def test_read_reply(text, action):
    assert read_reply(text)[0] == action


def test_read_reply_extracts_the_edited_field_and_value():
    action, field, value = read_reply("change the prompt to Fetch the IBM share price")
    assert (action, field) == ("edit", "prompt")
    assert value == "Fetch the IBM share price"


def test_read_reply_hands_back_the_new_prompt_VERBATIM():
    """The edited value becomes the flow's fire-time prompt, so it must survive byte-for-byte.

    read_reply matches against a single-space normal form (what _EDIT_RX is written against). When
    that normalisation was applied to the value as well, a pasted multi-line instruction came back
    flattened onto one line — the user approved a card showing one prompt and the flow stored a
    different one. Match on the normal form, cut from the original.
    """
    action, field, value = read_reply("change the prompt to: summarise the PR\n- risk\n- reviewers")
    assert (action, field) == ("edit", "prompt")
    # The separator colon is syntax, not prompt text — it must not reach the stored prompt. What
    # follows it, newlines and all, must survive byte-for-byte.
    assert value == "summarise the PR\n- risk\n- reviewers"

    _, _, v2 = read_reply("set prompt to Check jira.\n\nThen post a table to slack.")
    assert v2 == "Check jira.\n\nThen post a table to slack."


def test_compose_prompt_strips_cadence_and_delivery_scaffolding():
    """The fire-time prompt is the TASK; when and where-to-send are the subscription's job."""
    out = compose_prompt("every 5 minutes send me the IBM stock price", "cron")
    assert "every 5 minutes" not in out.lower()
    assert "ibm stock price" in out.lower()
    assert out.endswith(".")


def test_compose_prompt_never_returns_empty():
    assert compose_prompt("every 5 minutes", "cron").strip()


def test_validate_asks_for_a_missing_cadence_instead_of_defaulting():
    q, field = validate({"kind": "cron", "utterance": "tell me a fun fact"})
    assert field == "schedule" and "how often" in q.lower()
    assert validate({"kind": "cron", "utterance": "every 5 minutes tell me a fun fact"}) == ("", "")


# ── the dialogue, over HTTP ────────────────────────────────────────────────────────────────────
def test_confirm_then_yes_arms(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    out = _say(c, "/automate every 5 minutes send IBM stock price")
    assert out["state"] == CONFIRM
    assert store.list() == []
    # the card shows the exact prompt the agent will be handed
    assert "IBM" in out["summary"]["prompt"]
    assert "every 5 minute" in out["summary"]["trigger"]
    assert _say(c, "yes")["state"] == ARMED
    assert len(store.list()) == 1


def test_cancel_arms_nothing(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client(stub=True)  # this one also sends plain chat at the end
    assert _say(c, "/automate every 5 minutes send IBM stock price")["state"] == CONFIRM
    assert _say(c, "cancel")["state"] == CANCELLED
    assert store.list() == []
    # and the thread is released — a later chat message is no longer part of an arming dialogue
    assert _say(c, "hello there").get("state") in (None, "")


def test_edit_prompt_then_arm_uses_the_edited_prompt(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    _say(c, "/automate every 5 minutes send IBM stock price")
    out = _say(c, "change the prompt to Report the IBM share price in USD")
    assert out["state"] == CONFIRM
    assert out["summary"]["prompt"] == "Report the IBM share price in USD"
    assert store.list() == [], "an edit must not arm"
    assert _say(c, "yes")["state"] == ARMED
    assert "USD" in (store.list()[0].prompt or "")


def test_missing_cadence_is_asked_not_defaulted(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    out = _say(c, "/schedule send me the IBM stock price")
    assert out["state"] == NEEDS_INPUT and "how often" in out["question"].lower()
    assert store.list() == []
    out2 = _say(c, "every 5 minutes")
    assert out2["state"] == CONFIRM and "every 5 minute" in out2["summary"]["trigger"]
    assert _say(c, "yes")["state"] == ARMED


def test_an_unclear_reply_is_not_approval(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    _say(c, "/automate every 5 minutes send IBM stock price")
    out = _say(c, "hmm what does that even mean")
    assert out["state"] == CONFIRM, "an ambiguous reply must re-ask, never arm"
    assert store.list() == []


def test_two_threads_arm_independently(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    _say(c, "/automate every 5 minutes send IBM stock price", thread="gw:slack:C1")
    _say(c, "/automate every 9 minutes send TSLA stock price", thread="gw:slack:C2")
    assert _say(c, "cancel", thread="gw:slack:C1")["state"] == CANCELLED
    assert _say(c, "yes", thread="gw:slack:C2")["state"] == ARMED
    assert len(store.list()) == 1


def test_parked_dialogue_survives_a_restart(tmp_path, monkeypatch):
    """The dialogue lives in the events DB, not process memory: a redeploy mid-arm used to drop
    it silently, so the user's next 'yes' fell through to chat."""
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    db = str(tmp_path / "events.db")
    c1, _ = _client(db)
    assert _say(c1, "/automate every 5 minutes send IBM stock price")["state"] == CONFIRM
    c2, store2 = _client(db)  # a brand-new process against the same store
    assert _say(c2, "yes")["state"] == ARMED
    assert len(store2.list()) == 1


def test_cancel_with_nothing_in_flight_is_a_no_op():
    c, store = _client()
    out = _say(c, "/cancel")
    assert out["state"] == CANCELLED and store.list() == []


def test_plain_chat_never_enters_the_arming_dialogue():
    c, store = _client(stub=True)
    assert _say(c, "what is the capital of Japan?").get("state") in (None, "")
    assert store.list() == []


def test_the_stub_actually_answers_plain_chat_without_any_model(caplog):
    """The suite's own offline guarantee, asserted instead of assumed.

    ``stub=True`` exists so plain chat never builds the real worker graph. But the stub is only
    consulted if the agent is registered where the concierge looks (``Principal.agent_scope``); when
    it wasn't, the concierge logged 'NOW fast-path failed … falling back to the LLM path' and made a
    **live model call**. On a developer machine that succeeds against the .env key and the test still
    passes — so the regression is invisible locally and only fails in CI. Assert on the log line, so
    a future scope change breaks this test rather than quietly restoring the network call.
    """
    import logging

    c, _ = _client(stub=True)
    with caplog.at_level(logging.WARNING, logger="cuga.events.concierge"):
        assert _say(c, "what is the capital of Japan?").get("state") in (None, "")
    assert "fast-path failed" not in caplog.text, (
        "plain chat fell back to the real LLM — the stub agent is registered under the wrong scope"
    )


# ── channels: the SAME dialogue over /invoke ───────────────────────────────────────────────────
def _channel_say(c, text, thread="gw:slack:C42#170.1"):
    """What a channel adapter posts after its @mention gate has stripped the mention."""
    r = c.post(
        "/invoke",
        json={
            "text": text,
            "agent": "concierge",
            "deliver": False,
            "source": {"type": "channel", "name": "slack", "thread_id": thread, "user": "U1"},
            "event": {"kind": "message", "payload": {}},
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_channel_arming_dialogue_matches_the_web_one(monkeypatch):
    """A Slack/Discord @mention arrives with the mention already stripped, so the SAME slash +
    CONFIRM dialogue applies — no separate channel code path."""
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    out = _channel_say(c, "/automate every 5 minutes send IBM stock price")
    assert out["state"] == CONFIRM and store.list() == []
    assert _channel_say(c, "yes")["state"] == ARMED
    assert len(store.list()) == 1


def test_channel_arm_records_the_originating_conversation(monkeypatch):
    """Fires must come back to the thread the human armed from — the sink is the origin thread."""
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    out = _channel_say(c, "/automate every 5 minutes send IBM stock price")
    assert "slack" in out["summary"]["delivery"]
    _channel_say(c, "yes")
    assert "gw:slack:C42" in (store.list()[0].thread_id or "")


def _door_pattern():
    """CUGA's door predicate (`slash_verb`), lifted from source rather than imported.

    Importing cuga.backend.server.main pulls the whole CUGA server in — module-level side effects
    that leak into every other test in this session (17 unrelated failures when it was imported
    here). The events suite must stay light, so the definition is extracted and exec'd on its own.

    It used to be a regex literal we could pull out with a `re.search`. It is now a function
    (`slash_verb`), because a quantifier over unbounded chat text is a ReDoS surface CodeQL flags —
    so lift the function and its one constant via AST instead. Returns an object with `.match()` so
    the tests below read the same either way.
    """
    import ast
    import pathlib

    src = (
        pathlib.Path(__file__).resolve().parents[2]
        / "src"
        / "cuga"
        / "backend"
        / "server"
        / "events_bridge.py"
    ).read_text()
    tree = ast.parse(src)
    wanted = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name == "slash_verb")
        or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "SLASH_VERB_NAMES" for t in n.targets))
    ]
    assert len(wanted) == 2, "events_bridge.py no longer defines SLASH_VERB_NAMES + slash_verb"
    ns: dict = {}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "<door>", "exec"), ns)

    class _Door:
        @staticmethod
        def match(text):  # truthy/falsy like the old re.match, so the assertions are unchanged
            return ns["slash_verb"](text)

    return _Door


def test_the_door_and_the_concierge_agree_on_what_a_slash_command_is():
    """THE GATE LEAK. CUGA's door decides "is this arming?" and the concierge decides "which arming
    verb is it?". If the door is MORE permissive than the parser, the extra utterances are forwarded
    here, missed by _slash_parse, and handled by the NL path — which ARMS DIRECTLY, with no
    confirmation card. Observed on Code Engine: "a subscription was armed BEFORE the human
    confirmed — the gate leaked", after the door learned to tolerate a leading @mention and this
    parser had not.

    They must recognise exactly the same shapes. This test fails if either side drifts."""
    from cuga.backend.events.concierge import _slash_parse

    _SLASH_VERBS = _door_pattern()

    forwarded_by_the_door = [
        "/automate every 5 mins check ibm",
        "  /schedule daily briefing",
        "<@U0BFR0NS7ME> /automate every minute send me the price of bitcoin",
        "<@U1> <@U2> /poll watch the repo",
        "/watch box for new files",
        "/push github",
    ]
    for text in forwarded_by_the_door:
        assert _SLASH_VERBS.match(text), f"door should forward: {text!r}"
        assert _slash_parse(text) is not None, (
            f"door forwards {text!r} but _slash_parse misses it → the NL path arms it with no "
            f"confirmation. The gate leaks."
        )

    # and neither side may claim ordinary chat
    for text in ("what is /automate?", "hello", "tell me about /cron jobs"):
        assert not _SLASH_VERBS.match(text), text
        assert _slash_parse(text) is None, text


def test_cancel_is_the_doors_verb_only():
    """/cancel is handled by the arming GATE (it drops a parked draft), not by _slash_parse — so
    the door must forward it even though the parser returns None. Documented so the lockstep test
    above is not 'fixed' by adding /cancel to the parser."""
    from cuga.backend.events.concierge import _slash_parse

    _SLASH_VERBS = _door_pattern()
    assert _SLASH_VERBS.match("/cancel")
    assert _slash_parse("/cancel") is None


def test_a_bounded_run_keeps_its_bound_through_the_yes(monkeypatch):
    """"…for 5 minutes" is read from the raw utterance. By the time the human approves, the
    current message is "yes" — the bound used to be read from that, dropped, and a reminder meant
    to run for 5 minutes posted every 2 minutes forever (caught live on Code Engine)."""
    import time

    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    c, store = _client()
    assert _say(c, "/automate every 2 minutes for 5 minutes remind the team")["state"] == CONFIRM
    assert _say(c, "yes")["state"] == ARMED
    (sub,) = store.list()
    assert sub.expires_at and 0 < sub.expires_at - time.time() <= 300


def test_compose_prompt_strips_the_run_bound_too():
    # the bound lives on the subscription (expires_at); in the instruction it confused the agent
    p = compose_prompt("every 2 minutes for 6 minutes remind the reports to add their highlights", "cron")
    assert p == "Remind the reports to add their highlights."


def test_compose_prompt_keeps_words_that_end_in_a_n_or_d():
    # str.strip(" ,.;:-—and") used to eat trailing CHARACTERS: "thread" → "thre", "uploaded" → "uploade"
    assert compose_prompt("when Box file 1234567 is edited, reply in the thread", "push").endswith("in the thread.")
    assert compose_prompt("when a new file lands, tell me who uploaded", "push").endswith("who uploaded.")
    assert compose_prompt("every 5 minutes check the build and", "cron") == "Check the build."
