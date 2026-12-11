"""POLL pre-check — the change decision made in code, before any LLM runs (events/poll_precheck.py).

Pins what went wrong live without it (gpt-oss-120b, a GitHub poll every 30 minutes): the model
invented a post that the SIGNAL gate let through, emitted a different change key on every run, and
wrote 0 after a failed tool call. With a pre-check the tool's own value gates delivery, a quiet tick
costs no LLM run, and a failed tool posts nothing and leaves the state alone.
"""

import asyncio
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
from events import poll_precheck as pp  # noqa: E402
from events import poll_state as ps  # noqa: E402
from events.app import register_events_routes  # noqa: E402
from events.subscriptions import Subscription, SubscriptionStore  # noqa: E402

pytestmark = pytest.mark.unit

SPEC = {
    "app": "repo_pulse",
    "tool": "activity",
    "args": {"repo": "o/r", "minutes": 35},
    "value_path": "activity_cursor",
    "lines_path": "lines",
    "deliver": "tool",
}


def _ws(**kw):
    base = ps.spec_to_state("p1", {"kind": "threshold", "threshold": 1e-12})
    base.update(kw)
    return base


# ── pure helpers ──────────────────────────────────────────────────────────────
def test_validate_accepts_a_complete_spec_and_names_each_problem():
    assert pp.validate(SPEC) == []
    probs = pp.validate({"tool": "x", "deliver": "tool", "args": []})
    assert any("app" in p for p in probs) and any("value_path" in p for p in probs)
    assert any("args" in p for p in probs) and any("lines_path" in p for p in probs)
    assert pp.validate({**SPEC, "deliver": "email"}) and pp.validate("nope")
    assert pp.validate({k: v for k, v in SPEC.items() if k != "lines_path"} | {"deliver": "agent"}) == []


def test_dig_walks_dicts_and_lists_and_names_a_missing_step():
    assert pp.dig({"a": {"b": [10, {"c": 3}]}}, "a.b.1.c") == 3
    with pytest.raises(pp.PrecheckError, match="'x'"):
        pp.dig({"a": 1}, "x.y")


@pytest.mark.parametrize(
    "raw, data",
    [
        ({"ok": True, "data": {"v": 1}}, {"v": 1}),  # cuga-apps envelope
        ('{"ok": true, "data": {"v": 2}}', {"v": 2}),  # the same, as JSON text
        ([{"type": "text", "text": '{"ok": true, "data": {"v": 3}}'}], {"v": 3}),  # MCP text contents
        ({"result": {"v": 4}}, {"v": 4}),
        ({"v": 5}, {"v": 5}),  # a plain result
        ("plain text", "plain text"),
    ],
)
def test_unwrap_finds_the_data_in_every_registry_shape(raw, data):
    assert pp.unwrap(raw) == data


def test_unwrap_treats_ok_false_as_an_error():
    with pytest.raises(pp.PrecheckError, match="rate limit"):
        pp.unwrap({"ok": False, "error": "GitHub rate limit reached"})


def test_render_joins_lines_and_drops_blanks():
    assert pp.render({"lines": ["a", " ", "b"]}, "lines") == "a\nb"
    assert pp.render({"line": "x"}, "line") == "x"


def test_decide_seeds_then_stays_quiet_then_fires_with_the_tools_own_lines():
    data = {"activity_cursor": 1000, "lines": ["🟡 New PR #1"]}
    first = pp.decide(SPEC, _ws(), data, 0)
    assert first.status == "nochange" and first.state["baseline"] == 1000  # first tick only records
    same = pp.decide(SPEC, first.state, data, 0)
    assert same.status == "nochange"
    moved = pp.decide(SPEC, same.state, {**data, "activity_cursor": 1001}, 0)
    assert moved.status == "changed" and moved.text == "🟡 New PR #1" and moved.state["baseline"] == 1001


def test_decide_a_move_with_nothing_to_show_keeps_the_baseline_and_posts_nothing():
    ws = pp.decide(SPEC, _ws(), {"activity_cursor": 1000, "lines": []}, 0).state
    out = pp.decide(SPEC, ws, {"activity_cursor": 900, "lines": []}, 0)  # moved (a reopen), empty list
    assert out.status == "nochange" and out.text == "" and out.state["baseline"] == 900


def test_decide_on_a_list_value_records_first_then_fires_on_new_keys():
    spec = {**SPEC, "value_path": "keys"}
    ws = ps.spec_to_state("p1", {"kind": "identity"})
    first = pp.decide(spec, ws, {"keys": ["pr#1"], "lines": ["x"]}, 0)
    assert first.status == "nochange" and "first tick" in first.reason
    assert pp.decide(spec, first.state, {"keys": ["pr#1"], "lines": ["x"]}, 0).status == "nochange"
    nxt = pp.decide(spec, first.state, {"keys": ["pr#1", "pr#2"], "lines": ["y"]}, 0)
    assert nxt.status == "changed" and nxt.text == "y"


def test_dig_star_maps_over_a_list_and_skips_elements_without_the_key():
    data = {"items": [{"link": "a"}, {"title": "no link"}, {"link": "b"}]}
    assert pp.dig(data, "items.*.link") == ["a", "b"]
    assert pp.dig({"r": [{"x": {"id": 1}}]}, "r.*.x.id") == [1]
    with pytest.raises(pp.PrecheckError):
        pp.dig({"items": {"link": "a"}}, "items.*.link")


def test_first_tick_of_a_feed_watch_is_quiet_even_with_many_items():
    spec = {"app": "web", "tool": "fetch_feed", "value_path": "items.*.link", "deliver": "agent"}
    ws = ps.spec_to_state("feed", {"kind": "identity"})
    feed = {"items": [{"link": f"u{i}", "title": f"t{i}"} for i in range(20)]}
    out = pp.decide(spec, ws, feed, 0)
    assert out.status == "nochange" and "recorded 20" in out.reason
    assert len(out.state["seen_keys"]) == 20


def test_agent_delivery_gets_only_the_new_items_of_the_feed():
    spec = {"app": "web", "tool": "fetch_feed", "value_path": "items.*.link", "deliver": "agent"}
    ws = ps.spec_to_state("feed", {"kind": "identity"})
    old = {"title": "Lab blog", "items": [{"link": "u1", "title": "old"}]}
    primed = pp.decide(spec, ws, old, 0).state
    new = {"title": "Lab blog", "items": [{"link": "u2", "title": "new"}, {"link": "u1", "title": "old"}]}
    out = pp.decide(spec, primed, new, 0)
    assert out.status == "changed"
    assert out.data == {"title": "Lab blog", "items": [{"link": "u2", "title": "new"}]}


def test_only_new_leaves_data_alone_without_a_star_path():
    data = {"price": 3}
    assert pp.only_new(data, "price", {"3"}) is data


def test_run_never_raises_and_a_failed_tool_keeps_the_state(monkeypatch):
    async def boom(*a, **k):
        raise pp.PrecheckError("GitHub rate limit reached")

    monkeypatch.setattr(pp, "call_tool", boom)
    out = asyncio.run(pp.run(SPEC, _ws(baseline=5.0), base="http://cuga", token="t", now=0))
    assert out.status == "error" and out.state is None and "rate limit" in out.reason


def test_run_reports_a_missing_value_as_an_error_not_a_change(monkeypatch):
    async def wrong_shape(*a, **k):
        return {"lines": ["x"]}  # no activity_cursor

    monkeypatch.setattr(pp, "call_tool", wrong_shape)
    out = asyncio.run(pp.run(SPEC, _ws(baseline=5.0), base="http://cuga", token="t", now=0))
    assert out.status == "error" and out.state is None


def test_call_tool_prefixes_the_app_and_unwraps(monkeypatch):
    sent = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"ok": True, "data": {"activity_cursor": 7}}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            sent.update(url=url, headers=headers, json=json)
            return _Resp()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    data = asyncio.run(pp.call_tool("http://cuga/", "tok", "repo_pulse", "activity", {"repo": "o/r"}))
    assert data == {"activity_cursor": 7}
    assert sent["url"] == "http://cuga/run/tool" and sent["headers"]["X-Gateway-Token"] == "tok"
    assert sent["json"] == {
        "app": "repo_pulse",
        "tool": "repo_pulse_activity",
        "args": {"repo": "o/r"},
        "timeout": 55.0,
    }


# ── through /invoke ───────────────────────────────────────────────────────────
class _CountingRuntime:
    """Counts agent runs: a pre-checked quiet tick must not run the agent at all."""

    def __init__(self):
        self.runs = []

    def get_agent(self, agent, scope=""):
        return object()

    async def run(self, agent, thread_id, worker_input, scope="", deliver_to=None):
        self.runs.append(worker_input)
        return "the agent wrote this"


@pytest.fixture(autouse=True)
def _no_footer():
    os.environ["EVENTS_REPLY_METADATA"] = "0"
    yield
    os.environ.pop("EVENTS_REPLY_METADATA", None)


def _client(spec, rt):
    db = os.path.join(tempfile.mkdtemp(), "subs.db")
    w = SubscriptionStore(db)
    w.upsert(
        Subscription(
            id="p1",
            mode="POLL",
            target_agent="feed_writer",
            backend="native",
            source_connector="interval",
            thread_id="t",
            prompt="[repo-watch] check",
            interval_seconds=1800,
            next_fire=1.0,
            config={"precheck": spec},
        )
    )
    w.set_watch_state(_ws())
    st = SubscriptionStore(db)
    app = FastAPI()
    register_events_routes(app, runtime=rt, store=st, gateway_token="")
    return TestClient(app), st


TICK = {
    "agent": "feed_writer",
    "text": "[repo-watch] check",
    "source": {"type": "time", "name": "poll"},
    "event": {"kind": "tick", "payload": {}},
    "subscription_id": "p1",
}


def _tool_returns(monkeypatch, *values):
    seq = list(values)

    async def fake(*a, **k):
        v = seq.pop(0)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(pp, "call_tool", fake)


def test_invoke_precheck_quiet_ticks_run_no_agent_and_a_change_posts_the_tool_lines(monkeypatch):
    rt = _CountingRuntime()
    c, st = _client(SPEC, rt)
    _tool_returns(
        monkeypatch,
        {"activity_cursor": 100, "lines": ["nothing new"]},
        {"activity_cursor": 100, "lines": ["nothing new"]},
        {"activity_cursor": 160, "lines": ["🟡 New PR #1111 by @x"]},
    )
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"] == {
        "changed": False,
        "reason": "baseline set to 100",
        "precheck": "nochange",
        "ended_at": "value",
    }
    assert c.post("/invoke", json=TICK).json()["poll"]["changed"] is False
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"]["changed"] is True and b["answer"] == "🟡 New PR #1111 by @x"
    assert rt.runs == []  # three ticks, zero LLM runs
    assert st.get_watch_state("p1")["baseline"] == 160


def test_invoke_precheck_failure_posts_nothing_and_keeps_the_baseline(monkeypatch):
    rt = _CountingRuntime()
    c, st = _client(SPEC, rt)
    _tool_returns(monkeypatch, {"activity_cursor": 100, "lines": []}, pp.PrecheckError("timeout"))
    c.post("/invoke", json=TICK)
    b = c.post("/invoke", json=TICK).json()
    assert b["ok"] is False and b["poll"]["precheck"] == "error" and b["poll"]["changed"] is False
    assert st.get_watch_state("p1")["baseline"] == 100  # untouched: no "0" from a failed run
    assert rt.runs == []


def test_invoke_precheck_agent_mode_wakes_the_agent_once_with_the_data(monkeypatch):
    rt = _CountingRuntime()
    spec = {k: v for k, v in SPEC.items() if k != "lines_path"} | {"deliver": "agent"}
    c, st = _client(spec, rt)
    _tool_returns(monkeypatch, {"activity_cursor": 100}, {"activity_cursor": 101, "items": ["#7"]})
    c.post("/invoke", json=TICK)
    assert rt.runs == []
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"]["changed"] is True and b["answer"] == "the agent wrote this"
    assert len(rt.runs) == 1 and "[TOOL RESULT]" in rt.runs[0] and '"#7"' in rt.runs[0]
    assert "SIGNAL" not in rt.runs[0]  # the agent is never asked for the gating value


def test_runs_view_labels_a_quiet_tick_no_change_not_failed(monkeypatch):
    rt = _CountingRuntime()
    c, st = _client(SPEC, rt)
    _tool_returns(monkeypatch, {"activity_cursor": 100, "lines": []}, {"activity_cursor": 100, "lines": []})
    c.post("/invoke", json=TICK)
    c.post("/invoke", json=TICK)
    runs = c.get("/api/events/runs?kind=flow").json()["runs"]
    mine = [r for r in runs if r.get("subscription_id") == "p1"]
    assert mine and all(r["status"] == "NO_CHANGE" for r in mine)


class _ScriptedRuntime(_CountingRuntime):
    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)

    async def run(self, agent, thread_id, worker_input, scope="", deliver_to=None):
        self.runs.append(worker_input)
        return self.answers.pop(0)


def _feed_client(rt):
    spec = {
        "app": "cuga_web",
        "tool": "fetch_feed",
        "args": {"url": "u"},
        "value_path": "items.*.link",
        "deliver": "agent",
    }
    c, st = _client(spec, rt)
    st.set_watch_state(ps.spec_to_state("p1", {"kind": "identity"}))
    return c, st


def test_invoke_feed_watch_first_tick_is_quiet_then_the_agent_sees_only_new_items(monkeypatch):
    rt = _ScriptedRuntime(["**OpenAI** · New post"])
    c, st = _feed_client(rt)
    old = {"items": [{"link": "a", "title": "old A"}, {"link": "b", "title": "old B"}]}
    new = {"items": [{"link": "c", "title": "NEW C"}, *old["items"]]}
    _tool_returns(monkeypatch, old, old, new)
    first = c.post("/invoke", json=TICK).json()
    assert first["poll"]["changed"] is False and "first tick" in first["poll"]["reason"]
    assert c.post("/invoke", json=TICK).json()["poll"]["changed"] is False
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"]["changed"] is True and b["answer"] == "**OpenAI** · New post"
    assert len(rt.runs) == 1 and "NEW C" in rt.runs[0] and "old A" not in rt.runs[0]


def test_invoke_agent_answer_nothing_new_posts_nothing(monkeypatch):
    rt = _ScriptedRuntime(["NOTHING_NEW"])
    c, st = _feed_client(rt)
    _tool_returns(monkeypatch, {"items": [{"link": "a"}]}, {"items": [{"link": "careers"}, {"link": "a"}]})
    c.post("/invoke", json=TICK)
    b = c.post("/invoke", json=TICK).json()
    assert b["poll"]["changed"] is False and "nothing worth posting" in b["poll"]["reason"]
    assert len(rt.runs) == 1


# ── prefetch: code fetches, the agent only writes ────────────────────────────────────────────────
def test_slim_cuts_lists_and_strings():
    assert pp.slim({"a": list(range(20)), "s": "x" * 50}, max_items=3, max_chars=10) == {
        "a": [0, 1, 2],
        "s": "x" * 10 + "…",
    }


def test_validate_prefetch_names_each_problem():
    assert pp.validate_prefetch([{"name": "w", "app": "geo", "tool": "get_weather"}]) == []
    assert pp.validate_prefetch([]) == ["prefetch must be a non-empty list"]
    probs = pp.validate_prefetch(
        [{"name": "a", "app": "x"}, {"name": "a", "app": "x", "tool": "t", "args": 3}]
    )
    assert "prefetch[0].tool is required" in probs and "prefetch[1].args must be a mapping" in probs
    assert any("appears twice" in p for p in probs)


def test_prefetch_keeps_going_when_one_call_fails(monkeypatch):
    async def fake(base, token, app, tool, args, timeout):
        if tool == "bad":
            raise pp.PrecheckError("upstream down")
        return {"items": list(range(30)), "tool": tool}

    monkeypatch.setattr(pp, "call_tool", fake)
    calls = [
        {"name": "ok", "app": "a", "tool": "good", "max_items": 2},
        {"name": "broken", "app": "a", "tool": "bad"},
    ]
    out = asyncio.run(pp.prefetch(calls, base="http://c", token="t"))
    assert out["ok"] == {"items": [0, 1], "tool": "good"}
    assert out["broken"] == {"error": "upstream down"}


def test_invoke_cron_with_prefetch_hands_the_agent_the_data(monkeypatch):
    rt = _CountingRuntime()
    db = os.path.join(tempfile.mkdtemp(), "subs.db")
    w = SubscriptionStore(db)
    w.upsert(
        Subscription(
            id="c1",
            mode="CRON",
            target_agent="editor",
            backend="native",
            source_connector="cron",
            thread_id="t",
            prompt="[daily-brief] brief",
            cron_expr="0 14 * * *",
            next_fire=1.0,
            config={
                "prefetch": [
                    {"name": "weather", "app": "cuga_geo", "tool": "get_weather", "args": {"city": "NY"}}
                ]
            },
        )
    )
    app = FastAPI()
    register_events_routes(app, runtime=rt, store=SubscriptionStore(db), gateway_token="")
    _tool_returns(monkeypatch, {"city": "NY", "current": {"temp_c": "11"}})
    tick = {**TICK, "agent": "editor", "text": "[daily-brief] brief", "subscription_id": "c1"}
    b = TestClient(app).post("/invoke", json=tick).json()
    assert b["answer"] == "the agent wrote this"
    assert len(rt.runs) == 1 and "[TOOL RESULTS]" in rt.runs[0] and '"temp_c": "11"' in rt.runs[0]


def test_today_line_names_the_day_in_the_events_zone(monkeypatch):
    monkeypatch.setenv("EVENTS_TZ", "America/New_York")
    # 2026-11-16 19:00 UTC is 14:00 EST, a Monday
    assert pp.today_line(1794855600.0) == (
        "Today is Monday 16 November 2026, 14:00 EST. The coming weekend is Saturday 21 November and Sunday 22 November."
    )
