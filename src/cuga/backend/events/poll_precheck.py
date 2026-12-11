"""POLL pre-check — the change decision made in CODE, before any LLM runs.

A plain POLL wakes the agent on every tick and asks it to call a tool and echo a comparable
``<<SIGNAL …>>`` line; ``poll_state`` then decides from that line whether anything changed. That
puts the LLM in charge of the one number that gates delivery. Observed live (gpt-oss-120b, a GitHub
activity poll every 30 minutes): the model sometimes skipped the tool and invented a post ("New PR
#42 … by @alice"), wrote its change keys differently on every run, or emitted ``0`` after a failed
call — and each of those went straight through the gate. It also cost one agent run per tick on
days when nothing happened.

A subscription can instead declare a pre-check in ``config["precheck"]``::

    {"app": "repo_pulse", "tool": "activity",           # the registry tool CUGA core calls
     "args": {"repo": "o/r", "minutes": 35},
     "value_path": "activity_cursor",                    # comparable value in the tool's data
     "lines_path": "lines",                              # what to post when it changed (deliver=tool)
     "deliver": "tool"}                                  # tool: post lines_path, no LLM at all
                                                         # agent: wake the agent with the tool data

Each tick the events service calls the tool through CUGA core's ``POST /run/tool`` (no LLM), reads
the value at ``value_path``, and lets ``poll_state.decide`` compare it with the stored watch state:

  * the tool failed      → an ``error`` run; state untouched; nothing posted
  * no change            → a ``nochange`` run; no LLM, nothing posted
  * changed, deliver=tool  → the text at ``lines_path`` is posted as is; no LLM
  * changed, deliver=agent → the agent runs once with the tool's data in its prompt, and its answer
                             is posted without a second gate (the decision is already made)

A ``semantic`` watch (``watch: {kind: semantic}``) asks whether the watched CONTENT changed in a
way that may matter (change_detect.py). Its source is a registry tool (``app``/``tool``) or a ``url``
fetched with a conditional GET. Cheap checks run first, cheapest first, and the agent runs only when a
change gets past all of them::

    "url": "https://example.com/terms",                   # or app/tool/args
    "deliver": "agent",                                   # agent: judge + write; tool: post the diff
    "goal": "material changes to data retention",         # what matters (else the poll's prompt)
    "detect": {"select": "main", "drop": [".promo"],      # page part to watch, noise to drop
               "path": "items", "ignore": ["fetched_at"], # JSON part to watch, fields to drop
               "mask": ["timestamps", "session_ids"],     # presets, or the poll's own regex
               "fields": {"price": {"css": ".price", "move_pct": 0.03}},
               "near_duplicate": 3,                       # opt-in: SimHash bits for an edited block
               "embedding": true, "embedding_threshold": 0.97}   # opt-in: local embeddings

  source 304 → hash same → no field moved → only edits, all near-duplicate → all reworded: each ends
  the poll with no LLM (``nochange``, the ending check logged). Otherwise ``changed``: the agent gets
  the goal, its previous summary and only the changed blocks, and must quote its evidence.

Pure helpers (``dig``, ``unwrap``, ``render``, ``decide``) are I/O-free for unit tests; ``call_tool``
and ``change_detect.fetch_url`` are the network calls.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, NamedTuple

try:
    from . import change_detect as _cd
    from . import poll_state as _ps
except ImportError:  # flat load (offline tests)
    import change_detect as _cd  # type: ignore
    import poll_state as _ps  # type: ignore

DELIVER_MODES = ("tool", "agent")
SEMANTIC = "semantic"


class PrecheckError(Exception):
    """The tool could not be called, or did not return what the spec names. Never a change."""


class Outcome(NamedTuple):
    status: str  # "error" | "nochange" | "changed"
    reason: str
    state: dict | None  # the next watch state to persist (None: keep the stored one)
    data: Any  # the tool's data (None on error)
    text: str  # what to post (deliver=tool) or to log
    check: str = ""  # the check that ended the poll, or the last one a change passed (for the log)
    gate: Any = None  # semantic watch: the change_detect.Gate (changes, for checking the agent's quotes)


def validate(spec: dict, watch_kind: str | None = None) -> list[str]:
    """Problems with a pre-check spec ([] when it is usable). Used when arming, so a bad spec is
    refused up front instead of failing on every tick. A ``semantic`` watch compares the whole
    content, so it needs no ``value_path``; its source is ``app``/``tool`` or a ``url``."""
    problems = []
    if not isinstance(spec, dict):
        return ["precheck must be a mapping"]
    semantic = watch_kind == SEMANTIC
    if semantic and spec.get("url") is not None:
        url = str(spec.get("url") or "")
        if not url.startswith(("http://", "https://")):
            problems.append("precheck.url must start with http:// or https://")
        if spec.get("app") or spec.get("tool"):
            problems.append("precheck takes a url or an app/tool, not both")
    else:
        for key in ("app", "tool") if semantic else ("app", "tool", "value_path"):
            if not str(spec.get(key) or "").strip():
                problems.append(f"precheck.{key} is required" + (" (or precheck.url)" if semantic else ""))
    if spec.get("url") is not None and not semantic:
        problems.append("precheck.url needs watch.kind semantic")
    if semantic:
        problems += _validate_detect(spec.get("detect"))
        if spec.get("goal") is not None and not isinstance(spec.get("goal"), str):
            problems.append("precheck.goal must be text")
    args = spec.get("args")
    if args is not None and not isinstance(args, dict):
        problems.append("precheck.args must be a mapping")
    mode = spec.get("deliver") or "tool"
    if mode not in DELIVER_MODES:
        problems.append(f"precheck.deliver must be one of {', '.join(DELIVER_MODES)}")
    if mode == "tool" and not semantic and not str(spec.get("lines_path") or "").strip():
        problems.append("precheck.lines_path is required when deliver is tool")
    return problems


def _validate_detect(d: Any) -> list[str]:
    if d is None:
        return []
    if not isinstance(d, dict):
        return ["precheck.detect must be a mapping"]
    p = []
    known = {"select", "drop", "path", "ignore", "sort_lists", "mask", "fields", "near_duplicate", "embedding",
             "embedding_threshold", "max_pairs"}  # fmt: skip
    for k in d:
        if k not in known:
            p.append(f"precheck.detect.{k} is not a known option ({', '.join(sorted(known))})")
    for k in ("select", "path"):
        if d.get(k) is not None and not (isinstance(d[k], str) and d[k].strip()):
            p.append(f"precheck.detect.{k} must be text")
    for k in ("drop", "ignore", "mask"):
        v = d.get(k)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) and x for x in v)):
            p.append(f"precheck.detect.{k} must be a list of text")
    for m in d.get("mask") or []:
        if isinstance(m, str) and m not in _cd.MASKS:
            try:
                re.compile(m)
            except re.error:
                p.append(
                    f"precheck.detect.mask {m!r} is not a preset ({', '.join(_cd.MASKS)}) or a valid regex"
                )
    if d.get("select"):
        try:
            _cd._soup("<p></p>").select(d["select"])
        except Exception:  # noqa: BLE001
            p.append(f"precheck.detect.select {d['select']!r} is not a valid CSS selector")
    for k in ("sort_lists", "embedding"):
        if d.get(k) is not None and not isinstance(d[k], bool):
            p.append(f"precheck.detect.{k} must be true or false")
    nd = d.get("near_duplicate")
    if nd is not None and (isinstance(nd, bool) or not isinstance(nd, int) or not 0 <= nd <= 32):
        p.append("precheck.detect.near_duplicate must be a whole number of bits from 0 to 32")
    thr = d.get("embedding_threshold")
    if thr is not None and (isinstance(thr, bool) or not isinstance(thr, (int, float)) or not 0 < thr <= 1):
        p.append("precheck.detect.embedding_threshold must be a number in (0, 1]")
    mp = d.get("max_pairs")
    if mp is not None and (isinstance(mp, bool) or not isinstance(mp, int) or mp < 1):
        p.append("precheck.detect.max_pairs must be a whole number >= 1")
    f = d.get("fields")
    if f is not None:
        if not isinstance(f, dict) or not f:
            p.append("precheck.detect.fields must be a non-empty mapping of name → path/css/regex")
        else:
            for name, spec in f.items():
                if isinstance(spec, str) and spec.strip():
                    continue
                if not isinstance(spec, dict) or not any(spec.get(k) for k in ("path", "css", "regex", "at")):
                    p.append(f"precheck.detect.fields.{name} needs a path, css or regex")
                    continue
                if spec.get("regex"):
                    try:
                        re.compile(spec["regex"])
                    except re.error:
                        p.append(f"precheck.detect.fields.{name}.regex is not a valid regex")
                for k in ("min_change", "move_pct"):
                    v = spec.get(k)
                    if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
                        p.append(f"precheck.detect.fields.{name}.{k} must be a number >= 0")
    return p


def dig(obj: Any, path: str) -> Any:
    """``a.b.0.c`` into nested dicts/lists. Raises PrecheckError when a step is missing.

    A ``*`` step maps the rest of the path over every element of a list, so ``items.*.link`` turns
    a feed's items into the list of their links (an identity watch's keys). Elements that lack the
    rest of the path are skipped; only a non-list at the ``*`` step is an error.
    """
    parts = [p for p in str(path or "").split(".") if p]
    cur = obj
    for i, part in enumerate(parts):
        if part == "*":
            if not isinstance(cur, list):
                raise PrecheckError(f"the tool result has no list at {path!r} (stopped at '*')")
            rest = ".".join(parts[i + 1 :])
            out = []
            for el in cur:
                try:
                    out.append(dig(el, rest))
                except PrecheckError:
                    continue
            return out
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            raise PrecheckError(f"the tool result has no {path!r} (stopped at {part!r})")
    return cur


def unwrap(raw: Any) -> Any:
    """The tool's DATA from whatever the registry returned.

    Registry results arrive as a dict, a JSON string, or a list of MCP text contents; many tool
    servers (cuga-apps among them) also wrap their payload as ``{"ok": bool, "data": …}``. An
    ``ok: false`` envelope is an error, not data.
    """
    val = raw
    if isinstance(val, dict) and "result" in val and len(val) == 1:
        val = val["result"]
    if isinstance(val, list) and val and all(isinstance(x, dict) and "text" in x for x in val):
        val = "".join(str(x["text"]) for x in val)
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError:
            return val
    if isinstance(val, dict) and "ok" in val and ("data" in val or "error" in val):
        if not val.get("ok"):
            raise PrecheckError(str(val.get("error") or "the tool reported ok: false"))
        return val.get("data")
    return val


def render(data: Any, lines_path: str) -> str:
    """The post for deliver=tool: a list of lines joined by newlines, or a string as is."""
    val = dig(data, lines_path)
    if isinstance(val, list):
        return "\n".join(str(x) for x in val if str(x).strip())
    return str(val)


def only_new(data: Any, value_path: str, seen: set[str]) -> Any:
    """``data`` with the list at the ``*`` step of ``value_path`` cut to the elements whose key is
    not in ``seen``. Unchanged when the path has no ``*`` or does not resolve. Pure."""
    parts = [p for p in str(value_path or "").split(".") if p]
    if "*" not in parts:
        return data
    i = parts.index("*")
    head, rest = parts[:i], ".".join(parts[i + 1 :])

    def keep(el: Any) -> bool:
        try:
            return str(dig(el, rest)) not in seen
        except PrecheckError:
            return False

    def cut(node: Any, steps: list[str]) -> Any:
        if not steps:
            return [el for el in node if keep(el)] if isinstance(node, list) else node
        step, more = steps[0], steps[1:]
        if isinstance(node, dict) and step in node:
            return {**node, step: cut(node[step], more)}
        if isinstance(node, list) and step.isdigit() and int(step) < len(node):
            out = list(node)
            out[int(step)] = cut(node[int(step)], more)
            return out
        return node

    return cut(data, head)


# ── SEMANTIC watch: cheap checks before the agent (change_detect.py), state in watch_state ──────
def _semantic_state(ws: dict, st: dict, now: float) -> dict:
    state = dict(ws or {})
    state.update(updated_at=now, seen_keys=[], last_result=_cd.dump_state(st))
    return state


def _decide_semantic(spec: dict, ws: dict, data: Any, now: float, source: dict | None = None) -> Outcome:
    prev = _cd.load_state((ws or {}).get("last_result") or "")
    g = _cd.evaluate(spec.get("detect"), prev, data, now, source=source)
    reason = g.reason + (f" [{'; '.join(g.notes)}]" if g.notes else "")
    state = _semantic_state(ws, g.state, now)
    if g.verdict != "changed":
        return Outcome("nochange", reason, state, data, "", g.check, g)
    if (spec.get("deliver") or "tool") == "tool":
        return Outcome("changed", reason, state, data, _cd.post_lines(g), g.check, g)
    return Outcome("changed", reason, state, _cd.for_agent(g, str(spec.get("goal") or "")), "", g.check, g)


def decide(spec: dict, ws: dict, data: Any, now: float) -> Outcome:
    """Compare the tool's value with the stored watch state. Pure.

    Identity watches (new keys) record quietly on their first tick, the way a threshold watch only
    sets its baseline: without this, the first tick of a feed watch would post every item already in
    the feed. Identity never uses ``baseline``, so it marks "primed" there (no schema change).
    A ``semantic`` watch runs the cheap content checks (``_decide_semantic``).

    When the value path maps over a list (``items.*.link``) and the agent writes the post, the agent
    gets only the NEW elements of that list, not the whole feed it would otherwise re-report.
    """
    if (ws or {}).get("kind") == SEMANTIC:
        return _decide_semantic(spec, ws, data, now)
    value = dig(data, spec["value_path"])
    signal = {"keys": value} if isinstance(value, list) else {"value": value}
    seen_before = {str(k) for k in ((ws or {}).get("seen_keys") or [])}
    dec = _ps.decide(ws, signal, now)
    if (ws or {}).get("kind") == "identity" and (ws or {}).get("baseline") is None:
        state = dict(dec.state)
        state["baseline"] = 1.0
        n = len(value) if isinstance(value, list) else int(value is not None)
        return Outcome("nochange", f"first tick: recorded {n} item(s)", state, data, "", "first")
    if not dec.changed:
        return Outcome("nochange", dec.reason, dec.state, data, "", "value")
    mode = spec.get("deliver") or "tool"
    if mode == "agent":
        data = only_new(data, spec["value_path"], seen_before)
    text = render(data, spec["lines_path"]) if mode == "tool" else ""
    if mode == "tool" and not text.strip():
        # The value moved but the tool has nothing to show (e.g. a closed issue was reopened, or
        # the event fell outside the tool's window). Keep the new baseline; post nothing — an empty
        # or "nothing new" post is noise, not news.
        return Outcome("nochange", f"{dec.reason}; moved, nothing to post", dec.state, data, "", "value")
    return Outcome("changed", dec.reason, dec.state, data, text, "value")


def _function_name(app: str, tool: str) -> str:
    return tool if tool.startswith(f"{app}_") else f"{app}_{tool}"


async def call_tool(base: str, token: str, app: str, tool: str, args: dict, timeout: float = 60.0) -> Any:
    """Call one registry tool through CUGA core's ``POST /run/tool`` and return its DATA."""
    import httpx

    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Gateway-Token"] = token
    # Core's /run/tool caps the registry call at its own default (60 s) unless told otherwise; pass
    # ours, a little shorter, so a slow tool (many API calls on a first tick) answers before we hang up.
    body = {
        "app": app,
        "tool": _function_name(app, tool),
        "args": args or {},
        "timeout": max(1.0, timeout - 5),
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{base.rstrip('/')}/run/tool", headers=headers, json=body)
    except Exception as e:  # noqa: BLE001 — transport errors carry an empty str() at times
        raise PrecheckError(f"cannot reach CUGA /run/tool: {type(e).__name__}: {e or '(no detail)'}") from e
    if r.status_code != 200:
        raise PrecheckError(f"CUGA /run/tool HTTP {r.status_code}: {r.text[:200]}")
    payload = r.json() or {}
    if not payload.get("ok"):
        raise PrecheckError(str(payload.get("error") or "CUGA /run/tool failed"))
    return unwrap(payload.get("result"))


async def run(
    spec: dict, ws: dict, *, base: str, token: str, now: float, timeout: float | None = None
) -> Outcome:
    """One pre-check tick: call the tool, then decide. Never raises; a failure is an ``error``."""
    if timeout is None:
        timeout = float(os.environ.get("EVENTS_PRECHECK_TIMEOUT", "60"))
    try:
        if (ws or {}).get("kind") == SEMANTIC:
            return await _run_semantic(spec, ws, base=base, token=token, now=now, timeout=timeout)
        data = await call_tool(base, token, spec["app"], spec["tool"], dict(spec.get("args") or {}), timeout)
        return decide(spec, ws, data, now)
    except PrecheckError as e:
        return Outcome("error", str(e), None, None, f"pre-check failed: {e}", "error")
    except Exception as e:  # noqa: BLE001 — a malformed result must not take the scheduler down
        return Outcome("error", f"{type(e).__name__}: {e}", None, None, f"pre-check failed: {e}", "error")


async def _run_semantic(
    spec: dict, ws: dict, *, base: str, token: str, now: float, timeout: float
) -> Outcome:
    """Fetch (a conditional GET for a url: 304 ends the poll), then the checks in a worker thread
    (HTML parsing and a local embedding are CPU work; keep the event loop free)."""
    import asyncio

    source = None
    if spec.get("url"):
        prev = _cd.load_state((ws or {}).get("last_result") or "")
        got = await _cd.fetch_url(
            str(spec["url"]),
            etag=prev.get("etag", ""),
            last_modified=prev.get("last_modified", ""),
            timeout=timeout,
        )
        if got["status"] == 304:
            st = {**prev, "checked_at": now}
            return Outcome(
                "nochange", "source: 304 not modified", _semantic_state(ws, st, now), None, "", "source"
            )
        data, source = got["data"], {"etag": got["etag"], "last_modified": got["last_modified"]}
    else:
        data = await call_tool(base, token, spec["app"], spec["tool"], dict(spec.get("args") or {}), timeout)
    return await asyncio.to_thread(_decide_semantic, spec, ws, data, now, source)


# ── PREFETCH: code fetches, the agent only writes ───────────────────────────────────────────────
# A CRON (or any fire) can declare ``config["prefetch"]``: a list of tool calls CUGA makes in CODE
# before the agent wakes, each result unwrapped and trimmed, then handed to the agent as data:
#
#     [{"name": "papers", "app": "cuga_knowledge", "tool": "hf_daily_papers",
#       "args": {"topics": ["agent"]}, "max_items": 5, "max_chars": 400}, ...]
#
# Observed live: an agent asked to call five tools and write a digest wrote code that mis-parsed the
# wrapped results and reported "no items", printed a raw dict, or returned an unfilled template.
# Fetching in code removes that whole class of failure; the model only turns data into prose.
PREFETCH_MAX_CALLS = 8


def today_line(now: float | None = None) -> str:
    """The date for an agent that is handed data: a model has no clock, and one asked for "this
    weekend" on a Monday wrote "Today (Saturday)". Uses EVENTS_TZ (default America/New_York)."""
    import datetime as _dt
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(os.environ.get("EVENTS_TZ") or "America/New_York")
    t = _dt.datetime.fromtimestamp(now, tz) if now is not None else _dt.datetime.now(tz)
    sat = t + _dt.timedelta(days=(5 - t.weekday()) % 7)
    sun = sat + _dt.timedelta(days=1)
    return (
        f"Today is {t:%A %d %B %Y}, {t:%H:%M} {t.tzname()}. "
        f"The coming weekend is Saturday {sat:%d %B} and Sunday {sun:%d %B}."
    )


def validate_prefetch(calls: Any) -> list[str]:
    """Problems with a prefetch list ([] when usable)."""
    if not isinstance(calls, list) or not calls:
        return ["prefetch must be a non-empty list"]
    if len(calls) > PREFETCH_MAX_CALLS:
        return [f"prefetch allows at most {PREFETCH_MAX_CALLS} calls"]
    problems, names = [], set()
    for i, c in enumerate(calls):
        if not isinstance(c, dict):
            problems.append(f"prefetch[{i}] must be a mapping")
            continue
        for key in ("name", "app", "tool"):
            if not str(c.get(key) or "").strip():
                problems.append(f"prefetch[{i}].{key} is required")
        if c.get("args") is not None and not isinstance(c.get("args"), dict):
            problems.append(f"prefetch[{i}].args must be a mapping")
        if c.get("name") in names:
            problems.append(f"prefetch name {c.get('name')!r} appears twice")
        names.add(c.get("name"))
    return problems


def slim(data: Any, max_items: int = 10, max_chars: int = 600) -> Any:
    """``data`` with every list cut to ``max_items`` and every string to ``max_chars``. Pure."""
    if isinstance(data, dict):
        return {k: slim(v, max_items, max_chars) for k, v in data.items()}
    if isinstance(data, list):
        return [slim(v, max_items, max_chars) for v in data[:max_items]]
    if isinstance(data, str) and len(data) > max_chars:
        return data[:max_chars] + "…"
    return data


async def prefetch(calls: list[dict], *, base: str, token: str, timeout: float | None = None) -> dict:
    """Run each call through core's /run/tool, one after another (some APIs refuse bursts).
    Returns {name: data} with a failed call as {"error": "..."}. Never raises."""
    if timeout is None:
        timeout = float(os.environ.get("EVENTS_PRECHECK_TIMEOUT", "60"))
    out: dict[str, Any] = {}
    for c in calls:
        name = str(c.get("name"))
        try:
            data = await call_tool(base, token, c["app"], c["tool"], dict(c.get("args") or {}), timeout)
            out[name] = slim(data, int(c.get("max_items") or 10), int(c.get("max_chars") or 600))
        except Exception as e:  # noqa: BLE001 — one failed section must not sink the digest
            out[name] = {"error": str(e)[:300] or type(e).__name__}
    return out
