"""Semantic POLL: cheap checks gate the agent (events/change_detect.py + poll_precheck.py).

Requirement "Gate agent runs in semantic polling". The acceptance criteria are the first five tests:
an unchanged page and a timestamp/ad-only change end before the agent; a rewording ends at the
(opt-in) embedding check; a real change reaches the agent; every tick names the check that ended it.
The rest pin the safety rules: added/removed content never reaches the fuzzy checks, the fuzzy
checks are off by default, a failed check falls through to the agent, and the agent's change only
counts when its quotes are in the changed text.
"""

import asyncio
import importlib.util
import os
import sys
import tempfile

import httpx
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
from events import change_detect as cd  # noqa: E402
from events import poll_precheck as pp  # noqa: E402
from events import poll_state as ps  # noqa: E402
from events.app import register_events_routes  # noqa: E402
from events.principal import resolve as resolve_principal  # noqa: E402
from events.subscriptions import Subscription, SubscriptionStore  # noqa: E402

pytestmark = pytest.mark.unit


def _page(body: str, stamp: str = "2026-12-10T09:00:00Z", ad: str = "Buy now") -> str:
    return f"""<!doctype html><html><head><title>Terms</title><script>var t="{stamp}"</script></head>
    <body><nav><a href="/">Home</a></nav>
    <div class="advert-slot">{ad}</div>
    <main><h1>Data policy</h1><p class="updated">Last updated {stamp}</p>{body}</main>
    <footer>© 2026</footer></body></html>"""


P1 = "<p>We keep your data for 30 days.</p><p>You may delete it at any time.</p>"
DETECT = {"select": "main", "mask": ["timestamps"]}


def _ticks(detect, results, embed_fn=None):
    """Run each result through the checks in order, carrying the state like the store does."""
    prev, gates = {}, []
    for i, data in enumerate(results):
        g = cd.evaluate(detect, prev, data, float(i), embed_fn=embed_fn)
        gates.append(g)
        prev = cd.load_state(cd.dump_state(g.state))
    return gates


class _FakeEmbed:
    """Vectors that make chosen pairs similar: texts sharing a tag in ``same`` score 0.99."""

    def __init__(self, same=(), fail=False):
        self.same, self.fail, self.calls = list(same), fail, 0

    def __call__(self, texts):
        self.calls += 1
        if self.fail:
            raise RuntimeError("model not downloaded")
        out = []
        for t in texts:
            tag = next((i for i, words in enumerate(self.same) if any(w in t for w in words)), None)
            v = [0.0] * 8
            if tag is None:
                v[hash(t) % 8] = 1.0
                v[(hash(t) // 8) % 8] += 1.0
            else:
                v[tag] = 1.0
            n = sum(x * x for x in v) ** 0.5
            out.append([x / n for x in v])
        return out


# ── acceptance criteria ───────────────────────────────────────────────────────────────────────────
def test_an_unchanged_page_ends_at_the_hash_check():
    g = _ticks(DETECT, [_page(P1), _page(P1)])
    assert g[0].verdict == "first" and g[1].verdict == "unchanged" and g[1].check == "hash"


def test_a_change_only_in_timestamps_or_ads_ends_at_the_hash_check():
    g = _ticks(DETECT, [_page(P1), _page(P1, stamp="2026-12-10T09:30:00Z", ad="50% off today")])
    assert g[1].verdict == "unchanged" and g[1].check == "hash"
    # without the mask, the "Last updated" timestamp is a change
    g = _ticks({"select": "main"}, [_page(P1), _page(P1, stamp="2026-12-10T09:30:00Z")])
    assert g[1].verdict == "changed"


def test_a_reworded_same_meaning_change_ends_at_the_embedding_check():
    reworded = "<p>We retain your data for 30 days.</p><p>You may delete it at any time.</p>"
    emb = _FakeEmbed(same=[("keep your data", "retain your data")])
    g = _ticks({**DETECT, "embedding": True}, [_page(P1), _page(reworded)], embed_fn=emb)
    assert g[1].verdict == "unchanged" and g[1].check == "embedding" and "reworded" in g[1].reason


def test_a_real_change_reaches_the_agent_with_only_what_changed():
    changed = "<p>We keep your data for 90 days.</p><p>You may delete it at any time.</p>"
    g = _ticks(DETECT, [_page(P1), _page(changed)])[1]
    assert g.verdict == "changed" and g.check == "blocks"
    assert g.changes["edited"] == [
        {"before": "We keep your data for 30 days.", "after": "We keep your data for 90 days."}
    ]
    data = cd.for_agent(g, "retention changes")
    assert data["changes"]["edited"][0]["after"] == "We keep your data for 90 days."
    assert data["goal"] == "retention changes" and "You may delete it" in data["current"]


def test_every_tick_names_the_check_that_ended_it():
    page2 = _page(P1 + "<p>New: we now share data with partners.</p>")
    g = _ticks(DETECT, [_page(P1), _page(P1), page2])
    assert [x.check for x in g] == ["first", "hash", "blocks"]
    assert all(x.reason for x in g)


# ── safety rules ──────────────────────────────────────────────────────────────────────────────────
def test_fuzzy_checks_are_off_unless_a_poll_opts_in():
    emb = _FakeEmbed(same=[("keep your data", "retain your data")])
    reworded = "<p>We retain your data for 30 days.</p><p>You may delete it at any time.</p>"
    g = _ticks(DETECT, [_page(P1), _page(reworded)], embed_fn=emb)[1]
    assert g.verdict == "changed" and emb.calls == 0


def test_an_opted_in_embedding_would_hide_may_to_must_which_is_why_it_is_opt_in():
    must = "<p>We keep your data for 30 days.</p><p>You must delete it at any time.</p>"
    emb = _FakeEmbed(same=[("may delete", "must delete")])  # what a real model does: ~0.98
    assert (
        _ticks({**DETECT, "embedding": True}, [_page(P1), _page(must)], embed_fn=emb)[1].verdict
        == "unchanged"
    )
    assert _ticks(DETECT, [_page(P1), _page(must)])[1].verdict == "changed"


def test_added_or_removed_content_never_reaches_the_fuzzy_checks():
    emb = _FakeEmbed(same=[("data", "partners")])
    opts = {**DETECT, "embedding": True, "near_duplicate": 64}  # fuzzy checks that would settle anything
    added = _page(P1 + "<p>We now share data with partners.</p>")
    removed = _page("<p>We keep your data for 30 days.</p>")
    for page in (added, removed):
        g = _ticks(opts, [_page(P1), page], embed_fn=emb)[1]
        assert g.verdict == "changed" and g.check == "blocks"
    assert emb.calls == 0


def test_a_new_item_in_a_json_list_is_a_change_even_with_near_duplicate_on():
    old = {"items": [{"id": i, "title": f"Issue {i}"} for i in range(30)], "fetched_at": "1"}
    new = {"items": [{"id": 99, "title": "Issue 99"}, *old["items"]], "fetched_at": "2"}
    g = _ticks({"ignore": ["fetched_at"], "near_duplicate": 32}, [old, {**old, "fetched_at": "9"}, new])
    assert g[1].check == "hash"
    assert g[2].verdict == "changed" and g[2].changes["added"] == ['items[]: {"id": 99, "title": "Issue 99"}']


def test_near_duplicate_settles_a_small_edit_only_within_its_bits():
    text = " ".join(f"word{i}" for i in range(80))
    before, after = f"<p>{text} colour.</p>", f"<p>{text} color.</p>"
    bits = cd.hamming(cd.simhash(text + " colour."), cd.simhash(text + " color."))
    pages = [_page(before), _page(after)]
    assert _ticks({**DETECT, "near_duplicate": bits}, pages)[1].check == "near_duplicate"
    if bits:
        assert _ticks({**DETECT, "near_duplicate": bits - 1}, pages)[1].verdict == "changed"


def test_a_failed_embedding_check_falls_through_to_the_agent_and_says_so():
    reworded = "<p>We retain your data for 30 days.</p><p>You may delete it at any time.</p>"
    g = _ticks({**DETECT, "embedding": True}, [_page(P1), _page(reworded)], embed_fn=_FakeEmbed(fail=True))[1]
    assert g.verdict == "changed" and "embedding check skipped" in g.notes[0]


def test_fields_decide_alone_and_a_small_move_is_measured_from_the_last_alert():
    def shop(price, blurb):
        return f"<html><body><main><p>{blurb}</p><span class='price'>${price}</span></main></body></html>"

    opts = {"fields": {"price": {"css": ".price", "move_pct": 0.05}}}
    g = _ticks(opts, [shop("100.00", "a"), shop("100.00", "b"), shop("103.00", "c"), shop("106.00", "d")])
    assert [x.verdict for x in g] == ["first", "unchanged", "unchanged", "changed"]
    assert g[1].check == "fields" and g[2].check == "fields"
    assert g[3].changes["fields"] == {"price": {"before": "$100.00", "after": "$106.00"}}


def test_fields_read_json_paths_and_regexes_in_text():
    g = _ticks({"fields": {"status": "status"}}, [{"status": "ok", "n": 1}, {"status": "ok", "n": 2}])
    assert g[1].check == "fields"
    g = _ticks({"fields": {"ver": {"regex": r"version (\S+)"}}}, ["Latest version 1.2", "Latest version 1.3"])
    assert g[1].changes["fields"]["ver"] == {"before": "1.2", "after": "1.3"}


def test_a_json_path_and_ignored_fields_pick_what_is_watched():
    a = {"meta": {"took_ms": 12}, "items": [{"id": 1, "seen": 5}]}
    b = {"meta": {"took_ms": 40}, "items": [{"id": 1, "seen": 9}]}
    assert _ticks({"path": "items", "ignore": ["seen"]}, [a, b])[1].check == "hash"


def test_too_big_to_store_still_detects_the_change_and_checks_quotes_on_the_current_text(monkeypatch):
    monkeypatch.setenv("EVENTS_POLL_STORE_CHARS", "50")
    g = _ticks(None, ["line one is here\nline two", "line one is here\nline three"])[1]
    assert g.verdict == "changed" and g.changes.get("too_big")
    assert cd.verify_evidence(["line three"], g.changes, g.state["blocks"]) == ["line three"]


def test_evidence_must_be_quoted_from_the_changed_text():
    changes = {
        "edited": [{"before": "We keep your data for 30 days.", "after": "We keep your data for 90 days."}]
    }
    assert cd.verify_evidence(["keep your data for 90 days"], changes) == ["keep your data for 90 days"]
    assert cd.verify_evidence("“We KEEP your data for 30 days.”", changes)  # quotes, case, period
    assert cd.verify_evidence(["data is now sold to advertisers"], changes) == []  # invented
    assert cd.verify_evidence(["You may delete it"], changes) == []  # true but unchanged text
    assert cd.verify_evidence(None, changes) == [] and cd.verify_evidence(["ab"], changes) == []


def test_html_blocks_drop_noise_and_keep_paragraphs():
    blocks = cd.normalize(_page(P1), {"drop": ["h1"]})
    assert "Home" not in blocks and "© 2026" not in blocks and "Buy now" not in blocks
    assert "Data policy" not in blocks and 'var t="' not in " ".join(blocks)
    assert blocks[-2:] == ["We keep your data for 30 days.", "You may delete it at any time."]
    with pytest.raises(pp.PrecheckError):
        cd.normalize(_page(P1), {"select": "#nope"})


def test_post_lines_show_the_changes_without_an_llm():
    g = _ticks(None, [{"status": "ok", "items": ["a"]}, {"status": "degraded", "items": ["a", "b"]}])[1]
    text = cd.post_lines(g)
    assert "✎ status: degraded\n    was: status: ok" in text and "+ items[]: b" in text


def test_validate_semantic_specs():
    ok_url = {"url": "https://example.com/terms", "deliver": "agent", "detect": DETECT}
    assert pp.validate(ok_url, "semantic") == []
    assert pp.validate({"app": "a", "tool": "t", "deliver": "tool"}, "semantic") == []
    assert any("url or an app/tool" in p for p in pp.validate({**ok_url, "app": "a"}, "semantic"))
    assert any("precheck.app" in p for p in pp.validate({"deliver": "agent"}, "semantic"))
    assert any(
        "needs watch.kind semantic" in p for p in pp.validate({**ok_url, "value_path": "x"}, "identity")
    )
    bad = {
        "colour": 1,
        "near_duplicate": 99,
        "embedding": "yes",
        "embedding_threshold": 2,
        "select": "a[",
        "mask": ["(unclosed"],
        "fields": {"p": {"move_pct": 0.1}},
    }
    probs = " | ".join(pp.validate({**ok_url, "detect": bad}, "semantic"))
    for word in (
        "colour",
        "near_duplicate",
        "embedding must",
        "embedding_threshold",
        "CSS",
        "mask",
        "fields.p",
    ):
        assert word in probs, word


def test_fetch_url_sends_conditional_headers_and_refuses_private_hosts(monkeypatch):
    seen = []

    def handler(req):
        seen.append(dict(req.headers))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, text="<p>hi</p><p>x</p>", headers={"etag": '"v1"', "content-type": "text/html"}
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(cd, "_public_host", lambda host: True)
    first = asyncio.run(cd.fetch_url("https://example.com/p"))
    assert first["status"] == 200 and first["etag"] == '"v1"'
    assert asyncio.run(cd.fetch_url("https://example.com/p", etag='"v1"')) == {"status": 304}
    monkeypatch.undo()
    with pytest.raises(pp.PrecheckError, match="not a public address"):
        asyncio.run(cd.fetch_url("http://127.0.0.1:9/x"))
    with pytest.raises(pp.PrecheckError, match="http"):
        asyncio.run(cd.fetch_url("file:///etc/passwd"))


# ── through /invoke ───────────────────────────────────────────────────────────────────────────────
class _Runtime:
    def __init__(self, answers):
        self.answers, self.runs = list(answers), []

    def get_agent(self, agent, scope=""):
        return object()

    async def run(self, agent, thread_id, worker_input, scope="", deliver_to=None):
        self.runs.append(worker_input)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


@pytest.fixture(autouse=True)
def _no_footer(monkeypatch):
    monkeypatch.setenv("EVENTS_REPLY_METADATA", "0")


TICK = {
    "agent": "policy_watcher",
    "text": "[policy] watch the data policy for retention changes",
    "source": {"type": "time", "name": "poll"},
    "event": {"kind": "tick", "payload": {}},
    "subscription_id": "s1",
}


def _client(spec, rt):
    db = os.path.join(tempfile.mkdtemp(), "subs.db")
    st = SubscriptionStore(db)
    st.upsert(
        Subscription(
            id="s1",
            mode="POLL",
            target_agent="policy_watcher",
            backend="native",
            source_connector="interval",
            thread_id="t",
            prompt=TICK["text"],
            interval_seconds=1800,
            next_fire=1.0,
            config={"watch": {"kind": "semantic"}, "precheck": spec},
            tenant=resolve_principal(headers={}).scope,  # the caller's own, for the stats view
        )
    )
    st.set_watch_state(ps.spec_to_state("s1", {"kind": "semantic"}))
    app = FastAPI()
    register_events_routes(app, runtime=rt, store=st, gateway_token="")
    return TestClient(app), st


def _serve(monkeypatch, *pages):
    """The url source: each tick takes the next page; None answers 304."""
    seq = list(pages)

    async def fake(url, etag="", last_modified="", timeout=30.0):
        p = seq.pop(0)
        if p is None:
            assert etag == '"e"'  # the stored ETag went out with the request
            return {"status": 304}
        return {"status": 200, "data": p, "etag": '"e"', "last_modified": ""}

    monkeypatch.setattr(cd, "fetch_url", fake)


URL_SPEC = {
    "url": "https://example.com/terms",
    "deliver": "agent",
    "goal": "retention changes",
    "detect": DETECT,
}
GOOD = (
    "Retention went from 30 to 90 days.\n"
    '<<SIGNAL {"changed": true, "evidence": ["keep your data for 90 days"], "summary": "Data kept 90 days."}>>'
)


def test_invoke_runs_the_agent_only_when_a_change_gets_through_and_counts_every_check(monkeypatch):
    rt = _Runtime([GOOD])
    c, st = _client(URL_SPEC, rt)
    p90 = _page(P1.replace("30", "90"))
    _serve(monkeypatch, _page(P1), None, _page(P1, stamp="2026-12-11T00:00:00Z"), p90)
    r = [c.post("/invoke", json=TICK).json() for _ in range(4)]
    assert [x["poll"]["changed"] for x in r] == [False, False, False, True]
    assert [x["poll"].get("ended_at") for x in r[:3]] == ["first", "source", "hash"]
    assert r[3]["answer"] == "Retention went from 30 to 90 days."  # SIGNAL line stripped
    assert len(rt.runs) == 1 and "[CHANGE CHECK]" in rt.runs[0]
    assert (
        '"after": "We keep your data for 90 days."' in rt.runs[0]
        and '"goal": "retention changes"' in rt.runs[0]
    )
    saved = cd.load_state(st.get_watch_state("s1")["last_result"])
    assert saved["summary"] == "Data kept 90 days." and "We keep your data for 90 days." in saved["blocks"]
    stats = c.get("/api/events/polls/stats").json()["polls"][0]
    assert stats["ticks"] == 4 and stats["agent_runs"] == 1 and stats["agent_run_rate"] == 0.25
    assert set(stats["by_check"]) == {"first", "source", "hash", "agent:changed"}


def test_invoke_an_agent_change_without_real_quotes_is_not_posted(monkeypatch):
    fake = 'Big news!\n<<SIGNAL {"changed": true, "evidence": ["we now sell your data"]}>>'
    rt = _Runtime([fake, "No signal at all, just a post"])
    c, st = _client(URL_SPEC, rt)
    _serve(monkeypatch, _page(P1), _page(P1.replace("30", "60")), _page(P1.replace("30", "90")))
    c.post("/invoke", json=TICK)
    for _ in range(2):
        b = c.post("/invoke", json=TICK).json()
        assert b["poll"]["changed"] is False
    assert st.poll_checks("s1")["agent:unverified"]["n"] == 2


def test_invoke_nothing_new_posts_nothing_and_a_failed_agent_keeps_the_old_state(monkeypatch):
    rt = _Runtime([RuntimeError("model down"), "NOTHING_NEW"])
    c, st = _client(URL_SPEC, rt)
    p60 = _page(P1.replace("30", "60"))
    _serve(monkeypatch, _page(P1), p60, p60)
    c.post("/invoke", json=TICK)
    assert c.post("/invoke", json=TICK).status_code == 500
    assert (
        "We keep your data for 30 days." in cd.load_state(st.get_watch_state("s1")["last_result"])["blocks"]
    )
    b = c.post("/invoke", json=TICK).json()  # the same change is seen again, not lost
    assert b["poll"]["changed"] is False and "nothing that matters" in b["poll"]["reason"]
    assert (
        "We keep your data for 60 days." in cd.load_state(st.get_watch_state("s1")["last_result"])["blocks"]
    )


def test_invoke_semantic_tool_source_with_deliver_tool_posts_the_diff_with_no_llm(monkeypatch):
    rt = _Runtime([])
    c, st = _client({"app": "status", "tool": "get", "deliver": "tool", "detect": {"ignore": ["at"]}}, rt)
    seq = [{"at": 1, "eu-gb": "ok"}, {"at": 2, "eu-gb": "ok"}, {"at": 3, "eu-gb": "degraded"}]

    async def fake(*a, **k):
        return seq.pop(0)

    monkeypatch.setattr(pp, "call_tool", fake)
    r = [c.post("/invoke", json=TICK).json() for _ in range(3)]
    assert [x["poll"]["changed"] for x in r] == [False, False, True]
    assert "✎ eu-gb: degraded" in r[2]["answer"] and rt.runs == []


def test_the_timestamps_mask_covers_relative_ages():
    a = ["Post A · 3 days ago", "Post B · an hour ago", "Post C · yesterday"]
    b = ["Post A · 9 days ago", "Post B · 2 hours ago", "Post C · 2 weeks ago"]
    assert _ticks({"mask": ["timestamps"]}, ["\n".join(a), "\n".join(b)])[1].check == "hash"
