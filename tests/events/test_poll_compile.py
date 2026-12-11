"""A chat poll's first agent run becomes a code check (events/poll_compile.py).

A poll armed in chat has no pre-check, so the agent runs on every tick. After its first run, if the
run made exactly one simple, read-only tool call, code replays that call and turns it into the
poll's pre-check. From then on a quiet tick runs no LLM. A chain of calls, a write tool, an argument
that would go stale, or a result that does not match what the agent reported keeps the agent path.
"""

import importlib.util
import os
import sys
import tempfile

import pytest

_EV = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "cuga", "backend", "events"))
if "events" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "events", os.path.join(_EV, "__init__.py"), submodule_search_locations=[_EV]
    )
    _pkg = importlib.util.module_from_spec(_spec)
    sys.modules["events"] = _pkg
    _spec.loader.exec_module(_pkg)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from events import poll_compile as pc  # noqa: E402
from events import poll_precheck as pp  # noqa: E402
from events import poll_state as ps  # noqa: E402
from events import runmeta  # noqa: E402
from events.app import register_events_routes  # noqa: E402
from events.subscriptions import Subscription, SubscriptionStore  # noqa: E402

pytestmark = pytest.mark.unit

QUOTE = {"app": "markets", "tool": "get_quote", "args": {"symbol": "NVDA"}, "ok": True}
ISSUES = {"app": "github", "tool": "list_issues", "args": {"repo": "o/r", "state": "open"}, "ok": True}


# ── which runs can be compiled ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "tool,ok",
    [
        ("get_quote", True),
        ("list_issues", True),
        ("githubListIssues", True),
        ("hf_daily_papers", True),
        ("send_email", False),
        ("create_issue", False),
        ("list_and_close_issues", False),
        ("do_thing", False),
    ],
)
def test_only_tools_that_read_as_read_only_are_replayed(tool, ok):
    assert pc.read_only(tool) is ok


@pytest.mark.parametrize(
    "args,stale",
    [
        ({"repo": "o/r", "limit": 30}, False),
        ({"since": "2026-12-10"}, True),
        ({"window": "today"}, True),
        ({"filters": {"after": "10:30"}}, True),
        ({"ts": 1797000000}, True),
    ],
)
def test_arguments_that_would_go_stale_are_refused(args, stale):
    assert bool(pc.stale_arg(args)) is stale


def test_eligible_takes_exactly_one_successful_simple_call():
    assert pc.eligible([QUOTE]) == (QUOTE, "")
    assert "no tool call" in pc.eligible([])[1] and "no tool call" in pc.eligible(None)[1]
    assert "2 different tool calls" in pc.eligible([QUOTE, ISSUES])[1]
    assert "failed" in pc.eligible([{**QUOTE, "ok": False}])[1]
    assert "read-only" in pc.eligible([{**QUOTE, "tool": "send_message"}])[1]
    assert "stale" in pc.eligible([{**QUOTE, "args": {"date": "2026-12-11"}}])[1]
    assert "could not be recorded" in pc.eligible([{**QUOTE, "args": None}])[1]


def test_the_same_call_repeated_is_one_call():
    # the agent re-runs its code: the same read three times, the first one failed
    assert pc.eligible([{**QUOTE, "ok": False}, QUOTE, QUOTE]) == (QUOTE, "")
    # the same tool with other arguments is a different call
    other = {**QUOTE, "args": {"symbol": "IBM"}}
    assert "2 different tool calls" in pc.eligible([QUOTE, other, QUOTE])[1]


# ── picking the comparison from the replayed data ─────────────────────────────────────────────────
def test_the_number_the_agent_reported_finds_its_path():
    data = {"symbol": "NVDA", "quote": {"price": 156.17, "open": 160.0}, "history": [{"price": 156.17}]}
    assert pc.find_value_path(data, 156.17) == "quote.price"  # shortest of the matches
    assert pc.find_value_path({"price": "156.17"}, "156.17") == "price"
    assert pc.find_value_path(data, 999) == "" and pc.find_value_path(data, "n/a") == ""
    assert pp.dig(data, "quote.price") == 156.17


def test_the_keys_the_agent_reported_find_the_list_field():
    data = {"total": 3, "items": [{"number": n, "title": f"Issue {n}"} for n in (411, 412, 413)]}
    assert pc.find_keys_path(data, ["#411", "#412", "#413"]) == "items.*.number"
    assert pc.find_keys_path([{"link": "a"}, {"link": "b"}], ["a", "b"]) == "*.link"
    assert pc.find_keys_path(data, ["x", "y"]) == ""  # under half match
    assert pp.dig(data, "items.*.number") == [411, 412, 413]


def test_plan_maps_each_watch_kind():
    ws_th = ps.spec_to_state("s", {"kind": "threshold", "threshold": 0.03})
    kind, spec, _ = pc.plan(ws_th, {"value": 162.85}, QUOTE, {"price": 162.85}, "x")
    assert kind == "threshold" and spec["value_path"] == "price" and spec["deliver"] == "agent"
    kind, spec, why = pc.plan(ws_th, {"value": 1}, QUOTE, {"price": 162.85}, "x")
    assert kind == "" and "no number" in why
    kind, spec, _ = pc.plan(
        ps.spec_to_state("s", {"kind": "fuzzy"}), None, QUOTE, {"a": 1}, "[life] Is it raining?"
    )
    assert kind == "semantic" and spec["goal"] == "Is it raining?" and pp.validate(spec, "semantic") == []


# ── through /invoke ───────────────────────────────────────────────────────────────────────────────
class _Runtime:
    """Each run reports its tool calls (as CUGA's /run does) and returns a scripted answer."""

    def __init__(self, script):
        self.script, self.runs = list(script), []

    def get_agent(self, agent, scope=""):
        return object()

    async def run(self, agent, thread_id, worker_input, scope="", deliver_to=None):
        self.runs.append(worker_input)
        answer, calls = self.script.pop(0)
        if calls is not None:
            runmeta.add(tool_calls=calls)
        return answer


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("EVENTS_REPLY_METADATA", "0")


TICK = {
    "agent": "market_watcher",
    "text": "[markets] tell me when NVDA moves 3%",
    "source": {"type": "time", "name": "poll"},
    "event": {"kind": "tick", "payload": {}},
    "subscription_id": "c1",
}


def _client(rt, watch):
    db = os.path.join(tempfile.mkdtemp(), "subs.db")
    st = SubscriptionStore(db)
    st.upsert(
        Subscription(
            id="c1",
            mode="POLL",
            target_agent="market_watcher",
            backend="native",
            source_connector="interval",
            thread_id="t",
            prompt=TICK["text"],
            interval_seconds=1800,
            next_fire=1.0,
            config={},  # armed in chat: no pre-check
        )
    )
    st.set_watch_state(ps.spec_to_state("c1", watch))
    app = FastAPI()
    register_events_routes(app, runtime=rt, store=st, gateway_token="")
    return TestClient(app), st


def _tool(monkeypatch, *values):
    seq, seen = list(values), []

    async def fake(base, token, app, tool, args, timeout=60.0):
        seen.append((app, tool, args))
        v = seq.pop(0)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(pp, "call_tool", fake)
    return seen


def test_a_threshold_chat_poll_compiles_then_stays_quiet_with_no_llm(monkeypatch):
    rt = _Runtime(
        [
            ('NVDA is at $162.85.\n<<SIGNAL {"value": 162.85}>>', [QUOTE]),
            ("NVDA dropped 4.1% to $156.17.", None),
        ]
    )
    c, st = _client(rt, {"kind": "threshold", "threshold": 0.03})
    seen = _tool(monkeypatch, {"symbol": "NVDA", "price": 162.85}, {"price": 161.9}, {"price": 156.17})
    first = c.post("/invoke", json=TICK).json()
    assert len(rt.runs) == 1 and first["poll"]["changed"] is False  # the agent's first run set the baseline
    cfg = st.get("c1").config
    assert cfg["compiled"]["status"] == "compiled" and cfg["compiled"]["kind"] == "threshold"
    assert cfg["precheck"] == {
        "app": "markets",
        "tool": "get_quote",
        "args": {"symbol": "NVDA"},
        "deliver": "agent",
        "value_path": "price",
    }
    assert seen[0] == ("markets", "get_quote", {"symbol": "NVDA"})  # replayed once in code
    quiet = c.post("/invoke", json=TICK).json()
    assert quiet["poll"] == {
        "changed": False,
        "reason": "move 0.58% vs 3.00%",
        "precheck": "nochange",
        "ended_at": "value",
    }
    assert len(rt.runs) == 1  # no LLM on the quiet tick
    moved = c.post("/invoke", json=TICK).json()
    assert moved["poll"]["changed"] is True and moved["answer"] == "NVDA dropped 4.1% to $156.17."
    assert len(rt.runs) == 2 and "[TOOL RESULT]" in rt.runs[1] and "SIGNAL" not in rt.runs[1]


def test_an_identity_chat_poll_compiles_and_the_agent_later_sees_only_the_new_issue(monkeypatch):
    rt = _Runtime(
        [
            ('Open issues: #411, #412.\n<<SIGNAL {"keys": ["#411", "#412"]}>>', [ISSUES]),
            ("New issue #413: crash on start.", None),
        ]
    )
    c, st = _client(rt, {"kind": "identity"})
    two = {"items": [{"number": 411, "title": "a"}, {"number": 412, "title": "b"}]}
    three = {"items": [{"number": 413, "title": "crash on start"}, *two["items"]]}
    _tool(monkeypatch, two, two, three)
    c.post("/invoke", json=TICK)
    assert st.get("c1").config["precheck"]["value_path"] == "items.*.number"
    assert c.post("/invoke", json=TICK).json()["poll"]["changed"] is False
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"]["changed"] is True and len(rt.runs) == 2
    assert "crash on start" in rt.runs[1] and '"title": "a"' not in rt.runs[1]


def test_a_fuzzy_chat_poll_becomes_a_semantic_watch(monkeypatch):
    rt = _Runtime([('Sunny all weekend.\n<<SIGNAL {"changed": true, "state": "sunny"}>>', [
        {"app": "weather", "tool": "get_forecast", "args": {"city": "SF"}, "ok": True}
    ])])  # fmt: skip
    c, st = _client(rt, {"kind": "fuzzy"})
    fc = {"city": "SF", "days": [{"d": "Sat", "sky": "sunny"}, {"d": "Sun", "sky": "sunny"}]}
    _tool(monkeypatch, fc, fc)
    c.post("/invoke", json=TICK)
    assert st.get_watch_state("c1")["kind"] == "semantic"
    assert st.get("c1").config["precheck"]["goal"] == "tell me when NVDA moves 3%"
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"]["ended_at"] == "hash" and len(rt.runs) == 1


def test_a_chain_of_calls_is_tried_three_times_then_refused_for_good(monkeypatch):
    sig = '\n<<SIGNAL {"value": 162.85}>>'
    chain = [QUOTE, ISSUES]
    rt = _Runtime([("a" + sig, chain), ("b" + sig, chain), ("c" + sig, chain), ("d" + sig, [QUOTE])])
    c, st = _client(rt, {"kind": "threshold", "threshold": 0.03})
    seen = _tool(monkeypatch)
    statuses = []
    for _ in range(4):
        c.post("/invoke", json=TICK)
        statuses.append(st.get("c1").config["compiled"]["status"])
    comp = st.get("c1").config["compiled"]
    assert statuses == ["waiting", "waiting", "refused", "refused"]
    assert "2 different tool calls" in comp["reason"] and comp["tries"] == 3
    assert len(rt.runs) == 4 and seen == []  # agent on every tick; the 4th run is not tried
    assert "precheck" not in st.get("c1").config


def test_a_first_run_with_no_tool_call_is_tried_again_on_the_next_run(monkeypatch):
    rt = _Runtime([("I can't do that.", []), ('NVDA is at $162.85.\n<<SIGNAL {"value": 162.85}>>', [QUOTE])])
    c, st = _client(rt, {"kind": "threshold", "threshold": 0.03})
    _tool(monkeypatch, {"price": 162.85})
    c.post("/invoke", json=TICK)
    assert st.get("c1").config["compiled"]["status"] == "waiting"
    c.post("/invoke", json=TICK)
    cfg = st.get("c1").config
    assert cfg["compiled"]["status"] == "compiled" and cfg["precheck"]["value_path"] == "price"


def test_a_write_tool_is_never_replayed(monkeypatch):
    rt = _Runtime([('done\n<<SIGNAL {"keys": ["x"]}>>', [{**ISSUES, "tool": "create_issue"}])])
    c, st = _client(rt, {"kind": "identity"})
    seen = _tool(monkeypatch)
    c.post("/invoke", json=TICK)
    assert "read-only" in st.get("c1").config["compiled"]["reason"] and seen == []


def test_a_compiled_check_that_keeps_failing_goes_back_to_the_agent(monkeypatch):
    sig = '\n<<SIGNAL {"value": 162.85}>>'
    rt = _Runtime([("first" + sig, [QUOTE]), ("agent again" + sig, None)])
    c, st = _client(rt, {"kind": "threshold", "threshold": 0.03})
    boom = pp.PrecheckError("quote service down")
    _tool(monkeypatch, {"price": 162.85}, boom, boom, boom)
    c.post("/invoke", json=TICK)
    for _ in range(3):
        assert c.post("/invoke", json=TICK).json()["poll"]["precheck"] == "error"
    cfg = st.get("c1").config
    assert cfg["compiled"]["status"] == "reverted" and "precheck" not in cfg
    assert st.get_watch_state("c1")["kind"] == "threshold" and st.get_watch_state("c1")["threshold"] == 0.03
    c.post("/invoke", json=TICK)
    assert len(rt.runs) == 2  # back on the agent path


def test_compile_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("EVENTS_POLL_COMPILE", "0")
    rt = _Runtime([('x\n<<SIGNAL {"value": 1}>>', [QUOTE])])
    c, st = _client(rt, {"kind": "threshold", "threshold": 0.03})
    c.post("/invoke", json=TICK)
    assert "compiled" not in st.get("c1").config


def test_the_semantic_goal_is_the_task_without_the_one_run_frame():
    framed = (
        "This is ONE run of a scheduled task (the schedule handles recurrence — do NOT loop, sleep, "
        "or wait). Do the check ONCE, right now, and report:\nCheck the current weather in New York City."
        "\nThis is a POLL: just report the current value/state plainly. Do NOT decide whether to notify."
    )
    assert pc.goal_of(framed) == "Check the current weather in New York City."
    assert pc.goal_of("[markets] tell me when NVDA moves 3%") == "tell me when NVDA moves 3%"
