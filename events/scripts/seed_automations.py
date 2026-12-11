"""Arm a deployment's automations from a YAML file, as an admin, without going through chat.

Chat arming (the concierge's /watch, /cron …) is per-user and asks for a confirmation card; a demo
or a team deployment wants its automations declared once, reviewed in git, and re-armed the same
way after every redeploy. This writes the same Subscription rows the concierge would, straight
into the events database, so the running events service picks them up on its next tick (cron) or
next webhook (github) — no restart.

    EVENTS_DB=postgresql://… [EVENTS_DB_CA_B64=…] WATCH_REPO=o/r … \\
      uv run python events/scripts/seed_automations.py events/examples/github_repo_activity/automations.yaml

    --dry-run   print the rows, write nothing
    --remove    delete the rows this file declares (by id), arm nothing

Idempotent: each automation's ``id`` is its subscription id, so re-running replaces the row.
File format: see events/examples/github_repo_activity/automations.yaml.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time

import yaml

from cuga.backend.events import native_scheduler, poll_precheck, poll_state
from cuga.backend.events.subscriptions import Subscription, SubscriptionStore

_VAR = re.compile(r"\$\{([A-Z0-9_]+)\}")


def _expand(value, missing: set[str]):
    if isinstance(value, str):

        def sub(m):
            v = os.environ.get(m.group(1), "")
            if not v:
                missing.add(m.group(1))
            return v

        return _VAR.sub(sub, value)
    if isinstance(value, dict):
        return {k: _expand(v, missing) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, missing) for v in value]
    return value


def build(spec: dict, now: float | None = None) -> list[Subscription]:
    """Subscription rows for a parsed automations file. Raises ValueError on a bad entry."""
    now = time.time() if now is None else now
    scope = spec.get("scope") or "default/default/local"
    channel = spec.get("channel") or "discord"
    out: list[Subscription] = []
    seen: set[str] = set()
    for a in spec.get("automations") or []:
        aid, kind, agent = a.get("id"), a.get("kind"), a.get("agent")
        if not aid or not agent or not a.get("channel_id"):
            raise ValueError(f"automation {aid!r}: id, agent and channel_id are required")
        if aid in seen:
            raise ValueError(f"automation id {aid!r} appears twice")
        seen.add(aid)
        thread = f"{scope}::gw:{channel}:{a['channel_id']}"
        common = dict(
            id=aid,
            target_agent=agent,
            tenant=scope,
            deliver_to=[channel],
            thread_id=thread,
            prompt=a.get("prompt") or "",
            flow_name=aid,
            created_at=now,
        )
        prefetch = a.get("prefetch")
        if prefetch is not None:
            problems = poll_precheck.validate_prefetch(prefetch)
            if problems:
                raise ValueError(f"automation {aid!r}: {'; '.join(problems)}")
        if kind == "github":
            if not a.get("event") or not a.get("repo"):
                raise ValueError(f"automation {aid!r}: a github automation needs event and repo")
            out.append(
                Subscription(
                    mode="PUSH",
                    backend="direct",
                    source_type="integration",
                    source_connector="github",
                    event=a["event"],
                    config={"repo": a["repo"]},
                    **common,
                )
            )
        elif kind == "cron":
            cron = a.get("cron") or ""
            nxt = native_scheduler.next_cron(cron, now)  # refuses an expression nothing satisfies
            out.append(
                Subscription(
                    mode="CRON",
                    backend="native",
                    source_type="time",
                    source_connector="cron",
                    cron_expr=cron,
                    next_fire=nxt,
                    config={"prefetch": [dict(c) for c in prefetch]} if prefetch else {},
                    **common,
                )
            )
        elif kind == "poll":
            # A POLL is a timer whose run reports only on a CHANGE: the agent calls its tools each
            # tick and emits a comparable SIGNAL; poll_state decides whether to deliver.
            every = int(a.get("interval_seconds") or 0)
            if every < 60:
                raise ValueError(f"automation {aid!r}: a poll needs interval_seconds >= 60")
            watch = dict(a.get("watch") or {"kind": "fuzzy"})
            if watch.get("kind") not in ("identity", "threshold", "semantic", "fuzzy"):
                raise ValueError(
                    f"automation {aid!r}: watch.kind must be identity, threshold, semantic or fuzzy"
                )
            if watch.get("kind") == "semantic" and a.get("precheck") is None:
                # the cheap checks run on content CODE fetched, so a semantic watch needs its source
                raise ValueError(
                    f"automation {aid!r}: watch.kind semantic needs a precheck (url or app/tool)"
                )
            config = {"watch": watch}
            # A pre-check moves the change decision into code: the tool's value gates delivery and a
            # quiet tick runs no LLM (events/poll_precheck.py). Refuse a bad spec here, not on every tick.
            if a.get("precheck") is not None:
                problems = poll_precheck.validate(a["precheck"], watch.get("kind"))
                if problems:
                    raise ValueError(f"automation {aid!r}: {'; '.join(problems)}")
                config["precheck"] = dict(a["precheck"])
            if prefetch:
                config["prefetch"] = [dict(c) for c in prefetch]
            out.append(
                Subscription(
                    mode="POLL",
                    backend="native",
                    source_type="time",
                    source_connector="interval",
                    interval_seconds=every,
                    next_fire=now + every,
                    config=config,
                    **common,
                )
            )
        else:
            raise ValueError(f"automation {aid!r}: kind must be github, cron or poll, got {kind!r}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--remove", action="store_true")
    args = ap.parse_args(argv)

    missing: set[str] = set()
    with open(args.file) as f:
        spec = _expand(yaml.safe_load(f) or {}, missing)
    if missing:
        print(f"missing environment variables: {', '.join(sorted(missing))}", file=sys.stderr)
        return 2
    # The first next_fire must be computed on the SERVICE's clock (the scheduler uses localtime
    # there), not this laptop's: seeding "0 14 * * *" from an EST laptop into a UTC container
    # would fire first at 19:00 UTC. The file states the service's zone (default UTC).
    os.environ["TZ"] = spec.get("timezone") or "UTC"
    time.tzset()
    rows = build(spec)
    for s in rows:
        if s.mode == "CRON":
            when = (
                f"cron '{s.cron_expr}' next {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(s.next_fire))}"
            )
        elif s.mode == "POLL":
            when = (
                f"poll every {s.interval_seconds // 60} min, report on {s.config['watch'].get('kind')} change"
            )
        else:
            when = f"github {s.event} on {s.config.get('repo')}"
        print(f"{'remove' if args.remove else 'arm'} {s.id}: {when} → {s.target_agent} → {s.thread_id}")
    if args.dry_run:
        return 0
    dsn = os.environ.get("EVENTS_DB", "")
    if not dsn:
        print("set EVENTS_DB (the events service's database)", file=sys.stderr)
        return 2
    store = SubscriptionStore(dsn)
    for s in rows:
        if args.remove:
            store.delete(s.id)
        else:
            store.upsert(s)
            # Keep what a poll has already seen across re-seeds, so re-arming does not re-announce
            # every item; start fresh only when the watch itself changed (kind, threshold, value).
            if s.mode == "POLL":
                ws = store.get_watch_state(s.id)
                want = poll_state.spec_to_state(s.id, s.config["watch"])
                if ws is None or any(ws.get(k) != want.get(k) for k in ("kind", "threshold", "value_path")):
                    store.set_watch_state(want)
    print(f"{'removed' if args.remove else 'armed'} {len(rows)} automation(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
