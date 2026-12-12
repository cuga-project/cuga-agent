"""Calendar cadences: "the 2nd Monday of every month at 9am" must arm a monthly schedule.

It used to parse as `0 9 * * *` — every day — so Nick's monthly reminder would have pinged his
reports daily. The native scheduler requires both day-of-month and day-of-week to match, so the
2nd Monday is `0 9 8-14 * 1`.
"""

import calendar
import datetime as dt
import os
import sys
import time

import pytest

_EVENTS = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "src", "cuga", "backend", "events")
)
if _EVENTS not in sys.path:
    sys.path.insert(0, _EVENTS)

import arming  # noqa: E402
import classify  # noqa: E402
import native_scheduler as ns  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text,cron",
    [
        ("on the 2nd Monday of every month at 9am, remind the reports", "0 9 8-14 * 1"),
        ("on the second monday of each month remind the team", "0 9 8-14 * 1"),
        ("the 1st Friday of the month at 4:30pm send the report", "30 16 1-7 * 5"),
        ("4th Wednesday of every month at 10am review", "0 10 22-28 * 3"),
        ("every Monday at 9:30am post the plan", "30 9 * * 1"),
        ("every friday send a digest", "0 9 * * 5"),
        ("on Mondays at 10am standup notes", "0 10 * * 1"),
        ("cron 0 9 8-14 * 1 remind the team", "0 9 8-14 * 1"),
        # unchanged behaviour
        ("every day at 9am send news", "0 9 * * *"),
        ("every weekday at 8am brief", "0 8 * * 1-5"),
    ],
)
def test_calendar_cadences_parse(text, cron):
    d = classify.decision(text)
    assert d["mode"] == "CRON", d
    assert d["cadence"] == {"cron": cron}


def test_intervals_and_bad_times_are_unchanged():
    assert classify.cadence_of("every 5 minutes check") == {"interval_seconds": 300}
    assert classify.cadence_of("every hour check") == {"interval_seconds": 3600}
    assert classify.cadence_of("at 25:00 every day ping") == {}
    assert classify.decision("what is the weather on monday")["mode"] == "NOW"


def test_second_monday_fires_only_on_second_mondays(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        t = calendar.timegm((2026, 10, 22, 12, 0, 0))
        seen = []
        for _ in range(12):
            t = ns.next_cron("0 9 8-14 * 1", t)
            d = dt.datetime.fromtimestamp(t, dt.timezone.utc)
            seen.append(d)
        assert all(d.weekday() == 0 and 8 <= d.day <= 14 and (d.hour, d.minute) == (9, 0) for d in seen)
        assert [d.month for d in seen] == [11, 12, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]  # once a month
        assert seen[0].date() == dt.date(2026, 11, 9)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_the_card_says_it_in_words_and_the_agent_never_sees_the_schedule(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        utter = "on the 2nd Monday of every month at 9am, remind the reports to add their highlights"
        assert arming.describe_trigger({"kind": "cron", "utterance": utter}) == (
            "the 2nd Monday of every month at 09:00 UTC (`0 9 8-14 * 1`)"
        )
        assert arming.compose_prompt(utter, "cron") == "Remind the reports to add their highlights."
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
