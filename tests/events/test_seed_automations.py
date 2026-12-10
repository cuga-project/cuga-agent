"""events/scripts/seed_automations.py — admin-armed automations from YAML.

Pins what would fail quietly: a row that routes to the wrong channel, a github watcher with no repo
(which would fire on every repo the webhook serves), and a cron seeded on the wrong clock.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

from cuga.backend.events import direct_events
from cuga.backend.events.principal import channel_origin
from cuga.backend.events.subscriptions import SubscriptionStore

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "seed_automations", ROOT / "events/scripts/seed_automations.py"
)
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)

EXAMPLE = ROOT / "events/examples/github_repo_activity/automations.yaml"
pytestmark = pytest.mark.unit

ENV = {
    "WATCH_REPO": "octo/demo",
    "REPORT_REPO": "octo/main",
    "POLL_REPO": "octo/upstream",
    "WATCH_CHANNEL_ID": "111",
    "NEWS_CHANNEL_ID": "222",
}


@pytest.fixture
def env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


def test_example_file_arms_four_watchers_one_poll_and_one_cron(env, tmp_path, monkeypatch):
    db = tmp_path / "e.db"
    monkeypatch.setenv("EVENTS_DB", str(db))
    assert seed.main([str(EXAMPLE)]) == 0
    store = SubscriptionStore(str(db))
    rows = {s.id: s for s in store.list()}
    assert set(rows) == {
        "watch-new-pr",
        "watch-new-issue",
        "watch-new-star",
        "watch-new-release",
        "poll-activity",
        "poll-stars",
        "daily-report",
    }
    assert channel_origin(rows["watch-new-pr"].thread_id) == ("discord", "111")
    assert channel_origin(rows["daily-report"].thread_id) == ("discord", "222")
    assert (
        rows["daily-report"].prompt.startswith("[repo-report]") and "octo/main" in rows["daily-report"].prompt
    )
    # the github watchers fire for their repo only
    assert [s.id for s in direct_events.match(store, "github", "new_star", repo="octo/demo")] == [
        "watch-new-star"
    ]
    assert direct_events.match(store, "github", "new_star", repo="octo/other") == []
    # re-running replaces, never duplicates
    assert seed.main([str(EXAMPLE)]) == 0
    assert len(store.list()) == 7
    assert seed.main([str(EXAMPLE), "--remove"]) == 0
    assert store.list() == []


def test_cron_is_seeded_on_the_service_clock_not_the_laptops(env, monkeypatch, tmp_path):
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setenv("EVENTS_DB", str(tmp_path / "e.db"))
    assert seed.main([str(EXAMPLE)]) == 0
    d = SubscriptionStore(str(tmp_path / "e.db")).get("daily-report")
    assert int(d.next_fire) % 86400 == 14 * 3600  # 14:00 UTC, whatever the seeding machine's zone


def test_missing_variables_refuse_to_seed(monkeypatch, capsys):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    assert seed.main([str(EXAMPLE), "--dry-run"]) == 2
    assert "WATCH_REPO" in capsys.readouterr().err


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "a", "kind": "github", "event": "new_pr", "agent": "x", "channel_id": "1"},  # no repo
        {"id": "a", "kind": "cron", "cron": "*/0 * * * *", "agent": "x", "channel_id": "1"},
        {"id": "a", "kind": "rss", "agent": "x", "channel_id": "1"},
        {"id": "a", "kind": "cron", "cron": "0 9 * * *", "agent": "x"},  # no channel
    ],
)
def test_bad_entries_are_refused(entry):
    with pytest.raises(ValueError):
        seed.build({"automations": [entry]})


def test_duplicate_ids_are_refused():
    e = {"id": "a", "kind": "cron", "cron": "0 9 * * *", "agent": "x", "channel_id": "1"}
    with pytest.raises(ValueError):
        seed.build({"automations": [e, dict(e)]})


def test_example_file_is_valid_yaml():
    assert yaml.safe_load(EXAMPLE.read_text())["automations"]


def test_poll_row_gets_a_delta_gate_that_survives_a_reseed(env, tmp_path, monkeypatch):
    db = str(tmp_path / "e.db")
    monkeypatch.setenv("EVENTS_DB", db)
    assert seed.main([str(EXAMPLE)]) == 0
    store = SubscriptionStore(db)
    p = store.get("poll-activity")
    assert (p.mode, p.backend, p.interval_seconds) == ("POLL", "native", 1800)
    assert p.prompt.startswith("[repo-watch]") and "octo/upstream" in p.prompt
    ws = store.get_watch_state("poll-activity")
    assert ws["kind"] == "threshold" and ws["baseline"] is None and 0 < ws["threshold"] < 1e-9
    # what the poll has seen must not be wiped by arming again (it would re-announce)
    ws["baseline"] = 1110.0
    store.set_watch_state(ws)
    assert seed.main([str(EXAMPLE)]) == 0
    assert store.get_watch_state("poll-activity")["baseline"] == 1110.0


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "p", "kind": "poll", "interval_seconds": 30, "agent": "x", "channel_id": "1"},
        {
            "id": "p",
            "kind": "poll",
            "interval_seconds": 600,
            "watch": {"kind": "vibes"},
            "agent": "x",
            "channel_id": "1",
        },
    ],
)
def test_bad_poll_entries_are_refused(entry):
    with pytest.raises(ValueError):
        seed.build({"automations": [entry]})


def test_a_changed_watch_starts_fresh(env, tmp_path, monkeypatch):
    db = str(tmp_path / "e.db")
    monkeypatch.setenv("EVENTS_DB", db)
    assert seed.main([str(EXAMPLE)]) == 0
    store = SubscriptionStore(db)
    ws = store.get_watch_state("poll-activity")
    ws.update(baseline=5.0, threshold=0.5)  # an older watch with another threshold
    store.set_watch_state(ws)
    assert seed.main([str(EXAMPLE)]) == 0
    ws = store.get_watch_state("poll-activity")
    assert ws["baseline"] is None and ws["threshold"] < 1e-9


def test_polls_carry_a_validated_precheck(env, tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_DB", str(tmp_path / "e.db"))
    assert seed.main([str(EXAMPLE)]) == 0
    p = SubscriptionStore(str(tmp_path / "e.db")).get("poll-activity")
    pc = p.config["precheck"]
    assert pc["app"] == "repo_pulse" and pc["tool"] == "activity" and pc["deliver"] == "tool"
    assert pc["args"] == {"repo": "octo/upstream", "minutes": 35}  # env filled, the int kept an int


def test_a_bad_precheck_is_refused_when_arming():
    e = {
        "id": "p",
        "kind": "poll",
        "interval_seconds": 600,
        "agent": "x",
        "channel_id": "1",
        "watch": {"kind": "threshold"},
        "precheck": {"app": "a", "tool": "t", "deliver": "tool"},
    }
    with pytest.raises(ValueError, match="value_path"):
        seed.build({"automations": [e]})


def test_a_cron_carries_its_prefetch_and_a_bad_one_is_refused():
    call = {"name": "weather", "app": "cuga_geo", "tool": "get_weather", "args": {"city": "NY"}}
    e = {"id": "c", "kind": "cron", "cron": "0 14 * * *", "agent": "x", "channel_id": "1", "prefetch": [call]}
    (sub,) = seed.build({"automations": [e]})
    assert sub.mode == "CRON" and sub.config == {"prefetch": [call]}
    with pytest.raises(ValueError, match="prefetch"):
        seed.build({"automations": [{**e, "prefetch": [{"name": "w", "app": "a"}]}]})


ALWAYS_ON = ROOT / "events/examples/always_on/automations.yaml"


def test_always_on_example_arms_twenty_automations(monkeypatch):
    for k in ("LABS", "PAPERS", "REPOS", "LIFE", "MARKETS", "BRIEF"):
        monkeypatch.setenv(f"{k}_CHANNEL_ID", "1")
    spec = seed._expand(yaml.safe_load(ALWAYS_ON.read_text()), set())
    subs = seed.build(spec)
    assert len(subs) == 20
    assert sum(s.mode == "POLL" for s in subs) == 12 and sum(s.mode == "CRON" for s in subs) == 8
