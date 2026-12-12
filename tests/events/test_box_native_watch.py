"""A direct-Box watcher arms on the NATIVE scheduler and carries the user's own instruction.

Before this, `/automate when a new file is added to Box folder N, …` on an AP-free deployment hit
two walls: the arming gate declined it as needing Activepieces, and even with AP the poller handed
the agent the built-in resume-judging prompt instead of what the user asked for.
"""

import asyncio
import os
import sys

_EVENTS = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "src", "cuga", "backend", "events")
)
if _EVENTS not in sys.path:
    sys.path.insert(0, _EVENTS)
_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "cuga", "backend"))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

os.environ.setdefault("EVENTS_VERIFY_ACTIONS", "0")

import pytest  # noqa: E402
import native_scheduler as ns  # noqa: E402
from subscriptions import Subscription  # noqa: E402

pytestmark = pytest.mark.unit

ASK = "when a new file is added to Box folder 429994516382, DM Nick (test-vp-user) who uploaded it"


def _tools():
    from agent_store import AgentStore
    from runtime import AgentStoreRuntime, AgentSpec
    from subscriptions import SubscriptionStore
    import concierge
    import principal as _principal_mod

    rt = AgentStoreRuntime(agent_store=AgentStore(":memory:"))
    rt.upsert_agent(
        AgentSpec(name="cuga", prompt="x", integrations=[]), scope=_principal_mod.DEFAULT.agent_scope
    )
    store = SubscriptionStore(":memory:")
    tools = concierge.make_concierge_tools(rt, store=store, engine=None, users=None)
    focf = next(t for t in tools if t.name == "find_or_create_flow")
    concierge._principal.set(_principal_mod.DEFAULT)
    concierge._origin.set("web:local")
    concierge._utterance.set("")
    concierge._arm_allowed.set(True)  # stands in for the human's /automate + yes
    return focf, store


@pytest.fixture
def box_direct_env(monkeypatch, tmp_path):
    import box_direct

    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    monkeypatch.setenv("EVENTS_BOX_BACKEND", "direct")
    monkeypatch.setenv("EVENTS_BOX_POLL_MINUTES", "1")
    monkeypatch.delenv("BOX_FOLDER_ID", raising=False)
    monkeypatch.setattr(box_direct, "_SINCE_FILE", str(tmp_path / "since.json"))

    async def _no_files(folder, since, tok=None):
        return []

    monkeypatch.setattr(box_direct, "new_files_since", _no_files)


def test_box_push_arms_native_without_ap(box_direct_env):
    focf, store = _tools()
    reply = asyncio.run(
        focf.ainvoke({"agent": "cuga", "kind": "push", "prompt": ASK, "source": "box", "event": "new_file"})
    )
    assert "ARMED box watcher" in reply and "native" in reply, reply
    (sub,) = store.list()
    assert sub.backend == "native" and sub.ap_flow_id is None
    assert sub.source_connector == "box" and sub.event == "new_file"
    assert sub.config["folder"] == "429994516382", "the folder named in the utterance must win"
    assert sub.prompt == ASK
    assert sub.interval_seconds == 60 and sub.next_fire > 0


def test_box_push_still_declines_when_box_is_not_direct(monkeypatch):
    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    monkeypatch.delenv("EVENTS_BOX_BACKEND", raising=False)
    focf, store = _tools()
    reply = asyncio.run(
        focf.ainvoke({"agent": "cuga", "kind": "push", "prompt": ASK, "source": "box", "event": "new_file"})
    )
    assert "activepieces" in reply.lower()
    assert store.list() == []


def _box_sub(**kw):
    base = dict(
        id="cuga-abc123",
        mode="POLL",
        target_agent="cuga",
        tenant="t1/u1",
        backend="native",
        source_type="integration",
        source_connector="box",
        prompt=ASK,
        event="new_file",
        config={"folder": "429994516382", "deliver_to": None, "deliver_target": None},
        interval_seconds=60,
    )
    base.update(kw)
    return Subscription(**base)


def test_scheduler_fires_a_box_watch_at_the_poller_not_invoke(monkeypatch):
    sent = []

    class _Resp:
        status_code = 200
        text = ""

    class _Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            sent.append((url, json))
            return _Resp()

    monkeypatch.setattr(ns.httpx, "AsyncClient", _Client)
    asyncio.run(ns._fire_invoke(_box_sub(), port="8100", token="gw"))
    asyncio.run(
        ns._fire_invoke(
            _box_sub(source_type="time", source_connector="interval", config={}), port="8100", token="gw"
        )
    )
    (url, body), (url2, _) = sent
    assert url == "http://127.0.0.1:8100/api/events/box/poll"
    assert body["folder_id"] == "429994516382" and body["prompt"] == ASK
    assert body["kind"] == "new_file" and body["scope"] == "t1/u1"
    assert url2.endswith("/invoke"), "an ordinary schedule must keep firing /invoke"


def test_poller_hands_the_agent_the_users_instruction(monkeypatch, tmp_path):
    import httpx as _httpx
    from events import box_direct  # the copy events.app imports, not the flat-loaded one
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from events.app import register_events_routes

    posted = []

    async def _new(folder, since, tok=None):
        return [{"id": "77", "name": "highlights.txt", "created_at": "2026-10-22T10:00:00-07:00"}]

    async def _fetch(file_id, name="", tok=None):
        return {"kind": "text", "text": "Shipped the eval harness.", "truncated": False, "bytes": 25}

    async def _jd(*a, **k):  # must not be consulted when an instruction is present
        raise AssertionError("resume JD lookup ran for a watcher with its own instruction")

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            posted.append(json)
            return _Resp()

    monkeypatch.setattr(box_direct, "new_files_since", _new)
    monkeypatch.setattr(box_direct, "fetch_content", _fetch)
    monkeypatch.setattr(box_direct, "_SINCE_FILE", str(tmp_path / "since.json"))
    monkeypatch.setattr(_httpx, "AsyncClient", lambda *a, **k: _Client())

    app = FastAPI()
    register_events_routes(app, runtime=object(), store=None, concierge=None, engine=None, gateway_token="gw")
    r = TestClient(app).post(
        "/api/events/box/poll",
        headers={"X-Gateway-Token": "gw"},
        json=ns._box_poll_body(_box_sub()),
    )
    assert r.status_code == 200, r.text
    (inv,) = posted
    assert ASK in inv["text"] and "file id is 77" in inv["text"]
    assert "MATCH or SKIP" not in inv["text"] and "job description" not in inv["text"].lower()
    assert "Shipped the eval harness." in inv["text"]
    assert inv["event"]["payload"]["standing_instruction"] is True


def test_standing_instruction_is_not_wrapped_in_the_generic_event_frame():
    """The generic integration frame says "reply with the content, not what you did". Stacked on a
    watcher's own instruction it talked the supervisor out of delegating: live, a new Box file
    produced an answer and no DM. Such an item must reach the agent with its own framing only."""
    from envelope import Envelope

    def _env(payload):
        return Envelope.from_dict(
            {
                "text": "A file 'x.txt' landed in Box. " + ASK,
                "source": {"type": "integration", "name": "box", "thread_id": "box:1"},
                "event": {"kind": "new_file", "payload": payload},
            }
        )

    plain = _env({"file_id": "1", "name": "x.txt"}).worker_input()
    standing = _env({"file_id": "1", "name": "x.txt", "standing_instruction": True}).worker_input()
    assert plain.startswith("A watched event just occurred")
    assert not standing.startswith("A watched event just occurred") and ASK in standing


# ── box/file_updated: watch ONE file for edits ─────────────────────────────────────────────────
EDIT_ASK = "when Box file 2543878139927 is edited, reply in the latest reminder's thread @mentioning who edited it"


def test_edit_watch_parses_and_asks_for_a_missing_file():
    import flowspec
    import triggers

    s = flowspec.resolve(EDIT_ASK)
    assert (s.event, s.config) == ("file_updated", {"file": "2543878139927"})
    assert flowspec.resolve("when a new file is added to Box folder 429994516382, tell me").event == "new_file"
    _row, problem = triggers.validate("box", "file_updated", {})
    assert "Box file id" in problem


def test_edit_watch_arms_natively_with_the_file_and_a_baseline(box_direct_env, monkeypatch):
    import box_direct

    seen = {}

    async def _cur(file_id, since, tok=None, quiet_secs=None):
        seen["quiet"] = quiet_secs
        return [{"id": file_id, "name": "notes.txt", "modified_at": "2026-10-22T10:00:00-07:00", "by": "A", "by_email": "a@x"}]

    monkeypatch.setattr(box_direct, "file_change_since", _cur)
    focf, store = _tools()
    reply = asyncio.run(
        focf.ainvoke({"agent": "cuga", "kind": "push", "prompt": EDIT_ASK, "source": "box", "event": "file_updated"})
    )
    assert "file 2543878139927 for edits" in reply, reply
    (sub,) = store.list()
    assert sub.event == "file_updated" and sub.config["file"] == "2543878139927"
    assert seen["quiet"] == 0, "arming must baseline even a fresh edit, not fire it"
    assert box_direct.load_since("file:2543878139927") == "2026-10-22T10:00:00-07:00"
    body = ns._box_poll_body(sub)
    assert body["kind"] == "file_updated" and body["file_id"] == "2543878139927"


def test_quiet_period_holds_back_an_edit_in_progress(monkeypatch):
    import datetime as dt
    from events import box_direct

    now = dt.datetime.now(dt.timezone.utc)

    def _client(modified):
        class _R:
            status_code = 200

            def json(self):
                return {"id": "7", "name": "n.txt", "modified_at": modified, "modified_by": {"name": "Ana", "login": "a@x"}}

        class _C:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, *a, **k):
                return _R()

        return _C

    fresh = (now - dt.timedelta(seconds=10)).isoformat()
    settled = (now - dt.timedelta(seconds=120)).isoformat()
    monkeypatch.setattr(box_direct.httpx, "AsyncClient", _client(fresh))
    assert asyncio.run(box_direct.file_change_since("7", None, tok="t", quiet_secs=60)) == []
    monkeypatch.setattr(box_direct.httpx, "AsyncClient", _client(settled))
    (got,) = asyncio.run(box_direct.file_change_since("7", None, tok="t", quiet_secs=60))
    assert got["by"] == "Ana" and got["by_email"] == "a@x"
    assert asyncio.run(box_direct.file_change_since("7", settled, tok="t", quiet_secs=60)) == []


def test_poller_reports_the_editor_with_the_users_instruction(monkeypatch, tmp_path):
    import httpx as _httpx
    from events import box_direct
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from events.app import register_events_routes

    posted = []

    async def _change(file_id, since, tok=None, quiet_secs=None):
        return [{"id": file_id, "name": "notes.txt", "modified_at": "2026-10-22T11:00:00-07:00", "by": "Anupama Murthi", "by_email": "a@x"}]

    async def _fetch(file_id, name="", tok=None):
        return {"kind": "text", "text": "Q4: shipped the eval harness.", "truncated": False, "bytes": 29}

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            posted.append(json)
            return _Resp()

    monkeypatch.setattr(box_direct, "file_change_since", _change)
    monkeypatch.setattr(box_direct, "fetch_content", _fetch)
    monkeypatch.setattr(box_direct, "_SINCE_FILE", str(tmp_path / "since.json"))
    monkeypatch.setattr(_httpx, "AsyncClient", lambda *a, **k: _Client())
    app = FastAPI()
    register_events_routes(app, runtime=object(), store=None, concierge=None, engine=None, gateway_token="gw")
    sub = _box_sub(event="file_updated", prompt=EDIT_ASK, config={"folder": "0", "file": "2543878139927"})
    r = TestClient(app).post("/api/events/box/poll", headers={"X-Gateway-Token": "gw"}, json=ns._box_poll_body(sub))
    assert r.status_code == 200, r.text
    (inv,) = posted
    assert "was edited by Anupama Murthi" in inv["text"] and EDIT_ASK in inv["text"]
    assert inv["event"]["kind"] == "file_updated"
    assert box_direct.load_since("file:2543878139927") == "2026-10-22T11:00:00-07:00"


def test_a_box_note_link_arms_an_edit_watch():
    import flowspec

    s = flowspec.resolve("when the Box note https://app.box.com/notes/2544100000001 is edited, reply in the thread")
    assert (s.event, s.config) == ("file_updated", {"file": "2544100000001"})


# ── box/file_changed + compound /automate ──────────────────────────────────────────────────────
NICK = (
    "/automate remind the reports to add their SIL highlights to the Box folder, and when someone "
    "adds or edits a file there, reply in the reminder's thread"
)


def test_folder_changes_marks_new_vs_edited_and_waits_for_quiet(monkeypatch):
    import datetime as dt
    from events import box_direct

    now = dt.datetime.now(dt.timezone.utc)
    iso = lambda s: (now - dt.timedelta(seconds=s)).isoformat()  # noqa: E731
    since = iso(600)
    entries = [
        {"type": "file", "id": "1", "name": "new.txt", "created_at": iso(300), "modified_at": iso(300), "modified_by": {"name": "A", "login": "a@x"}},
        {"type": "file", "id": "2", "name": "old.boxnote", "created_at": iso(9000), "modified_at": iso(200), "modified_by": {"name": "B", "login": "b@x"}},
        {"type": "file", "id": "3", "name": "typing.boxnote", "created_at": iso(9000), "modified_at": iso(5), "modified_by": {"name": "C", "login": "c@x"}},
        {"type": "file", "id": "4", "name": "untouched.txt", "created_at": iso(9000), "modified_at": iso(9000), "modified_by": {}},
        {"type": "folder", "id": "5", "name": "sub", "created_at": iso(100), "modified_at": iso(100)},
    ]

    class _R:
        status_code = 200

        def json(self):
            return {"entries": entries}

    class _C:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return _R()

    monkeypatch.setattr(box_direct.httpx, "AsyncClient", _C)
    got = asyncio.run(box_direct.folder_changes_since("9", since, tok="t", quiet_secs=60))
    assert [(g["id"], g["edited"], g["by"]) for g in got] == [("1", False, "A"), ("2", True, "B")]


def test_compound_card_lists_every_part_and_yes_runs_then_arms(monkeypatch, tmp_path):
    import box_direct
    from concierge import Concierge
    from agent_store import AgentStore
    from runtime import AgentStoreRuntime, AgentSpec
    from subscriptions import SubscriptionStore
    import principal as _pm

    monkeypatch.setenv("EVENTS_SCHEDULER", "native")
    monkeypatch.setenv("EVENTS_BOX_BACKEND", "direct")
    monkeypatch.setenv("BOX_FOLDER_ID", "429994516382")
    monkeypatch.setattr(box_direct, "_SINCE_FILE", str(tmp_path / "since.json"))

    async def _none(*a, **k):
        return []

    monkeypatch.setattr(box_direct, "folder_changes_since", _none)
    rt = AgentStoreRuntime(agent_store=AgentStore(":memory:"))
    rt.upsert_agent(AgentSpec(name="cuga", prompt="x", integrations=[]), scope=_pm.DEFAULT.agent_scope)
    ran = []

    async def _run(agent, thread, text, scope=None, deliver_to=None):
        ran.append(text)
        return "Reminder posted."

    monkeypatch.setattr(rt, "run", _run)
    store = SubscriptionStore(":memory:")
    cg = Concierge(rt, store=store, engine=None)
    card = asyncio.run(cg.run("web:t1", NICK))
    assert "Ready to arm 2 parts" in card
    assert "right away, once" in card and "file_changed (folder 429994516382)" in card
    assert store.list() == [] and ran == []  # nothing happens before yes
    reply = asyncio.run(cg.run("web:t1", "yes"))
    assert ran == [
        "This is ONE run of a task. Do this task ONCE, right now:\n"
        "Remind the reports to add their SIL highlights to the Box folder."
    ]
    assert "Done now: Reminder posted." in reply and "for new and edited files" in reply
    (sub,) = store.list()
    assert sub.event == "file_changed" and sub.config["folder"] == "429994516382"


def test_a_single_request_is_not_split():
    from concierge import _split_compound

    assert _split_compound("every 5 minutes check the build and tell me") == []
    assert _split_compound("remind the reports, and when someone adds a file, reply") == [
        "remind the reports",
        "when someone adds a file, reply",
    ]
