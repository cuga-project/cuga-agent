"""Turn a chat poll's first agent run into a code check (a pre-check), when it is safe to.

A poll armed in chat has no pre-check: the agent fetches the data on every tick, and code only reads
the ``<<SIGNAL …>>`` line it writes (poll_state.py). So the LLM runs on every tick, quiet or not.

After the FIRST agent run of such a poll, CUGA core reports which tools the run called (``/run``
with ``record_tool_calls``). If the run made exactly ONE tool call, and that call is simple and safe
to repeat, this module turns it into the poll's pre-check:

    1. eligible   exactly one call, it succeeded, the tool name reads as read-only (get, list,
                  search, fetch, …, and no create / send / delete / …), and no argument holds a
                  date or time that would go stale
    2. replay     code makes the same call once through ``/run/tool``; it must succeed
    3. compare    pick the comparison from the replayed data:
                    threshold  the path whose number equals the value the agent reported
                    identity   the list field whose values match the keys the agent reported
                    fuzzy      a semantic watch, with the poll's prompt as its goal
    4. switch     write the pre-check into the subscription and seed the watch state from the
                  replayed data, so the next tick is a code check (quiet until something changes)

Anything that fails a step leaves the poll on the agent path for that tick. One agent run is a
small sample (the agent may skip the tool, or add a second call, on one run and not the next), so
compile is tried again after the next ``MAX_TRIES - 1`` agent runs; after that the refusal is
final and kept on the subscription, so it is not retried every tick. A compiled pre-check that keeps failing (``REVERT_AFTER`` errors in a row)
is removed again, and the poll goes back to the agent path.

A chain of calls is never compiled: a later call that uses an earlier result (search, then fetch
the top hit) can quietly watch the wrong thing when it is replayed.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

try:
    from . import poll_precheck as _pp
    from . import poll_state as _ps
except ImportError:  # flat load (offline tests)
    import poll_precheck as _pp  # type: ignore
    import poll_state as _ps  # type: ignore

REVERT_AFTER = 3  # compiled pre-check errors in a row before the poll goes back to the agent
MAX_TRIES = 3  # agent runs that may be tried for compile before the refusal is final
FINAL = ("compiled", "refused", "reverted")  # compile is not tried again in these states


def should_try(config: dict | None) -> bool:
    """Whether a poll with this config should be tried for compile after its agent run."""
    config = config or {}
    return not config.get("precheck") and (config.get("compiled") or {}).get("status") not in FINAL


_WORDS = re.compile(r"[a-z]+")
_READ = {
    "get", "list", "search", "fetch", "read", "query", "find", "lookup", "show", "describe",
    "check", "status", "quote", "price", "prices", "feed", "feeds", "top", "latest", "trending",
    "news", "info", "details", "count", "stats", "summary", "weather", "forecast", "papers",
    "activity", "issues", "releases", "repo", "repos", "stars", "rate", "rates",
}  # fmt: skip
_WRITE = {
    "create", "send", "post", "delete", "remove", "update", "write", "add", "set", "publish",
    "comment", "reply", "merge", "close", "open", "submit", "upload", "edit", "move", "archive",
    "assign", "invite", "approve", "reject", "pay", "transfer", "book", "cancel", "run", "execute",
    "trigger", "deploy", "start", "stop", "restart", "kill",
}  # fmt: skip
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b\d{2}:\d{2}\b")
_TIME_WORDS = re.compile(r"\b(today|yesterday|tomorrow|now|this (week|month|morning|evening))\b", re.I)


def _words(name: str) -> set[str]:
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", name or "")  # camelCase → camel case
    return set(_WORDS.findall(spaced.lower()))


def read_only(tool: str) -> bool:
    """A tool is safe to replay when its name has a read word and no write word."""
    w = _words(tool)
    return bool(w & _READ) and not (w & _WRITE)


def stale_arg(args: Any) -> str:
    """The first argument value that names a date, a clock time or a relative day ('' when none):
    replayed next week, it would ask for the wrong window."""
    stack = [("", args)]
    while stack:
        path, v = stack.pop()
        if isinstance(v, dict):
            stack.extend((f"{path}.{k}" if path else str(k), x) for k, x in v.items())
        elif isinstance(v, list):
            stack.extend((f"{path}[{i}]", x) for i, x in enumerate(v))
        elif isinstance(v, str) and (_DATE.search(v) or _TIME_WORDS.search(v)):
            return f"{path}={v!r}"
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and 1_000_000_000 <= v <= 4_000_000_000:
            return f"{path}={v} (looks like a timestamp)"
    return ""


def distinct_calls(calls: list) -> list[dict]:
    """The calls with exact repeats merged (same app, tool and arguments), in first-seen order. The
    agent writes its code in steps and often re-runs the same read; that is still one call. A
    merged call is ``ok`` when any of its repeats succeeded."""
    out: dict[str, dict] = {}
    for c in calls:
        if not isinstance(c, dict):
            out[f"#{len(out)}"] = {}
            continue
        try:
            key = json.dumps([c.get("app"), c.get("tool"), c.get("args")], sort_keys=True, default=str)
        except (TypeError, ValueError):
            key = f"#{len(out)}"
        if key in out:
            out[key] = {**out[key], "ok": bool(out[key].get("ok") or c.get("ok"))}
        else:
            out[key] = dict(c)
    return list(out.values())


def eligible(calls: Any) -> tuple[dict | None, str]:
    """(the one call to compile, '') or (None, why not)."""
    if not isinstance(calls, list) or not calls:
        return None, "the run made no tool call that CUGA could record"
    calls = distinct_calls(calls)
    if len(calls) > 1:
        names = ", ".join(sorted({str(c.get("tool")) for c in calls}))
        return (
            None,
            f"the run made {len(calls)} different tool calls ({names}); only a single call is compiled",
        )
    c = calls[0]
    if not c.get("ok"):
        return None, "the tool call failed"
    if not c.get("app") or not c.get("tool"):
        return None, "the tool call has no app or tool name"
    if not isinstance(c.get("args"), dict):
        return None, "the tool call arguments could not be recorded"
    if not read_only(str(c["tool"])):
        return None, f"{c['tool']} does not read as a read-only tool"
    bad = stale_arg(c["args"])
    if bad:
        return None, f"an argument would go stale: {bad}"
    return c, ""


_ROUTING_TAG = re.compile(r"^\[[^\]]+\]\s*")
# concierge.py wraps a chat poll's task in a one-run frame; the goal is the task inside it
_FRAME_HEAD = re.compile(r"^This is ONE run of a scheduled task.*?report:\s*", re.S)
_FRAME_TAIL = re.compile(r"\s*This is a POLL:.*$", re.S)


def goal_of(prompt: str) -> str:
    """The task a chat poll's prompt asks for, without the routing tag and the one-run frame."""
    goal = _ROUTING_TAG.sub("", prompt or "").strip()
    return _FRAME_TAIL.sub("", _FRAME_HEAD.sub("", goal)).strip() or goal


# ── picking the comparison from the replayed data ───────────────────────────────────────────────
def _leaves(data: Any, path: str = ""):
    if isinstance(data, dict):
        for k, v in data.items():
            if "." in str(k) or str(k) == "*":
                continue
            yield from _leaves(v, f"{path}.{k}" if path else str(k))
    elif isinstance(data, list):
        for i, v in enumerate(data[:50]):
            yield from _leaves(v, f"{path}.{i}" if path else str(i))
    else:
        yield path, data


def find_value_path(data: Any, value: Any) -> str:
    """The path of the number in ``data`` equal to ``value`` (within 0.1%), '' when none. With
    several matches the shortest path wins (the top-level ``price`` over a nested copy)."""
    target = _ps._num(value)
    if target is None:
        return ""
    hits = []
    for path, v in _leaves(data):
        n = _ps._num(v) if isinstance(v, (int, float, str)) else None
        if n is not None and path and abs(n - target) <= max(abs(target) * 1e-3, 1e-9):
            hits.append(path)
    return min(hits, key=lambda p: (p.count("."), len(p))) if hits else ""


def _norm_key(k: Any) -> str:
    return str(k).strip().lstrip("#").lower()


_ID_HINT = ("id", "number", "key", "link", "url", "guid", "slug", "name", "title")


def find_keys_path(data: Any, keys: Any) -> str:
    """The ``list.*.field`` path whose values match most of the keys the agent reported (at least
    half), '' when none. Ties prefer id-like fields."""
    if not isinstance(keys, list) or not keys:
        return ""
    want = {_norm_key(k) for k in keys if str(k).strip()}
    best, best_score = "", 0.0

    def lists(node: Any, path: str):
        if isinstance(node, list) and node and all(isinstance(x, dict) for x in node[:20]):
            yield path, node
        if isinstance(node, dict):
            for k, v in node.items():
                if "." not in str(k):
                    yield from lists(v, f"{path}.{k}" if path else str(k))

    for path, items in lists(data, ""):
        fields = {k for it in items[:50] for k, v in it.items() if isinstance(v, (str, int)) and "." not in k}
        for f in sorted(fields):
            vals = {_norm_key(it.get(f)) for it in items if it.get(f) is not None}
            score = len(want & vals) / len(want)
            score += 0.01 if any(h in f.lower() for h in _ID_HINT) else 0
            if score > best_score:
                best, best_score = f"{path}.*.{f}" if path else f"*.{f}", score
    return best if best_score >= 0.5 else ""


def plan(ws: dict, signal: dict | None, call: dict, data: Any, prompt: str) -> tuple[str, dict, str]:
    """(watch kind, pre-check spec, '') or ('', {}, why not), from the replayed ``data``."""
    kind = (ws or {}).get("kind") or "fuzzy"
    base = {"app": call["app"], "tool": call["tool"], "args": dict(call["args"]), "deliver": "agent"}
    if kind == "threshold":
        path = find_value_path(data, (signal or {}).get("value"))
        if not path:
            return "", {}, "no number in the tool result matches the value the agent reported"
        return "threshold", {**base, "value_path": path}, ""
    if kind == "identity":
        path = find_keys_path(data, (signal or {}).get("keys"))
        if not path:
            return "", {}, "no list field in the tool result matches the keys the agent reported"
        return "identity", {**base, "value_path": path}, ""
    return "semantic", {**base, "goal": goal_of(prompt)[:500]}, ""


# ── the whole step, run after a chat poll's agent run ───────────────────────────────────────────
def _save_config(store, sub, mutate) -> None:
    """Change only the subscription's config, on a fresh read: the scheduler updates next_fire and
    last_fire on the same row, and a stale copy written back would undo that."""
    cur = store.get(sub.id) or sub
    config = dict(cur.config or {})
    mutate(config)
    store.upsert(dataclasses.replace(cur, config=config))


async def compile_poll(
    store, sub, ws: dict, signal: dict | None, calls: Any, *, base: str, token: str, now: float
):
    """Try to give ``sub`` a pre-check built from its first agent run. Returns a dict for the log:
    ``{"status": "compiled" | "waiting" | "refused", "reason", …}``. Records the outcome on the
    subscription. A failed try is ``waiting`` until ``MAX_TRIES`` tries have failed, then
    ``refused`` (final). Never raises."""
    prev = ((store.get(sub.id) or sub).config or {}).get("compiled") or {}
    tries = int(prev.get("tries") or 0) + 1

    def record(outcome: dict, **changes) -> dict:
        if outcome.get("status") == "refused":
            outcome = {**outcome, "tries": tries}
            if tries < MAX_TRIES:
                outcome["status"] = "waiting"

        def mutate(config: dict) -> None:
            config["compiled"] = {**outcome, "at": now}
            config.update(changes)

        try:
            _save_config(store, sub, mutate)
        except Exception as e:  # noqa: BLE001
            outcome = {**outcome, "status": "error", "reason": f"could not save: {e}"}
        return outcome

    call, why = eligible(calls)
    if call is None:
        return record({"status": "refused", "reason": why})
    try:
        data = await _pp.call_tool(base, token, call["app"], call["tool"], dict(call["args"]))
    except Exception as e:  # noqa: BLE001
        return record({"status": "refused", "reason": f"replaying the call in code failed: {e}"})
    kind, spec, why = plan(ws, signal, call, data, getattr(sub, "prompt", "") or "")
    if not kind:
        return record({"status": "refused", "reason": why})
    problems = _pp.validate(spec, kind)
    if problems:
        return record({"status": "refused", "reason": "; ".join(problems)})
    # Seed a fresh watch state from the replayed data: the next tick compares against it, and the
    # first decide is quiet by construction (baseline set / items recorded / content stored).
    fresh = _ps.spec_to_state(
        sub.id,
        {
            "kind": kind,
            "threshold": (ws or {}).get("threshold") or 0,
            "reset_policy": (ws or {}).get("reset_policy") or "ratchet",
            "value_path": spec.get("value_path", ""),
        },
    )
    seeded = _pp.decide(spec, fresh, data, now)
    if seeded.state is None:
        return record({"status": "refused", "reason": f"seeding the state failed: {seeded.reason}"})
    outcome = {
        "status": "compiled",
        "reason": f"{call['app']}.{call['tool']} → {kind}"
        + (f" on {spec['value_path']}" if spec.get("value_path") else ""),
        "tool": f"{call['app']}.{call['tool']}",
        "kind": kind,
        "previous_watch": {k: (ws or {}).get(k) for k in ("kind", "threshold", "reset_policy", "value_path")},
        "errors": 0,
    }
    outcome = record(outcome, precheck=spec)
    if outcome["status"] == "compiled":
        store.set_watch_state(seeded.state)
    return outcome


def note_error(store, sub, now: float) -> dict | None:
    """A compiled pre-check failed this tick. After ``REVERT_AFTER`` failures in a row, remove it and
    restore the original watch, so the poll goes back to the agent path. Returns the outcome when
    something changed, else None."""
    comp = dict(((store.get(sub.id) or sub).config or {}).get("compiled") or {})
    if comp.get("status") != "compiled":
        return None
    comp["errors"] = int(comp.get("errors") or 0) + 1
    if comp["errors"] < REVERT_AFTER:
        _save_config(store, sub, lambda c: c.update(compiled=comp))
        return None
    reverted = {
        "status": "reverted",
        "reason": f"the code check failed {comp['errors']} times in a row",
        "tool": comp.get("tool"),
        "at": now,
    }

    def mutate(config: dict) -> None:
        config.pop("precheck", None)
        config["compiled"] = reverted

    _save_config(store, sub, mutate)
    prev = comp.get("previous_watch") or {}
    store.set_watch_state(_ps.spec_to_state(sub.id, {k: v for k, v in prev.items() if v is not None}))
    return reverted


def note_ok(store, sub) -> None:
    """A compiled pre-check worked: reset its error count (errors must be in a row to revert)."""
    comp = (sub.config or {}).get("compiled") or {}
    if comp.get("status") == "compiled" and comp.get("errors"):
        _save_config(store, sub, lambda c: c.update(compiled={**comp, "errors": 0}))
