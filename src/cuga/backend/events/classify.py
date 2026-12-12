"""Deterministic trigger classifier — the dry-run baseline & eval oracle.

The *real* concierge classifies via LLM tool-calling (the events docs (ARCHITECTURE.md)). This module is a
dependency-free heuristic used for: (a) ``dry_run`` when no LLM is configured, and
(b) the acceptance eval's expected-label oracle. It is intentionally simple and
transparent — not a replacement for the LLM, a check on it.

Returns one of NOW | CRON | PUSH | POLL and a best-effort cadence/source.
"""

from __future__ import annotations

import re

# event verbs that imply a native app trigger (PUSH)
_PUSH = re.compile(
    r"\bwhen (a |an |someone |my |the )?\b|\bwhenever\b|\blands?\b|\barrives?\b|"
    r"\bopens?\b|\bis (opened|created|added|labeled|uploaded)\b|\bposts?\b",
    re.I,
)
# "only when it changes / crosses / moves / on a move" → POLL (an interval that emits on change).
# Verbs are restricted to change-signals so "when a PR opens"/"when it lands" stay PUSH.
_POLL = re.compile(
    r"\bonly (if|when)\b|\b(if|when) it (changes?|moves?|drops?|crosses?|rises?|"
    r"spikes?|jumps?|goes|hits)\b|\b(on|upon) a (move|change|dip|spike|jump|drop|"
    r"rise|swing)\b|\bwatch\b.*\b(change|move|>|<|%|threshold|drops?|rises?)\b|"
    r"\bnotify me (only|when)\b|"
    # "tell me only about new items" / "only if there are new ones": an interval that
    # emits only on NEW content is a POLL, not a plain CRON — the proven feed_watcher
    # misroute (armed CRON 3/3 on the dry-run planner, 2026-07-10).
    r"\bonly\b[^.]{0,40}\bnew\b",
    re.I,
)
# recurring clock words → CRON
_CRON = re.compile(
    r"\bevery\b|\bdaily\b|\bhourly\b|\bweekday\b|\beach (morning|day|week|friday|"
    r"monday|hour)\b|\bat \d{1,2}(:\d\d)?\s*(am|pm)?\b|\bcron\b|\bmonthly\b|"
    r"\bof (every|each|the|a) month\b|\bon (mon|tues|wednes|thurs|fri|satur|sun)days\b",
    re.I,
)

# native sources → (app, event) — GENERATED from the trigger registry (triggers.py), so a new
# trigger's phrases are picked up here automatically. Longer (more specific) phrases are tried
# first: "review request" must win over the generic "PRs" phrase. Legacy rss/webhook rows keep
# their old labels for the dry-run planner.
try:
    from .triggers import classifier_sources as _registry_sources
except ImportError:  # bare import (tests put the events dir on sys.path)
    from triggers import classifier_sources as _registry_sources  # type: ignore

_SOURCES = [(re.compile(rx, re.I), se) for rx, se in _registry_sources()]
_SOURCES += [
    (re.compile(r"\brss|blog|feed\b", re.I), ("rss", "new_item")),
    (re.compile(r"\bwebhook\b", re.I), ("webhook", "catch_webhook")),
]

# word-numbers: dictated/voice input says "every five minutes", not "every 5 minutes"
_NUM_WORDS = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "fifteen": 15,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
}
_NUM_RX = r"(\d+|" + "|".join(_NUM_WORDS) + r")"
_UNIT_SECS = {
    "second": 1,
    "sec": 1,
    "minute": 60,
    "min": 60,
    "hour": 3600,
    "hr": 3600,
    "day": 86400,
    "week": 604800,
}
_INTERVAL = re.compile(rf"every\s+{_NUM_RX}?\s*(second|sec|minute|min|hour|hr|day)s?\b", re.I)
_AT_TIME = re.compile(r"\bat\s+(\d{1,2})(?::(\d\d))?\s*(am|pm)?", re.I)
_WEEKDAY = re.compile(r"\bweekday|mon(day)?[- ]?(to|through|-)?[- ]?fri(day)?\b", re.I)
# a bounded run: "for one hour", "for 45 minutes", "for the next 2 days", "for an hour"
_TTL = re.compile(
    rf"\bfor\s+(?:the\s+next\s+)?{_NUM_RX}\s*"
    r"(second|sec|minute|min|hour|hr|day|week)s?\b",
    re.I,
)


def _num(tok: str | None) -> int:
    if not tok:
        return 1  # "every minute" / "every hour"
    tok = tok.lower()
    return int(tok) if tok.isdigit() else _NUM_WORDS.get(tok, 1)


def classify(text: str) -> str:
    """Heuristic NOW | CRON | PUSH | POLL. Order matters: POLL beats CRON when both match
    (a timer that emits only on change is POLL, not plain CRON)."""
    t = text or ""
    if _POLL.search(t):
        return "POLL"
    if _PUSH.search(t) and not _CRON.search(t):
        return "PUSH"
    if _CRON.search(t):
        return "CRON"
    return "NOW"


def source_of(text: str) -> tuple[str, str] | None:
    """Best-effort (app, event) for a PUSH utterance, else None.

    Two-stage, because phrase length alone is a fragile tiebreak: "when someone posts in #help on
    DISCORD" matched slack's channel-message phrase and discord's by one character. So when the
    utterance NAMES a platform explicitly, a trigger of that platform wins over any other app's
    match — an unambiguous signal beats a longer regex."""
    ranked = source_candidates(text)
    return ranked[0] if ranked else None


def _mask_emails(text: str) -> str:
    """Replace email addresses with a space, by scanning tokens rather than with a regex.

    This was `re.sub(r"[\\w.+-]+@[\\w.-]+\\.\\w+", " ", text)`. `re.sub` is UNANCHORED, so the engine
    retries the pattern at every position, and the local-part class can consume a long run before
    failing — quadratic on adversarial input, which CodeQL flags (py/polynomial-redos). The utterance
    comes from a chat message, so it is exactly the untrusted, unbounded string that matters.

    Splitting on whitespace is enough because an address never contains a space: each token is
    examined once, so the whole pass is linear. The `\\s+` split is a single quantifier with nothing
    to backtrack into.
    """
    s = text or ""
    if "@" not in s:  # the overwhelmingly common case, and free
        return s
    _EDGE = "(<[{\"'.,;:!?)>]}"
    out = []
    for part in re.split(r"(\s+)", s):
        # Punctuation around the address is NOT part of it — the old regex left "boss@corp.com."'s
        # trailing dot in place, so strip the edges, test the core, and put the edges back.
        core = part.strip(_EDGE)
        at = core.find("@")
        if 0 < at < len(core) - 1 and "." in core[at + 1 : -1]:
            head = part[: part.index(core)]
            out.append(head + " " + part[len(head) + len(core) :])
        else:
            out.append(part)
    return "".join(out)


def source_candidates(text: str) -> list[tuple[str, str]]:
    """ALL (app, event) candidates for a PUSH utterance, best first, deduped.

    ``source_of`` is this list's head. The full list is what the FlowSpec resolver needs: ONE
    distinct app among the hits means the trigger is unambiguous (armable without an LLM); several
    apps mean a genuine ambiguity the resolver must not guess through."""
    # Strip email ADDRESSES first — an address is an action recipient ("email me at me@gmail.com"),
    # never a trigger signal. Left in, the 'gmail' inside 'me@gmail.com' matched the gmail trigger and
    # a "when a PR opens … email me at …@gmail.com" mis-resolved to gmail/new_email (caught by the
    # verifier, 2026-07-19). Addresses don't help trigger detection, so masking them is safe.
    t = _mask_emails(text)
    # Drop the branch region ("… if <cond> A, otherwise B") before trigger matching. The trigger is
    # in the "when <trigger>" clause; branch-condition words pollute it — "if it MENTIONS urgent"
    # matched github/new_gh_mention and a gmail branch flow went ambiguous (verifier-adjacent, 2026-07-20).
    t = re.sub(r"\bif\b.*", " ", t, flags=re.IGNORECASE | re.DOTALL)
    hits = [se for rx, se in _SOURCES if rx.search(t)]
    named = [se for se in hits if re.search(rf"\b{re.escape(se[0])}\b", t, re.I)]
    out: list[tuple[str, str]] = []
    for se in named + hits:
        if se not in out:
            out.append(se)
    return out


def ttl_of(text: str) -> int | None:
    """Bounded-run TTL in seconds ("… for one hour" → 3600), else None.

    The AP schedule piece has no end-date, so a TTL can only be honored on OUR side: the arm
    path stores expires_at and /invoke deletes the flow on its first tick past the deadline.
    Guard: the TTL phrase must not BE the cadence phrase ("check every hour" has no TTL)."""
    m = _TTL.search(text or "")
    if not m:
        return None
    iv = _INTERVAL.search(text or "")
    if iv and iv.start() <= m.start() < iv.end():
        return None  # "for" overlapped the cadence match — not a bound
    n, unit = _num(m.group(1)), m.group(2).lower()
    return n * _UNIT_SECS.get(unit, 60)


# Calendar cadences the clock-time rule above can't express. The native scheduler requires BOTH
# day-of-month AND day-of-week to match (see native_scheduler._matches), so "the 2nd Monday" is
# simply "a Monday whose date is 8-14": `0 9 8-14 * 1`.
_DAYS = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")
_DAY_RX = "(" + "|".join(_DAYS) + ")"
_ORDINAL = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}
_NTH_WEEKDAY = re.compile(
    rf"\b(first|1st|second|2nd|third|3rd|fourth|4th)\s+{_DAY_RX}\s+(?:of\s+)?(?:every|each|the|a)\s+month\b",
    re.I,
)
# "every Monday", "each Friday", "on Mondays" — recurring. A bare "on Monday" stays one-off.
_NAMED_DAY = re.compile(rf"\b(?:(?:every|each)\s+{_DAY_RX}s?|on\s+{_DAY_RX}s)\b", re.I)
# a literal 5-field expression the user typed: "cron 0 9 8-14 * 1"
_CRON_LITERAL = re.compile(r"\bcron\s+((?:[\d*/,\-]+\s+){4}[\d*/,\-]+)", re.I)
DEFAULT_CLOCK = (9, 0)  # a calendar cadence with no time runs at 9:00


def _clock(text: str):
    """(hour, minute) from "at 9am" / "at 14:30"; None when absent; "bad" when impossible."""
    at = _AT_TIME.search(text or "")
    if not at:
        return None
    hour, minute = int(at.group(1)), int(at.group(2) or 0)
    ampm = (at.group(3) or "").lower()
    if ampm:  # 12-hour clock: 12am → 0, 12pm → 12, 9pm → 21
        valid = 1 <= hour <= 12
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    else:
        valid = hour <= 23
    return (hour, minute) if valid and minute <= 59 else "bad"


def cadence_of(text: str) -> dict:
    """Best-effort {'interval_seconds': n} or {'cron': '...'} for CRON/POLL, else {}.

    Precedence: a literal cron expression; a NUMBERED interval ("every 5 minutes"); a calendar
    cadence ("the 2nd Monday of every month", "every Monday"), at 9:00 unless a time is given; an
    anchored time ("every day at 9am" — the unit-only 'every day' must NOT eat the 9am); then a
    unit-only interval ("every hour" → 3600)."""
    t = text or ""
    lit = _CRON_LITERAL.search(t)
    if lit:
        return {"cron": " ".join(lit.group(1).split())}
    m = _INTERVAL.search(t)
    if m and m.group(1):
        return {"interval_seconds": _num(m.group(1)) * _UNIT_SECS.get(m.group(2).lower(), 60)}
    clock = _clock(t)
    # an impossible time ("at 25:00", "at 13pm", "at 9:75") gets no cadence at all, rather than
    # falling back to an interval and running at a time nobody asked for
    if clock == "bad":
        return {}
    hour, minute = clock or DEFAULT_CLOCK
    nth = _NTH_WEEKDAY.search(t)
    if nth:
        n, dow = _ORDINAL[nth.group(1).lower()], _DAYS.index(nth.group(2).lower())
        return {"cron": f"{minute} {hour} {7 * n - 6}-{7 * n} * {dow}"}
    day = _NAMED_DAY.search(t)
    if day and not _WEEKDAY.search(t):
        name = (day.group(1) or day.group(2)).lower()
        return {"cron": f"{minute} {hour} * * {_DAYS.index(name)}"}
    if clock:
        dow = "1-5" if _WEEKDAY.search(t) else "*"
        return {"cron": f"{minute} {hour} * * {dow}"}
    if m:
        return {"interval_seconds": _num(None) * _UNIT_SECS.get(m.group(2).lower(), 60)}
    return {}


def describe_cron(expr: str) -> str:
    """Plain words for the cron shapes cadence_of produces; the raw expression otherwise.
    Times are in the scheduler's own time zone (this process's), which is UTC on Code Engine
    unless TZ is set on the events service."""
    import time as _time

    try:
        mn, hr, dom, mon, dow = expr.split()
        at = f"{int(hr):02d}:{int(mn):02d} {_time.strftime('%Z') or 'server time'}"
    except ValueError:
        return f"`{expr}`"
    nths = {"1-7": "1st", "8-14": "2nd", "15-21": "3rd", "22-28": "4th"}
    if mon == "*" and dow.isdigit() and int(dow) < 7:
        day = _DAYS[int(dow)].capitalize()
        if dom in nths:
            return f"the {nths[dom]} {day} of every month at {at}"
        if dom == "*":
            return f"every {day} at {at}"
    if mon == "*" and dom == "*" and dow == "*":
        return f"every day at {at}"
    if mon == "*" and dom == "*" and dow == "1-5":
        return f"every weekday at {at}"
    return f"`{expr}`"


def decision(text: str) -> dict:
    """Full heuristic decision for dry-run: {mode, source, event, cadence}."""
    mode = classify(text)
    out: dict = {"mode": mode}
    if mode == "PUSH":
        se = source_of(text)
        if se:
            out["source"], out["event"] = se
    if mode in ("CRON", "POLL"):
        out["cadence"] = cadence_of(text)
    return out
