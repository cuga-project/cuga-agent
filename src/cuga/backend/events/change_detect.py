"""Gate agent runs in semantic polling: cheap checks in front of the agent.

A ``watch: {kind: semantic}`` poll asks "did the watched content change in a way that may matter?".
Only the agent can judge "matters", but most ticks see content that did not change at all, so code
runs a series of checks first, cheapest first, and the agent runs only when a change gets past all
of them:

    source          conditional GET (ETag / Last-Modified) on a ``url`` source: 304 → stop
    normalize       pick the watched part (CSS ``select`` / JSON ``path``), drop noise (scripts, nav,
                    ads, ``drop`` selectors, ``ignore`` fields), ``mask`` timestamps / session ids
    hash            sha256 of the normalized content: same → stop
    fields          ``fields`` declared → compare just those values in code: none moved → stop;
                    one moved → straight to the agent (a field move is never second-guessed)
    blocks          the content split into blocks (paragraphs, list items, lines) and aligned with
                    the previous version: a block ADDED or REMOVED is always a real change → agent.
                    Only EDITED blocks (old text paired with new text) go on to the fuzzy checks
    near_duplicate  opt-in: SimHash of each edited pair; every pair within N bits → stop
    embedding       opt-in: local embedding of each edited pair; every pair ≥ threshold → stop
    agent           the agent gets the goal, the stored summary, the changed blocks (before/after)
                    and the current content, and must quote its evidence; code checks the quotes

The two fuzzy checks are OFF unless a poll opts in. Both judge a small edit "the same": SimHash of a
long paragraph moves a few bits when "30 days" becomes "90 days", and an embedding scores "may" vs
"must" near 1. Turn them on where rewording is noise (news, AI-written text), not on policy, legal
or pricing pages. A check that fails (no model) falls through to the next one and is logged: it
never ends a poll by itself.

State (one JSON object in ``watch_state.last_result``) is the normalized blocks, their hash and
SimHash, the field values, the agent's short summary, the ETag / Last-Modified and the time. The
caller saves it only after the check (and, on a change, the agent) completed.

Pure apart from :func:`embed` (lazy local model) and :func:`fetch_url` (one HTTP call).
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import socket
from typing import Any, Callable, NamedTuple
from urllib.parse import urljoin, urlparse

log = logging.getLogger("events.change_detect")

STATE_VERSION = 3
DEFAULTS = {
    "near_duplicate": None,  # opt-in: max differing SimHash bits (of 64) for an edited block
    "embedding": False,  # opt-in: local embedding similarity of each edited block
    "embedding_threshold": 0.97,
    "max_pairs": 40,  # more edited blocks than this → a big change, straight to the agent
}
CHECKS = ("source", "hash", "fields", "blocks", "near_duplicate", "embedding", "agent")
MASKS = ("timestamps", "uuids", "session_ids", "hex_ids")


def _pp():
    """poll_precheck (PrecheckError, dig), imported late: it imports this module."""
    try:
        from . import poll_precheck
    except ImportError:  # flat load (offline tests)
        import poll_precheck  # type: ignore
    return poll_precheck


class Gate(NamedTuple):
    verdict: str  # "unchanged" | "changed" | "first"
    check: str  # the check that ended the poll ("unchanged"), or the last one passed ("changed")
    reason: str
    state: dict  # the next stored state (the caller decides when to save it)
    changes: dict  # {"edited": [{before, after}], "added": [...], "removed": [...],
    #                 "fields": {name: {before, after}}}  (empty when unchanged)
    notes: list  # checks that failed and were skipped (fall-through), for the log


# ── normalize ───────────────────────────────────────────────────────────────────────────────────
_WS = re.compile(r"[ \t ​]+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
_LONG_LINE = 300  # longer lines are split into sentences, so a one-word edit is one small block

_MASK_RE = {
    "timestamps": [
        re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"),
        re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp]\.?[Mm]\.?)?(?:\s?(?:UTC|GMT|[ECMP][SD]T))?\b"),
        re.compile(
            r"\b(?:\d+|an?)\s+(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?)\s+ago\b",
            re.I,
        ),
        re.compile(r"\b(?:just now|moments ago|yesterday)\b", re.I),
    ],
    "uuids": [re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)],
    "session_ids": [
        re.compile(r"\b(?:sid|session(?:_?id)?|csrf(?:_?token)?|nonce|token)=[^\s&\"'<>]+", re.I)
    ],
    "hex_ids": [re.compile(r"\b[0-9a-f]{16,}\b", re.I)],
}


def _masker(masks: list[str] | None) -> Callable[[str], str]:
    pats: list[re.Pattern] = []
    for m in masks or []:
        pats.extend(_MASK_RE.get(m) or [re.compile(m)])  # a preset name, or the poll's own regex
    if not pats:
        return lambda s: s

    def apply(s: str) -> str:
        for p in pats:
            s = p.sub("⟨masked⟩", s)
        return s

    return apply


def _text_lines(text: str) -> list[str]:
    out = []
    for raw in str(text).splitlines():
        line = _WS.sub(" ", raw).strip()
        if not line:
            continue
        out.extend(_SENTENCE.split(line) if len(line) > _LONG_LINE else [line])
    return out


def _ignored(path: list[str], patterns: list[str]) -> bool:
    """A bare name (``fetched_at``, ``*_at``) drops that field at any depth; a dotted path
    (``items.*.views``) drops it at that place, ``*`` matching any key or list element."""
    for pat in patterns:
        if "." not in pat:
            if path and fnmatch.fnmatchcase(path[-1], pat):
                return True
            continue
        segs = pat.split(".")
        if len(segs) == len(path) and all(fnmatch.fnmatchcase(p, g) for p, g in zip(path, segs)):
            return True
    return False


def _compact(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str, separators=(", ", ": "))


def json_lines(data: Any, ignore: list[str] | None = None, sort_lists: bool = False) -> list[str]:
    """Structured data as stable blocks: ignored fields dropped, keys sorted, whitespace collapsed,
    and (``sort_lists``) list order made irrelevant. One block per field or list item, each naming
    where it sits (``items[]: {...}``, ``status: ok``, ``text| A sentence.``). List items carry no
    index, so an item added at the top does not shift every block below it."""
    ignore = [str(p) for p in (ignore or [])]

    def clean(node: Any, path: list[str]) -> Any:
        if isinstance(node, dict):
            return {
                str(k): clean(v, path + [str(k)])
                for k, v in node.items()
                if not _ignored(path + [str(k)], ignore)
            }
        if isinstance(node, list):
            items = [clean(v, path + ["*"]) for v in node]
            return sorted(items, key=_compact) if sort_lists else items
        if isinstance(node, str):
            return "\n".join(_text_lines(node))
        return node

    lines: list[str] = []

    def emit(node: Any, where: str) -> None:
        if isinstance(node, dict):
            for k in sorted(node):
                emit(node[k], f"{where}.{k}" if where else k)
        elif isinstance(node, list):
            for el in node:
                if isinstance(el, str) and "\n" not in el:
                    lines.append(f"{where}[]: {el}")
                elif isinstance(el, (dict, list)):
                    lines.append(f"{where}[]: {_compact(el)}")
                else:
                    emit(el, f"{where}[]")
        elif isinstance(node, str) and "\n" in node:
            lines.extend(f"{where}| {ln}" if where else ln for ln in node.split("\n"))
        else:
            lines.append(f"{where}: {node}" if where else str(node))

    emit(clean(data, []), "")
    return lines


_HTML_HINT = re.compile(
    r"<(?:!doctype|html|body|head|div|p|article|main|section|span|a|ul|li|h[1-6])\b", re.I
)
_NOISE_TAGS = [
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "svg",
    "canvas",
    "nav",
    "footer",
    "aside",
    "form",
]
_AD_SELECTORS = [
    "ins.adsbygoogle",
    "[id^=google_ads]",
    "[class*=advert]",
    "[id*=advert]",
    "[class*=sponsor]",
    "[aria-label=advertisement]",
    "[class*=cookie]",
    "[id*=cookie]",
]
_BLOCK_TAGS = [
    "p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "td", "th", "tr", "dt", "dd",
    "figcaption", "caption", "div", "section", "article", "header", "main", "br", "hr", "table", "ul",
    "ol", "dl", "title",
]  # fmt: skip


def looks_like_html(text: Any) -> bool:
    return isinstance(text, str) and len(_HTML_HINT.findall(text[:20000])) >= 2


def _soup(html: str):
    from bs4 import BeautifulSoup  # lazy: only HTML sources need it

    return BeautifulSoup(html, "html.parser")


def html_blocks(html: str, select: str | None = None, drop: list[str] | None = None) -> list[str]:
    """The readable text of a page as blocks (one per paragraph, heading, list item, cell). Scripts,
    styles, nav, footers, forms, common ad and cookie elements and the poll's own ``drop``
    selectors are removed first; ``select`` keeps only the watched part."""
    soup = _soup(html)
    for el in soup(_NOISE_TAGS):
        el.decompose()
    for sel in [*_AD_SELECTORS, *(drop or [])]:
        for el in soup.select(sel):
            el.decompose()
    roots = soup.select(select) if select else [soup.body or soup]
    if not roots:
        raise _pp().PrecheckError(f"detect.select {select!r} matched nothing on the page")
    out: list[str] = []
    for root in roots:
        for el in root.find_all(_BLOCK_TAGS):
            el.insert_before("\n")
            el.insert_after("\n")
        out.extend(_text_lines(root.get_text()))
    return out


def normalize(data: Any, opts: dict | None = None) -> list[str]:
    """The watched content as a list of blocks, the unit every later check works on."""
    opts = opts or {}
    if opts.get("path") and not isinstance(data, str):
        data = _pp().dig(data, str(opts["path"]))
    if isinstance(data, str) and looks_like_html(data):
        blocks = html_blocks(data, opts.get("select"), opts.get("drop"))
    elif isinstance(data, str):
        blocks = _text_lines(data)
    else:
        blocks = json_lines(data, opts.get("ignore"), bool(opts.get("sort_lists")))
    mask = _masker(opts.get("mask"))
    return [b for b in (mask(_WS.sub(" ", x).strip()) for x in blocks) if b]


def digest(blocks: list[str]) -> str:
    return "sha256:" + hashlib.sha256("\n".join(blocks).encode("utf-8")).hexdigest()


# ── fields ──────────────────────────────────────────────────────────────────────────────────────
_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


def _field_spec(spec: Any) -> dict:
    return dict(spec) if isinstance(spec, dict) else {"at": str(spec)}


def _regex_value(pattern: str, text: str) -> str:
    m = re.search(pattern, text, re.S)
    if not m:
        return ""
    return m.group(1) if m.groups() else m.group(0)


def extract_fields(data: Any, fields: dict, mask: Callable[[str], str]) -> dict[str, str]:
    """Each declared field's current value as text: a JSON ``path`` in structured data, a ``css``
    selector in a page, or a ``regex`` (group 1 if any) over the text. A shorthand string means the
    natural kind for the data (path for JSON, css for a page, regex for plain text). A field that is
    not found reads as ``""``: disappearing is a move too."""
    pp = _pp()
    is_html = looks_like_html(data)
    soup = _soup(data) if is_html else None
    out: dict[str, str] = {}
    for name, raw in (fields or {}).items():
        f = _field_spec(raw)
        val: Any = ""
        try:
            if f.get("regex"):
                val = _regex_value(f["regex"], data if isinstance(data, str) else _compact(data))
            elif f.get("css") or (is_html and f.get("at")):
                els = soup.select(f.get("css") or f["at"]) if soup is not None else []
                val = " | ".join(_WS.sub(" ", e.get_text(" ")).strip() for e in els)
            elif isinstance(data, str) and f.get("at"):
                val = _regex_value(f["at"], data)
            elif f.get("path") or f.get("at"):
                val = pp.dig(data, f.get("path") or f["at"])
        except pp.PrecheckError:
            val = ""
        out[str(name)] = mask(_WS.sub(" ", val if isinstance(val, str) else _compact(val)).strip())
    return out


def _as_number(text: str) -> float | None:
    m = _NUMBER.search(text or "")
    try:
        return float(m.group(0).replace(",", "")) if m else None
    except ValueError:
        return None


def field_moved(spec: Any, before: str, after: str) -> bool:
    """A field moved when its text differs, unless it declares ``min_change`` (absolute) or
    ``move_pct`` (fraction of the stored value) and both sides read as numbers that moved less."""
    if before == after:
        return False
    f = _field_spec(spec)
    if f.get("min_change") is None and f.get("move_pct") is None:
        return True
    a, b = _as_number(before), _as_number(after)
    if a is None or b is None:
        return True
    if f.get("min_change") is not None and abs(b - a) < float(f["min_change"]):
        return False
    if f.get("move_pct") is not None and a and abs(b - a) / abs(a) < float(f["move_pct"]):
        return False
    return True


# ── blocks: what was added, removed or edited ───────────────────────────────────────────────────
_KEY = re.compile(r"^([A-Za-z0-9_.\-\[\]]+)(?::|\|) ")
PAIR_MIN = 0.5  # character similarity for an old and a new block to count as one block, edited


def _key(block: str) -> str:
    m = _KEY.match(block)
    return m.group(1) if m and not m.group(1).endswith("[]") else ""


def _pairs(old: list[str], new: list[str]) -> list[tuple[int, int]]:
    """In-order pairs (i, j) of an old and a new block that are the same block, edited: the same
    field path (``status: ok`` → ``status: degraded``), or text at least PAIR_MIN alike. Blocks left
    unpaired are added or removed, never "edited", so the fuzzy checks cannot hide them."""
    out, start = [], 0
    for i, o in enumerate(old):
        best, best_j = 0.0, -1
        for j in range(start, len(new)):
            k = _key(o)
            score = 1.0 if k and k == _key(new[j]) else difflib.SequenceMatcher(None, o, new[j]).ratio()
            if score > best:
                best, best_j = score, j
        if best_j >= 0 and best >= PAIR_MIN:
            out.append((i, best_j))
            start = best_j + 1
    return out


def align(old: list[str], new: list[str]) -> tuple[list[dict], list[str], list[str]]:
    """Line up two versions block by block. Returns (edited pairs, added blocks, removed blocks).
    Unchanged runs are matched exactly; inside a run that differs, an old block is paired with a
    new one only when they are clearly the same block (see _pairs). Everything else is added or
    removed, so a new list item or paragraph is never mistaken for an edit of a neighbour."""
    edited, added, removed = [], [], []
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "insert":
            added.extend(new[j1:j2])
        elif op == "delete":
            removed.extend(old[i1:i2])
        elif op == "replace":
            o, n = old[i1:i2], new[j1:j2]
            pairs = _pairs(o, n)
            paired_o, paired_n = {i for i, _ in pairs}, {j for _, j in pairs}
            edited.extend({"before": o[i], "after": n[j]} for i, j in pairs)
            added.extend(b for j, b in enumerate(n) if j not in paired_n)
            removed.extend(b for i, b in enumerate(o) if i not in paired_o)
    return edited, added, removed


# ── SimHash (near-duplicate) ────────────────────────────────────────────────────────────────────
def _shingles(text: str, n: int = 3) -> list[str]:
    words = re.findall(r"\w+", text.lower())
    if len(words) < n:
        return [" ".join(words)] if words else []
    return [" ".join(words[i : i + n]) for i in range(len(words) - n + 1)]


def simhash(text: str) -> int:
    """64-bit SimHash over word 3-shingles."""
    v = [0] * 64
    for sh in _shingles(text):
        h = int.from_bytes(hashlib.blake2b(sh.encode("utf-8"), digest_size=8).digest(), "big")
        for i in range(64):
            v[i] += 1 if (h >> i) & 1 else -1
    return sum(1 << i for i in range(64) if v[i] > 0)


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


# ── embeddings: local, lazy, optional ───────────────────────────────────────────────────────────
_model = None


def embed(texts: list[str]) -> list[list[float]]:
    """Unit-length embeddings from the local fastembed model (no API cost). Loaded on first use,
    never at import. Raises when the model is unavailable: the caller falls through to the agent."""
    global _model
    if not texts:
        return []
    if os.environ.get("EVENTS_POLL_EMBEDDINGS", "1") == "0":
        raise RuntimeError("embeddings disabled (EVENTS_POLL_EMBEDDINGS=0)")
    if _model is None:
        from fastembed import TextEmbedding  # lazy: heavy, and only opted-in polls need it

        _model = TextEmbedding(
            os.environ.get("EVENTS_EMBED_MODEL", "BAAI/bge-small-en-v1.5"),
            cache_dir=os.environ.get("FASTEMBED_CACHE_PATH")
            or os.path.join(os.path.expanduser("~"), ".cache", "cuga", "fastembed"),
            local_files_only=os.environ.get("HF_HUB_OFFLINE", "0") == "1",
        )
    out = []
    for v in _model.embed(list(texts)):
        vec = [float(x) for x in v]
        n = math.sqrt(sum(x * x for x in vec)) or 1.0
        out.append([x / n for x in vec])
    return out


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# ── state ───────────────────────────────────────────────────────────────────────────────────────
def load_state(raw: str) -> dict:
    try:
        st = json.loads(raw) if raw else {}
    except ValueError:
        st = {}
    return st if isinstance(st, dict) and st.get("v") == STATE_VERSION else {}


def dump_state(st: dict) -> str:
    raw = json.dumps(st, ensure_ascii=False, separators=(",", ":"))
    if len(raw) > _env_int("EVENTS_POLL_STORE_CHARS", 2_000_000):
        # too big to keep the blocks: keep the hash only (the next change goes to the agent whole)
        raw = json.dumps({**st, "blocks": None}, ensure_ascii=False, separators=(",", ":"))
    return raw


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


# ── the checks, in order ────────────────────────────────────────────────────────────────────────
def evaluate(
    detect: dict | None,
    prev: dict,
    data: Any,
    now: float,
    *,
    source: dict | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
) -> Gate:
    """Run hash → fields → blocks → near_duplicate → embedding on one fetched result against the
    previous state ``prev`` (``load_state`` of the stored row). ``source`` carries the ETag and
    Last-Modified of a url fetch, kept for the next conditional request. The source check (304)
    happens before this, in the caller. Pure apart from the embedding call."""
    opts = {**DEFAULTS, **(detect or {})}
    mask = _masker(opts.get("mask"))
    blocks = normalize(data, opts)
    fields = extract_fields(data, opts["fields"], mask) if opts.get("fields") else {}
    state = {
        "v": STATE_VERSION,
        "hash": digest(blocks),
        "simhash": format(simhash("\n".join(blocks)), "016x"),
        "blocks": blocks,
        "fields": dict(prev.get("fields") or {}),
        "summary": prev.get("summary") or "",
        "etag": (source or {}).get("etag") or "",
        "last_modified": (source or {}).get("last_modified") or "",
        "checked_at": now,
    }
    notes: list[str] = []

    def gate(verdict: str, check: str, reason: str, changes: dict | None = None) -> Gate:
        return Gate(verdict, check, reason, state, changes or {}, notes)

    if not prev.get("hash"):
        state["fields"] = fields
        return gate("first", "first", f"first check: stored {len(blocks)} block(s)")
    if state["hash"] == prev["hash"]:
        return gate("unchanged", "hash", "content hash unchanged")

    old_blocks = prev.get("blocks")
    edited, added, removed = align(old_blocks or [], blocks)

    if opts.get("fields"):  # only the declared values matter
        moved = {}
        for name, spec in opts["fields"].items():
            before, after = str(prev.get("fields", {}).get(str(name), "")), fields.get(str(name), "")
            if field_moved(spec, before, after):
                moved[str(name)] = {"before": before, "after": after}
                state["fields"][str(name)] = after  # a small move keeps the old value (ratchet)
        if not moved:
            return gate("unchanged", "fields", "no watched field moved")
        changes = {"fields": moved, "edited": edited, "added": added, "removed": removed}
        return gate("changed", "fields", f"field(s) moved: {', '.join(moved)}", changes)

    if old_blocks is None:  # the previous version was too big to keep
        changes = {"edited": [], "added": [], "removed": [], "too_big": True}
        return gate("changed", "hash", "content changed (previous version too big to compare)", changes)
    changes = {"edited": edited, "added": added, "removed": removed}
    if not (edited or added or removed):
        return gate("unchanged", "blocks", "same blocks")
    if added or removed:  # new or removed content is never "rewording"
        return gate(
            "changed",
            "blocks",
            f"{len(added)} block(s) added, {len(removed)} removed, {len(edited)} edited",
            changes,
        )
    if len(edited) > int(opts["max_pairs"]):
        return gate("changed", "blocks", f"{len(edited)} block(s) edited (too many to compare)", changes)

    # only edits left: the opt-in fuzzy checks may call them rewording
    open_pairs, settled, ran = list(edited), [], []
    nd = opts.get("near_duplicate")
    if nd is not None:
        ran.append("near_duplicate")
        left = [p for p in open_pairs if hamming(simhash(p["before"]), simhash(p["after"])) > int(nd)]
        if len(left) < len(open_pairs):
            settled.append(f"{len(open_pairs) - len(left)} by near_duplicate")
        open_pairs = left
        if not open_pairs:
            return gate(
                "unchanged", "near_duplicate", f"{len(edited)} edited block(s), all within {nd} SimHash bits"
            )
    if opts.get("embedding"):
        ran.append("embedding")
        thr = float(opts["embedding_threshold"])
        try:
            vecs = (embed_fn or embed)([t[:2000] for p in open_pairs for t in (p["before"], p["after"])])
            sims = [cosine(vecs[2 * i], vecs[2 * i + 1]) for i in range(len(open_pairs))]
        except Exception as e:  # noqa: BLE001 — a failed check falls through to the agent
            notes.append(f"embedding check skipped: {type(e).__name__}: {str(e)[:120]}")
        else:
            left = [p for p, s in zip(open_pairs, sims) if s < thr]
            if not left:
                return gate(
                    "unchanged",
                    "embedding",
                    f"{len(open_pairs)} edited block(s) reworded (lowest similarity {min(sims):.3f} ≥ {thr})",
                )
            if len(left) < len(open_pairs):
                settled.append(f"{len(open_pairs) - len(left)} by embedding")
            open_pairs = left
    changes["edited"] = open_pairs  # pairs a fuzzy check settled are not shown to the agent
    extra = f" ({', '.join(settled)} settled)" if settled else ""
    return gate("changed", ran[-1] if ran else "blocks", f"{len(open_pairs)} edited block(s){extra}", changes)


# ── what the agent sees, and how its answer is checked ──────────────────────────────────────────
def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f" …(cut, {len(text) - limit} more chars)"


AGENT_RULES = (
    "The watched content changed since the last check. CHANGES lists only what differs (edited: "
    "before/after; added; removed; fields: before/after). Decide whether any of it matters for the "
    "GOAL. If none does, answer exactly NOTHING_NEW. Otherwise write the post, then on a NEW final "
    'line output EXACTLY <<SIGNAL {"changed": true, "evidence": ["<short exact quote from CHANGES>"], '
    '"summary": "<the key facts of the current content, 1-2 lines>"}>> — copy every evidence quote '
    "word for word from CHANGES (a quote that is not there makes the post count as no change)."
)


def for_agent(gate: Gate, goal: str) -> dict:
    """The data the agent gets when a change passed every check."""
    ch = gate.changes
    cur = "\n".join(gate.state.get("blocks") or [])
    return {
        "goal": goal,
        "previous_summary": gate.state.get("summary") or "(none yet)",
        "changes": {
            "fields": ch.get("fields") or {},
            "edited": [
                {"before": _cut(p["before"], 800), "after": _cut(p["after"], 800)}
                for p in (ch.get("edited") or [])[:30]
            ],
            "added": [_cut(b, 500) for b in (ch.get("added") or [])[:40]],
            "removed": [_cut(b, 300) for b in (ch.get("removed") or [])[:20]],
        },
        "current": _cut(cur, _env_int("EVENTS_POLL_AGENT_CURRENT_CHARS", 6000)),
    }


def post_lines(gate: Gate, limit: int = 3500) -> str:
    """deliver=tool: the changes as plain lines, no LLM."""
    ch, out = gate.changes, []
    for name, f in (ch.get("fields") or {}).items():
        out.append(f"~ {name}: {f['before'] or '(none)'} → {f['after'] or '(none)'}")
    for p in ch.get("edited") or []:
        out.append(f"✎ {_cut(p['after'], 300)}\n    was: {_cut(p['before'], 300)}")
    out += [f"+ {_cut(b, 300)}" for b in ch.get("added") or []]
    out += [f"− {_cut(b, 300)}" for b in ch.get("removed") or []]
    return _cut("Changed since the last check:\n" + "\n".join(out), limit)


def _squash(s: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\"'“”‘’`*_]", "", str(s))).strip().lower()


def verify_evidence(quotes: Any, changes: dict, current_blocks: list[str] | None = None) -> list[str]:
    """The agent's quotes that really occur in the CHANGED text (or, when the previous version was
    too big to diff, in the current content). A quote of unchanged text proves no change: it fails."""
    if isinstance(quotes, str):
        quotes = [quotes]
    if not isinstance(quotes, list):
        return []
    parts: list[str] = []
    for p in changes.get("edited") or []:
        parts += [p["before"], p["after"]]
    parts += list(changes.get("added") or []) + list(changes.get("removed") or [])
    for f in (changes.get("fields") or {}).values():
        parts += [f.get("before", ""), f.get("after", "")]
    if changes.get("too_big"):
        parts += list(current_blocks or [])
    hay = _squash("\n".join(parts))
    out = []
    for q in quotes:
        sq = _squash(q).strip(" .…")
        if len(sq) >= 3 and sq in hay:
            out.append(str(q))
    return out


# ── the source check: a conditional GET ─────────────────────────────────────────────────────────
def _public_host(host: str) -> bool:
    """True when every address the host resolves to is public (no requests into the cluster)."""
    if os.environ.get("EVENTS_FETCH_ALLOW_PRIVATE", "0") == "1":
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return bool(infos)


async def fetch_url(url: str, *, etag: str = "", last_modified: str = "", timeout: float = 30.0) -> dict:
    """GET ``url`` with If-None-Match / If-Modified-Since. Returns ``{"status": 304}`` or
    ``{"status": 200, "data", "etag", "last_modified"}`` (data parsed when the body is JSON).
    Follows up to 5 redirects, each checked to be http(s) on a public address."""
    import httpx

    err = _pp().PrecheckError
    headers = {"User-Agent": "cuga-events-poll/1.0", "Accept": "text/html,application/json,text/plain,*/*"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    cur = url
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as c:
        for _ in range(6):
            p = urlparse(cur)
            if p.scheme not in ("http", "https") or not p.hostname:
                raise err(f"url must be http(s): {cur!r}")
            if not _public_host(p.hostname):
                raise err(f"url host {p.hostname!r} is not a public address")
            try:
                r = await c.get(cur, headers=headers)
            except Exception as e:  # noqa: BLE001
                raise err(f"fetch failed: {type(e).__name__}: {e or '(no detail)'}") from e
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                cur = urljoin(cur, r.headers["location"])
                continue
            if r.status_code == 304:
                return {"status": 304}
            if r.status_code != 200:
                raise err(f"fetch {cur} → HTTP {r.status_code}")
            data: Any = r.text
            if "json" in (r.headers.get("content-type") or ""):
                try:
                    data = r.json()
                except ValueError:
                    pass
            return {
                "status": 200,
                "data": data,
                "etag": r.headers.get("etag") or "",
                "last_modified": r.headers.get("last-modified") or "",
            }
    raise err("too many redirects")
