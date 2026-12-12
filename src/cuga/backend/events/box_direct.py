"""Direct Box integration — talks to Box's own API with a token, bypassing Activepieces.

Same move as ``slack_direct``: Box's REST API accepts a bearer token directly, so we don't need AP's
OAuth2 connection (the wall that blocked the AP Box path — AP insists on doing the code-exchange
itself and refuses a pre-obtained dev/access token) NOR AP's Box ``new_file`` webhook (which needs a
paid Box app with a saved redirect URI + ``manage_webhook``). Combined with direct-channel delivery
(``delivery.send_direct``), this gives a fully AP-free resume watcher:

    Box folder poll (this module) ▸ /invoke(resume_judge) ▸ Slack/Gmail delivery.

AUTH — two ways, and the second is the one you want in production.

  * **Client Credentials Grant (CCG)** — set ``BOX_CLIENT_ID`` + ``BOX_CLIENT_SECRET`` +
    ``BOX_ENTERPRISE_ID`` (or ``BOX_USER_ID`` to act as one user). This module then MINTS its own
    access token and re-mints it when it expires. No user consent, no redirect URI, and crucially
    **no refresh token** — what expires is regenerable from static config, so there is nothing to
    rotate and nothing to lose on a restart.
  * **A static token** — ``BOX_DEV_TOKEN`` (a 60-minute developer token from the Box console) or
    ``EVENTS_BOX_TOKEN``. Fine for a five-minute demo; it dies an hour later, which is exactly the
    pain CCG removes.

A static token, if set, always wins — so an existing setup keeps working untouched.

This is a POLLING trigger (Box has no free push): CUGA lists a folder's items and fires on files
whose ``created_at`` is newer than the last poll. Emit-on-change is caller-tracked (``since``).
"""

from __future__ import annotations

import json
import logging
import os
import time

import httpx

API = "https://api.box.com/2.0"
OAUTH_TOKEN_URL = "https://api.box.com/oauth2/token"

log = logging.getLogger("cuga.events.box")

# Server-tracked per-folder "last created_at seen" — a STANDING scheduled poll must fire only on
# files added since the previous run, so this watermark IS the feature. Lose it and every existing
# file in the folder re-fires as if it were new.
#
# It therefore lives in the EVENTS DATABASE, not a file. It used to be `.box_since.json`, a relative
# path, and nothing in the Code Engine deploy set EVENTS_BOX_SINCE_FILE or mounted a volume — with
# Postgres configured the deploy runs "no mount, no snapshots" — so the watermark sat on the
# container's ephemeral disk and an instance replace silently re-fired the whole folder. Exactly the
# durability gap the Postgres move was meant to close, in the one place that was still a file.
#
# The file remains the fallback for a dev box with no EVENTS_DB, which keeps local behaviour and the
# offline tests unchanged.
_SINCE_FILE = os.environ.get("EVENTS_BOX_SINCE_FILE", "") or ".box_since.json"


# ONE connection per DSN, reused for the life of the process.
#
# This used to open a fresh connection on every call and never close it. `box_poll` calls
# `load_since` each tick and `save_since` whenever the watermark moves, so a poller running every
# 60s opened two PostgreSQL connections a minute and dropped both on the floor — the server runs
# out of connection slots long before anything here notices, and it takes the rest of the events
# layer down with it, because they share the database. It also re-ran CREATE TABLE every time.
_CURSOR_CACHE: dict = {"dsn": None, "conn": None}


def _cursor_db():
    """The events DB, or None when unconfigured (→ file fallback). Never raises: a poll must still
    run if the store is unreachable — it just loses delta tracking for that tick.

    The connection is CACHED per DSN. A cached handle is probed with `SELECT 1` before being
    handed back, because a long-lived Postgres connection does die — server restart, idle timeout,
    failover — and returning a dead one would turn a recoverable blip into a permanently broken
    poller. On a failed probe, or a changed DSN, the old handle is closed and one is reopened.
    """
    dsn = (os.environ.get("EVENTS_DB", "") or "").strip()
    if not dsn or dsn == ":memory:":
        return None

    cached = _CURSOR_CACHE.get("conn")
    if cached is not None and _CURSOR_CACHE.get("dsn") == dsn:
        try:
            cached.execute("SELECT 1")
            return cached
        except Exception:  # noqa: BLE001 — dead handle; fall through and reopen
            try:
                cached.close()
            except Exception:  # noqa: BLE001
                pass
            _CURSOR_CACHE["conn"] = None
    elif cached is not None:
        try:  # DSN changed out from under us (tests, reconfiguration)
            cached.close()
        except Exception:  # noqa: BLE001
            pass
        _CURSOR_CACHE["conn"] = None

    try:
        try:
            from . import db as _db
        except ImportError:  # flat load (tests put the events dir on sys.path)
            import db as _db
        conn = _db.connect(dsn)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS poll_cursor (
                 app TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                 updated_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (app, key)
               )"""
        )
        conn.commit()
        _CURSOR_CACHE["dsn"], _CURSOR_CACHE["conn"] = dsn, conn
        return conn
    except Exception:  # noqa: BLE001
        return None


def load_since(folder_id: str) -> str | None:
    conn = _cursor_db()
    if conn is not None:
        try:
            r = conn.execute(
                "SELECT value FROM poll_cursor WHERE app=? AND key=?", ("box", str(folder_id))
            ).fetchone()
            if r:
                return r["value"]
            return None
        except Exception:  # noqa: BLE001
            pass  # fall through to the file
    try:
        return json.load(open(_SINCE_FILE)).get(str(folder_id))
    except Exception:  # noqa: BLE001
        return None


def save_since(folder_id: str, created_at: str) -> None:
    if not created_at:
        return
    conn = _cursor_db()
    if conn is not None:
        try:
            conn.execute(
                """INSERT INTO poll_cursor (app,key,value,updated_at) VALUES (?,?,?,?)
                   ON CONFLICT(app,key) DO UPDATE SET value=excluded.value,
                                                     updated_at=excluded.updated_at""",
                ("box", str(folder_id), str(created_at), time.time()),
            )
            conn.commit()
            return
        except Exception:  # noqa: BLE001
            pass  # fall through to the file
    try:
        d = json.load(open(_SINCE_FILE))
    except Exception:  # noqa: BLE001
        d = {}
    d[str(folder_id)] = created_at
    try:
        with open(_SINCE_FILE, "w") as f:
            json.dump(d, f)
    except Exception:  # noqa: BLE001
        pass


def _secret(key: str) -> str:
    """Read a credential through the events secret seam (vault://-capable, plaintext unchanged)."""
    try:
        from .secret_seam import secret as _s
    except ImportError:  # flat load (tests put the events dir on sys.path)
        from secret_seam import secret as _s  # type: ignore
    return _s(key)


def token() -> str:
    """The STATIC Box bearer token, or "" when none is configured.

    Deliberately does NOT mint a CCG token: this is sync, and minting is a network call that would
    block the event loop. Use :func:`access_token` for the real accessor and :func:`configured` for
    "is Box usable at all", which is what the status endpoints actually want.
    """
    for key in ("EVENTS_BOX_TOKEN", "BOX_DEV_TOKEN"):
        v = _secret(key)
        if v:
            return v
    return ""


def _ccg_config() -> dict:
    """Client-Credentials-Grant settings, or {} when not configured.

    ``box_subject_type``/``box_subject_id`` say WHO the token acts as: the whole enterprise (a
    service account) or a single user. Enterprise is the normal choice for a folder watcher.
    """
    cid, csec = _secret("BOX_CLIENT_ID"), _secret("BOX_CLIENT_SECRET")
    if not (cid and csec):
        return {}
    ent, usr = _secret("BOX_ENTERPRISE_ID"), _secret("BOX_USER_ID")
    if usr:
        sub_type, sub_id = "user", usr
    elif ent:
        sub_type, sub_id = "enterprise", ent
    else:
        return {}
    return {"client_id": cid, "client_secret": csec, "subject_type": sub_type, "subject_id": sub_id}


def configured() -> bool:
    """Is Box usable — either a static token, or enough config to mint one?

    The status endpoints used to call ``token()`` for this, which reports "not_connected" for a
    perfectly good CCG setup because no static token exists.
    """
    return bool(token()) or bool(_ccg_config())


# Minted CCG token + the epoch second it stops being valid. Re-minted on demand, in-process only:
# it is cheap to obtain and pointless to persist, since a restart can just ask for another.
_ccg_cache: dict = {"token": "", "expires_at": 0.0}
# Re-mint this many seconds BEFORE the stated expiry, so a poll never starts with a token that
# dies mid-request.
_CCG_SKEW = 120.0


async def access_token(force: bool = False) -> str:
    """The token to actually call Box with: a static one if set, else a minted CCG token.

    Returns "" when Box is not configured — callers already treat that as "not set up".
    """
    static = token()
    if static:
        return static
    cfg = _ccg_config()
    if not cfg:
        return ""
    now = time.time()
    if not force and _ccg_cache["token"] and now < _ccg_cache["expires_at"]:
        return _ccg_cache["token"]
    body = {
        "grant_type": "client_credentials",
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "box_subject_type": cfg["subject_type"],
        "box_subject_id": cfg["subject_id"],
    }
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(OAUTH_TOKEN_URL, data=body)
    except Exception as e:  # noqa: BLE001 — a mint failure must not kill the poll loop
        log.warning("box: CCG mint failed (%s) — treating Box as unavailable this tick", e)
        return ""
    if r.status_code != 200:
        # Never log the body: it echoes the client_secret on some Box error paths.
        log.warning(
            "box: CCG mint returned HTTP %s — check BOX_CLIENT_ID/SECRET/ENTERPRISE_ID", r.status_code
        )
        return ""
    j = r.json() or {}
    tok = str(j.get("access_token") or "")
    if not tok:
        log.warning("box: CCG response carried no access_token")
        return ""
    ttl = float(j.get("expires_in") or 3600)
    _ccg_cache["token"] = tok
    _ccg_cache["expires_at"] = now + max(60.0, ttl - _CCG_SKEW)
    log.info("box: minted a CCG access token (valid ~%ss, no refresh token needed)", int(ttl))
    return tok


def should_process(item: dict) -> bool:
    """A real file we should judge — not a subfolder or a web link."""
    return bool(item) and item.get("type") == "file" and bool(item.get("id"))


async def whoami(tok: str | None = None) -> dict:
    """GET /users/me — proves the token is valid (used by the live harness / setup guide)."""
    tok = tok or await access_token()
    if not tok:
        return {"ok": False, "error": "no BOX_DEV_TOKEN / EVENTS_BOX_TOKEN"}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{API}/users/me", headers={"Authorization": f"Bearer {tok}"})
        if r.status_code == 200:
            j = r.json()
            return {"ok": True, "login": j.get("login"), "name": j.get("name")}
        return {"ok": False, "error": f"HTTP {r.status_code}", "detail": r.text[:200]}


async def list_folder_items(folder_id: str, tok: str | None = None) -> list[dict]:
    """List a folder's items (id, name, type, created_at). Raises on a non-200 so callers see
    an expired token loudly rather than treating it as 'no new files'."""
    tok = tok or await access_token()
    if not tok:
        raise RuntimeError("no Box token (set BOX_DEV_TOKEN or EVENTS_BOX_TOKEN)")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(
            f"{API}/folders/{folder_id}/items",
            params={"fields": "id,name,type,created_at", "limit": 200},
            headers={"Authorization": f"Bearer {tok}"},
        )
        if r.status_code != 200:
            raise RuntimeError(f"Box list folder {folder_id} failed: HTTP {r.status_code} {r.text[:200]}")
        return (r.json() or {}).get("entries", []) or []


async def new_files_since(folder_id: str, since_iso: str | None, tok: str | None = None) -> list[dict]:
    """Files in ``folder_id`` created strictly after ``since_iso`` (ISO-8601; None → all files).
    Box's created_at is RFC-3339 and lexically sortable, so a string compare is correct for the
    same offset — good enough for the poll baseline (the caller stores the max created_at seen)."""
    items = [i for i in await list_folder_items(folder_id, tok) if should_process(i)]
    if since_iso:
        items = [i for i in items if (i.get("created_at") or "") > since_iso]
    return items


async def new_folders_since(folder_id: str, since_iso: str | None, tok: str | None = None) -> list[dict]:
    """Subfolders of ``folder_id`` created strictly after ``since_iso`` — the box/new_folder
    trigger. Same watermark mechanics as files (the poller stores max created_at seen)."""
    items = [i for i in await list_folder_items(folder_id, tok) if i.get("type") == "folder" and i.get("id")]
    if since_iso:
        items = [i for i in items if (i.get("created_at") or "") > since_iso]
    return items


# An editing session autosaves many times. Fire only once the file has been quiet this long, so
# one session is one notification, not one per save.
EDIT_QUIET_SECS = int(os.environ.get("EVENTS_BOX_EDIT_QUIET_SECS", "60"))


async def file_change_since(
    file_id: str, since_iso: str | None, tok: str | None = None, quiet_secs: int | None = None
) -> list[dict]:
    """The box/file_updated trigger: ONE file whose modified_at moved past ``since_iso``.

    Returns [] or a one-item list ``{id, name, modified_at, by, by_email}``. A change younger than
    the quiet period is held back (the next poll fires it), so a burst of autosaves fires once.
    Raises on a non-200 so an expired token or a lost share is loud."""
    from datetime import datetime, timezone

    tok = tok or await access_token()
    if not tok:
        raise RuntimeError("no Box token (set BOX_DEV_TOKEN or EVENTS_BOX_TOKEN)")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(
            f"{API}/files/{file_id}",
            params={"fields": "id,name,modified_at,modified_by"},
            headers={"Authorization": f"Bearer {tok}"},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Box file {file_id} failed: HTTP {r.status_code} {r.text[:200]}")
    f = r.json() or {}
    modified = f.get("modified_at") or ""
    if not modified or (since_iso and modified <= since_iso):
        return []
    quiet = EDIT_QUIET_SECS if quiet_secs is None else quiet_secs
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(modified)).total_seconds()
    except ValueError:
        age = quiet  # unparseable: don't hold it back forever
    if age < quiet:
        return []
    who = f.get("modified_by") or {}
    return [
        {
            "id": f.get("id") or str(file_id),
            "name": f.get("name") or "",
            "modified_at": modified,
            "by": who.get("name") or "",
            "by_email": who.get("login") or "",
        }
    ]


async def folder_changes_since(
    folder_id: str, since_iso: str | None, tok: str | None = None, quiet_secs: int | None = None
) -> list[dict]:
    """The box/file_changed trigger: files in ``folder_id`` added OR edited after ``since_iso``.

    Each item: ``{id, name, created_at, modified_at, by, by_email, edited}``. ``edited`` is True when
    the file existed before the watermark (an edit), False for a new file. Every change waits for
    the quiet period, so an editing session — or an upload followed by autosaves — fires once. The
    caller advances the watermark to the newest RETURNED item; held-back items are always younger,
    so they fire on a later poll."""
    from datetime import datetime, timezone

    tok = tok or await access_token()
    if not tok:
        raise RuntimeError("no Box token (set BOX_DEV_TOKEN or EVENTS_BOX_TOKEN)")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(
            f"{API}/folders/{folder_id}/items",
            params={"fields": "id,name,type,created_at,modified_at,modified_by", "limit": 200},
            headers={"Authorization": f"Bearer {tok}"},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Box list folder {folder_id} failed: HTTP {r.status_code} {r.text[:200]}")
    quiet = EDIT_QUIET_SECS if quiet_secs is None else quiet_secs
    now = datetime.now(timezone.utc)
    out = []
    for f in (r.json() or {}).get("entries", []) or []:
        modified = f.get("modified_at") or ""
        if f.get("type") != "file" or not modified or (since_iso and modified <= since_iso):
            continue
        try:
            if (now - datetime.fromisoformat(modified)).total_seconds() < quiet:
                continue  # still being edited — a later poll fires it once
        except ValueError:
            pass
        who = f.get("modified_by") or {}
        created = f.get("created_at") or ""
        out.append(
            {
                "id": f.get("id"),
                "name": f.get("name") or "",
                "created_at": created,
                "modified_at": modified,
                "by": who.get("name") or "",
                "by_email": who.get("login") or "",
                "edited": bool(since_iso and created and created <= since_iso),
            }
        )
    out.sort(key=lambda x: x["modified_at"])
    return out


async def file_comments(file_id: str, tok: str | None = None) -> list[dict]:
    """GET /files/{id}/comments — every comment on one file (box/new_box_comment support)."""
    tok = tok or await access_token()
    if not tok:
        raise RuntimeError("no Box token (set BOX_DEV_TOKEN or EVENTS_BOX_TOKEN)")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(
            f"{API}/files/{file_id}/comments",
            params={"fields": "id,message,created_by,created_at,item", "limit": 100},
            headers={"Authorization": f"Bearer {tok}"},
        )
        if r.status_code != 200:
            raise RuntimeError(f"Box comments {file_id} failed: HTTP {r.status_code} {r.text[:200]}")
        return (r.json() or {}).get("entries", []) or []


async def new_comments_since(folder_id: str, since_iso: str | None, tok: str | None = None) -> list[dict]:
    """Comments (across the folder's files) created strictly after ``since_iso``.

    Box has no folder-level comments feed, so this walks the folder's files and collects each
    file's comments — fine at watched-folder scale (≤200 items, resume-drop folders), NOT a
    general-purpose Box crawler. Each returned comment carries ``file`` (name) + ``file_id``."""
    out: list[dict] = []
    for f in await list_folder_items(folder_id, tok):
        if f.get("type") != "file":
            continue
        try:
            comments = await file_comments(f["id"], tok)
        except RuntimeError:
            continue  # one file 403ing must not kill the sweep
        for cm in comments:
            created = cm.get("created_at") or ""
            if since_iso and created <= since_iso:
                continue
            out.append(
                {
                    "id": cm.get("id"),
                    "message": cm.get("message"),
                    "by": (
                        (cm.get("created_by") or {}).get("name")
                        or (cm.get("created_by") or {}).get("login")
                        or ""
                    ),
                    "created_at": created,
                    "file": f.get("name"),
                    "file_id": f.get("id"),
                }
            )
    out.sort(key=lambda x: x.get("created_at") or "")
    return out


# ── the download step ─────────────────────────────────────────────────────────
# A watcher that only learns a file's NAME cannot judge a resume. But the agent holds no Box
# credential — that is the whole point of the design — so it cannot fetch the file either.
#
# The server does it. CUGA downloads the bytes with the token it already has, and hands the agent
# CONTENT rather than a pointer. The credential never leaves this process, and nothing about the
# agent's tool surface has to change.
#
# Two shapes come back, because two shapes are useful:
#   * decodable text  → inlined into the prompt, so any agent can read it with no tools at all
#   * anything else   → base64 in the event payload, for an agent with `extract_text_from_bytes`
#
# Capped hard. A 300MB video in a watched folder must not become a 300MB prompt, an OOM, or a
# surprise bill — it becomes a skipped download with a reason the agent can read.
MAX_DOWNLOAD_BYTES = int(os.environ.get("EVENTS_BOX_MAX_DOWNLOAD_BYTES", str(2 * 1024 * 1024)))
MAX_INLINE_CHARS = int(os.environ.get("EVENTS_BOX_MAX_INLINE_CHARS", "20000"))


def download_enabled() -> bool:
    """Off with EVENTS_BOX_DOWNLOAD=0 — then the agent sees only the filename, as before."""
    return os.environ.get("EVENTS_BOX_DOWNLOAD", "1") != "0"


async def download_file(file_id: str, tok: str | None = None, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    """Fetch a file's bytes. Raises on a non-200 so an expired token is loud, and refuses anything
    over ``max_bytes`` rather than streaming it into memory."""
    tok = tok or await access_token()
    if not tok:
        raise RuntimeError("no Box token (set BOX_DEV_TOKEN or EVENTS_BOX_TOKEN)")
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        async with c.stream(
            "GET", f"{API}/files/{file_id}/content", headers={"Authorization": f"Bearer {tok}"}
        ) as r:
            if r.status_code != 200:
                body = (await r.aread())[:200].decode(errors="replace")
                raise RuntimeError(f"Box download {file_id} failed: HTTP {r.status_code} {body}")
            declared = int(r.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise ValueError(f"file is {declared} bytes, over the {max_bytes}-byte cap")
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf.extend(chunk)
                # content-length can lie, or be absent on a chunked response. Check as we go.
                if len(buf) > max_bytes:
                    raise ValueError(f"file exceeds the {max_bytes}-byte cap")
            return bytes(buf)


async def fetch_content(file_id: str, name: str = "", tok: str | None = None) -> dict:
    """Download a file and shape it for an agent prompt. Never raises: a failed download must not
    lose the event, so the reason travels with it and the agent decides what to do.

    Returns one of:
        {"kind": "text",    "text": "...", "truncated": bool, "bytes": n}
        {"kind": "binary",  "base64": "...", "bytes": n}
        {"kind": "skipped", "reason": "..."}
    """
    import base64

    if not download_enabled():
        return {"kind": "skipped", "reason": "downloads disabled (EVENTS_BOX_DOWNLOAD=0)"}
    try:
        raw = await download_file(file_id, tok)
    except Exception as e:  # noqa: BLE001
        return {"kind": "skipped", "reason": str(e)[:200]}
    if not _looks_like_text(raw):
        return {"kind": "binary", "base64": base64.b64encode(raw).decode(), "bytes": len(raw)}
    text = raw.decode("utf-8", errors="replace")
    if len(text) > MAX_INLINE_CHARS:
        return {"kind": "text", "text": text[:MAX_INLINE_CHARS], "truncated": True, "bytes": len(raw)}
    return {"kind": "text", "text": text, "truncated": False, "bytes": len(raw)}


def _looks_like_text(raw: bytes, sniff: int = 4096) -> bool:
    r"""Decodability is not enough. ``b"%PDF-1.4\x00\x01\x02"`` is valid UTF-8 — every byte is below
    0x80 — so a naive ``decode()`` check inlines a PDF into the prompt as mojibake. A NUL byte, or a
    scattering of other control characters, is the reliable tell that this is not prose."""
    if not raw:
        return True
    head = raw[:sniff]
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return False
    # tab / newline / carriage-return are the only control chars that belong in a text file
    ctrl = sum(1 for b in head if b < 0x20 and b not in (0x09, 0x0A, 0x0D))
    return ctrl / len(head) < 0.01
