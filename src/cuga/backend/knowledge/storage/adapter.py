"""Knowledge vector store on top of LocalEmbeddingStore / ProdEmbeddingStore."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from cuga.backend.knowledge import lexical
from cuga.backend.knowledge.storage.schema import knowledge_embedding_schema
from cuga.backend.knowledge.vector_store_base import VectorStoreAdapter
from cuga.config import get_service_instance_id, get_tenant_id
from loguru import logger

# Keyword (FTS5) table columns. Only the terms column is indexed; it holds
# ``lexical.terms(chunk_text)``, and its name carries the tokenizer version. A table without
# that column or without the tenant columns is rebuilt from the vector table
# (``_ensure_fts_table``).
_TERMS_COLUMN = f"terms_v{lexical.VERSION}"
_FTS_STORED_COLUMNS = "chunk_id, tenant_id, instance_id, source, filename, page, section_path, chunk_text"


# Rows per write transaction when a keyword table is rebuilt: about 0.7 s each at 300-word chunks,
# so uploads to other collections in the same file get the lock in between.
_FTS_BUILD_BATCH = 2000
_FTS_BUILD_PAUSE_S = 0.2


def _fts_create_sql(name: str) -> str:
    """The keyword table. Terms are pre-split, so its tokenizer only splits on the spaces between them."""
    return (
        f"CREATE VIRTUAL TABLE {name} USING fts5("
        "chunk_id UNINDEXED, tenant_id UNINDEXED, instance_id UNINDEXED, source UNINDEXED, "
        "filename UNINDEXED, page UNINDEXED, section_path UNINDEXED, chunk_text UNINDEXED, "
        f"{_TERMS_COLUMN}, tokenize=\"unicode61 remove_diacritics 0 categories 'L* M* N* Co'\")"
    )


def _section_path_of(meta_json: Any) -> str:
    """``section_path`` from a chunk's ``meta_json``, or ``""`` when absent or unreadable."""
    try:
        return str(json.loads(meta_json or "{}").get("section_path", "") or "")
    except (json.JSONDecodeError, TypeError, AttributeError):
        return ""


def _pg_tsvector(text: str) -> str:
    """``lexical.terms`` as a tsvector literal with positions. Postgres stores the literal's
    lexemes as they are, so its locale and text-search parser never re-split a term."""
    return " ".join(f"'{term}':{pos}" for pos, term in enumerate(lexical.terms(text or ""), start=1))


# One Postgres keyword backfill batch: the next 500 rows without terms, in primary-key order after
# ($1, $2, $3). A partial index holds just the rows without terms (_pg_todo_index), so a batch
# reads only those, and a check that finds none is one index probe. Each batch starts where the
# last one ended, so it never re-reads the rows it just filled.
_PG_FILL_BATCH = (
    "SELECT tenant_id, instance_id, id, chunk_text FROM {table} "
    "WHERE " + _TERMS_COLUMN + " IS NULL AND (tenant_id, instance_id, id) > ($1, $2, $3) "
    "ORDER BY tenant_id, instance_id, id LIMIT 500"
)
# How often an adapter checks again for rows stored without terms after its backfill. During a
# rolling upgrade, a replica of an earlier version does not know the column and keeps storing
# chunks without it; this check indexes them once the new replicas see them.
_PG_TERMS_RECHECK_S = 60.0


def _pg_todo_index(table: str) -> str:
    return f"idx_{hashlib.sha256(table.encode()).hexdigest()[:16]}_{_TERMS_COLUMN}_todo"


def _pg_tsquery(group: list[str]) -> str:
    """One query group as a tsquery literal: its terms adjacent and in order (``<->``)."""
    return " <-> ".join(f"'{term}'" for term in group)


# The Postgres keyword score is BM25, which needs the collection's chunk count, average chunk length
# and each query word's document frequency. Counting them inside every query made each search
# O(chunks in the tenant's scope): 1.5 s at the median and 3.8 s at p95 on 125,000 chunks. They
# change slowly, so they are kept for ``_PG_STATS_TTL_S`` and dropped by any write through this
# adapter. A stale value only moves scores a little: the candidates always come from the live table.
_PG_STATS_TTL_S = 60.0
_PG_STATS_MAX_DF = 4096  # word frequencies kept per scope
_PG_STATS_MAX_SCOPES = 256  # scopes kept per table; the oldest is dropped for a new one
_PG_STATS_SAMPLE = 3000  # chunks averaged for the average length
_PG_IDF_FLOOR = 1e-6  # the weight of a word in half the chunks or more, as SQLite's FTS5 floors it


@dataclass
class _PgScopeStats:
    n: float  # chunks in the scope
    avgdl: float  # average distinct terms per chunk
    expires: float
    df: dict[str, float] = field(default_factory=dict)  # tsquery literal -> chunks it matches


class _PgKeywordStats:
    """The statistics of one keyword table, per (tenant_id, instance_id) scope, safe to share
    between the worker threads that run keyword searches."""

    def __init__(self, ttl_s: float = _PG_STATS_TTL_S, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._scopes: dict[tuple[str, str], _PgScopeStats] = {}
        self._generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, scope: tuple[str, str]) -> _PgScopeStats | None:
        with self._lock:
            stats = self._scopes.get(scope)
            if stats is not None and self._clock() >= stats.expires:
                del self._scopes[scope]
                return None
            return stats

    def put(self, scope: tuple[str, str], n: float, avgdl: float, generation: int) -> _PgScopeStats:
        """Keep counts taken after ``generation`` was read, unless a write has invalidated since:
        counts that raced a write serve their own search and are not kept."""
        stats = _PgScopeStats(n, avgdl, self._clock() + self._ttl)
        with self._lock:
            if generation == self._generation:
                if scope not in self._scopes and len(self._scopes) >= _PG_STATS_MAX_SCOPES:
                    del self._scopes[next(iter(self._scopes))]
                self._scopes[scope] = stats
        return stats

    def known_df(self, stats: _PgScopeStats, queries: list[str]) -> dict[str, float]:
        with self._lock:
            return {q: stats.df[q] for q in queries if q in stats.df}

    def remember_df(self, stats: _PgScopeStats, dfs: dict[str, float]) -> None:
        with self._lock:
            if len(stats.df) + len(dfs) > _PG_STATS_MAX_DF:
                stats.df.clear()
            stats.df.update(dfs)

    def invalidate(self, scope: tuple[str, str] | None = None) -> None:
        """Forget one scope's statistics, or every scope's."""
        with self._lock:
            self._generation += 1
            if scope is None:
                self._scopes.clear()
            else:
                self._scopes.pop(scope, None)


def _pg_scoring_groups(queries: list[str], dfs: list[float], n: float) -> list[tuple[str, float]]:
    """The query groups to score and match, as (tsquery, idf).

    A group in half the chunks or more has an idf at its floor and adds about 1e-6 to a score, yet
    matching it reads most of the table. Such groups are left out, unless every group is one: then
    all are kept, as before, so a query of only common words still returns chunks.
    """
    scored = []
    for query, df in zip(queries, dfs):
        df = min(df, n)  # counted live against a count that can be a minute old
        idf = max(math.log((n - df + 0.5) / (df + 0.5)), _PG_IDF_FLOOR)
        scored.append((query, idf, df < n / 2))
    live = [(query, idf) for query, idf, above_floor in scored if above_floor]
    return live or [(query, idf) for query, idf, _ in scored]


def _doc_from_row(chunk_text: Any, meta_json: Any) -> Document:
    """A knowledge chunk row (``chunk_text``, ``meta_json``) as a Document."""
    try:
        extra = json.loads(meta_json) if meta_json else {}
    except (json.JSONDecodeError, TypeError):
        extra = {}
    page = extra.get("page", -1)
    metadata: dict[str, Any] = {
        "source": extra.get("source", ""),
        "filename": extra.get("filename", ""),
        "page": None if page == -1 else page,
    }
    # Restore section_path when it was preserved at ingest. Empty values are omitted to keep
    # result envelopes lean for non-Docling formats (txt, plain markdown).
    if extra.get("section_path"):
        metadata["section_path"] = extra["section_path"]
    return Document(page_content=str(chunk_text or ""), metadata=metadata)


# Strict whitelist for collection names. The engine sanitises upstream
# (any non-[a-zA-Z0-9_] char becomes _) but the adapter is a public
# class and nothing in its constructor enforces that invariant. Catching
# a bad name at __init__ converts a corrupted DDL statement (data
# corruption / SQL-injection footgun) into a clear ValueError at
# construction time.
_COLLECTION_CHARS_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_]+$")
# Names used as table names unchanged. PostgreSQL folds unquoted identifiers to lower case
# and the store requires lower case; both backends get at most 63 characters.
_SQLITE_TABLE_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_]{1,63}$")
_POSTGRES_TABLE_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
# Every mapped table starts with this prefix, and no name used as it is may start with it, so a
# mapped table can never be another collection's table. 32 hex digits keep the digest out of reach
# of a search for a second name with the same table.
_MAPPED_TABLE_PREFIX = "kbh_"
_TABLE_DIGEST_LENGTH = 32


def _table_name(collection: str, *, postgres: bool) -> str:
    """Return the table that holds ``collection``'s chunks.

    A name the backend accepts is used as it is, so existing tables keep their names. Any other
    name (an agent id with upper case on PostgreSQL, a name longer than 63 characters, or one that
    starts with the mapped prefix) maps to the prefix, its lower-case start and a digest of the full
    name, so two collections never share a table.
    """
    valid = (_POSTGRES_TABLE_RE if postgres else _SQLITE_TABLE_RE).fullmatch(collection)
    if valid and not collection.lower().startswith(_MAPPED_TABLE_PREFIX):
        return collection
    digest = hashlib.sha256(collection.encode("ascii")).hexdigest()[:_TABLE_DIGEST_LENGTH]
    stem = collection.lower()[: 63 - len(_MAPPED_TABLE_PREFIX) - len(digest) - 1]
    return f"{_MAPPED_TABLE_PREFIX}{stem}_{digest}"


# One keyword-table setup lock per SQLite file and table, shared by every adapter in the process.
# The engine caches one adapter per collection but can evict it while it rebuilds, and the next
# call then gets a new adapter for the same table; both stage the rebuild in one table, so they
# must take turns. Other processes never write this file: it lives in the knowledge directory,
# which one engine per process holds (the engine's single-writer lock).
_FTS_SETUP_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_FTS_SETUP_LOCKS_GUARD = threading.Lock()


def _fts_setup_lock(db_path: str, table: str) -> threading.Lock:
    with _FTS_SETUP_LOCKS_GUARD:
        return _FTS_SETUP_LOCKS.setdefault((os.path.realpath(db_path), table), threading.Lock())


class StorageBackedKnowledgeVectorStore(VectorStoreAdapter):
    """Knowledge chunks in sqlite-vec (local) or pgvector (prod) with tenant/instance scope."""

    def __init__(
        self,
        collection: str,
        embeddings: Embeddings,
        *,
        local_db_path: str = "",
        postgres_url: str = "",
        embedding_batch_size: int = 64,
        embedding_concurrency: int = 4,
        embedder_is_network: bool = False,
        vector_insert_batch_size: int = 200,
    ):
        if postgres_url:
            self._use_prod = True
            self._postgres_url = postgres_url
            self._local_db_path = ""
        elif local_db_path:
            self._use_prod = False
            self._local_db_path = local_db_path
            self._postgres_url = ""
        else:
            raise ValueError(
                "Knowledge storage vector store requires local_db_path (storage_local) or postgres_url (storage_prod)"
            )
        # F5 — defense in depth. Engine layer already sanitises
        # collection names (any non-[a-zA-Z0-9_] char becomes _), but
        # the adapter is a public class — any future caller that
        # constructs it without going through the engine could land an
        # arbitrary string in DDL/DML interpolations below. Catching it
        # here turns a corrupted CREATE TABLE statement into a clear
        # ValueError at construction time.
        if not _COLLECTION_CHARS_RE.fullmatch(collection):
            raise ValueError(
                f"collection name {collection!r} contains characters not in "
                f"[A-Za-z0-9_]. The adapter interpolates this into DDL "
                f"so arbitrary names risk SQL injection / DDL corruption."
            )
        # The table that holds this collection's chunks; ``collection`` stays the name everywhere else.
        self._collection = _table_name(collection, postgres=bool(postgres_url))
        self._embeddings = embeddings
        self._embedding_batch_size = max(1, int(embedding_batch_size))
        self._embedding_concurrency = max(1, int(embedding_concurrency))
        self._embedder_is_network = bool(embedder_is_network)
        # ``vector_insert_batch_size`` caps the size of each ``add_many``
        # transaction. Protects prod (pgvector) from issues that surface only
        # at very large batches: a single multi-thousand-row transaction can
        # exceed ``command_timeout``, hold the HNSW write lock for long
        # enough to block readers, and balloon asyncpg's binary-protocol
        # buffer. Locally (sqlite-vec) the value is harmless.
        self._vector_insert_batch_size = max(1, int(vector_insert_batch_size))
        self._store: Any = None
        self._dim: int | None = None
        self._fts_ready = False
        self._pg_recheck_at = 0.0  # when to look again for rows stored without terms
        self._pg_ensure_lock = threading.Lock()  # one Postgres keyword backfill at a time
        self._pg_stats = _PgKeywordStats()
        # One keyword-table setup at a time in this process, across adapters (_fts_setup_lock). A
        # re-index of an old table holds SQLite's write lock for about a minute per 50,000 chunks:
        # searches skip the keyword leg meanwhile, and writes wait for it here instead of timing
        # out on the lock.
        self._fts_ensure_lock = (
            threading.Lock() if self._use_prod else _fts_setup_lock(self._local_db_path, self._fts_table())
        )

    @property
    def embeddings(self) -> Embeddings:
        return self._embeddings

    def _scope(self) -> dict[str, str]:
        return {"tenant_id": get_tenant_id(), "instance_id": get_service_instance_id()}

    def _pg_stats_key(self) -> tuple[str, str]:
        scope = self._scope()
        return scope["tenant_id"], scope["instance_id"]

    def _ensure_store(self) -> None:
        if self._store is not None:
            return
        dim = len(self._embeddings.embed_query("probe"))
        schema = knowledge_embedding_schema(dim)
        if self._use_prod:
            from cuga.backend.storage.embedding.prod import ProdEmbeddingStore

            self._store = ProdEmbeddingStore(self._postgres_url, self._collection, schema)
        else:
            from cuga.backend.storage.embedding.local import LocalEmbeddingStore

            self._store = LocalEmbeddingStore(self._local_db_path, self._collection, schema)
        self._dim = dim
        logger.info(
            "Knowledge storage-backed vector store ready: collection={} dim={} prod={}",
            self._collection,
            dim,
            self._use_prod,
        )

    def _run_embedding_coro(self, coro):
        """Run async embedding store work on a short-lived loop; close prod asyncpg pool afterward.

        ``ProdEmbeddingStore`` pools are tied to the event loop. ``KnowledgeEngine`` invokes
        search/add from worker threads via ``asyncio.run`` / ``asyncio.to_thread``, so each run
        must not reuse a pool from a previous closed loop.
        """

        async def _wrapped():
            try:
                return await coro
            finally:
                if self._use_prod and self._store is not None:
                    from cuga.backend.storage.embedding.prod import ProdEmbeddingStore

                    if isinstance(self._store, ProdEmbeddingStore):
                        await self._store.close_pool()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_wrapped())
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(_wrapped())).result()

    def _l2_similarity(self, distance: float) -> float:
        """Map sqlite-vec L2 distance to [0, 1] (higher = nearer)."""
        d = max(0.0, float(distance))
        return min(1.0, 1.0 / (1.0 + d))

    @staticmethod
    def _cosine_similarity(distance: float) -> float:
        d = float(distance)
        return max(0.0, min(1.0, 1.0 - d))

    # ------------------------------------------------------------------
    # BM25 / lexical retrieval: an FTS5 sidecar table on SQLite, a tsvector
    # column on the knowledge table itself on Postgres
    # Terms come from ``knowledge.lexical`` for both the index and the query,
    # so matching is the same in every language and on every backend.
    # ------------------------------------------------------------------
    #
    # We maintain a parallel FTS5 virtual table per collection so a
    # keyword query like ``"Amit"`` or ``"401k"`` can be ranked by BM25
    # alongside the dense (semantic) search. RRF fusion happens in the
    # engine; the adapter only owns lifecycle + per-leg retrieval.
    #
    # Design choices:
    #  - Mirror columns into FTS so a search hit returns full Document
    #    metadata in one query (no JOIN, no chunk_id → main lookup).
    #  - Lazy create: the FTS table is created on first use. A collection
    #    ingested before the FTS leg existed stays dense-only until re-ingested;
    #    one indexed by an older tokenizer is re-indexed from its stored text.
    #  - Graceful degrade: every public method tolerates "FTS not yet
    #    materialised" and returns ``[]`` rather than raising. This is
    #    what lets ``engine.search_with_stats`` always call
    #    ``adapter.search_lexical`` unconditionally.

    def _fts_table(self) -> str:
        return f"{self._collection}__fts"

    def _fts_connect(self):
        """Open a SQLite connection configured for safe concurrent use.

        F4 — every FTS code path goes through this helper to guarantee:

          ``PRAGMA journal_mode = WAL``
            Default DELETE-mode journal takes an exclusive lock that
            blocks every concurrent reader during a write. With WAL,
            readers and writers no longer block each other — critical
            when an in-flight ``add_documents`` overlaps with
            ``search_lexical`` calls (very normal for cuga: user uploads
            a doc, then immediately queries it).
            WAL is a persistent setting at the DB level — re-applying
            it on every connect is cheap (a single PRAGMA) and prevents
            "I forgot to enable WAL once at setup" regressions.

          ``PRAGMA busy_timeout = 5000``
            5 second wait before SQLITE_BUSY is raised. Under WAL the
            only contention left is the brief checkpoint window; 5s is
            an order of magnitude more than that needs.

          ``PRAGMA synchronous = NORMAL``
            WAL's recommended pairing — safer than OFF, faster than
            FULL. We don't store irreplaceable data in FTS (it's
            derived from chunk_text in the main vec0 table), so a
            slight power-loss durability tradeoff is acceptable for the
            ~30% write throughput improvement.
        """
        conn = sqlite3.connect(self._local_db_path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA synchronous = NORMAL")
        except Exception as exc:  # noqa: BLE001 — never block ingest/search on a PRAGMA failure
            logger.debug(f"PRAGMA application failed (continuing with defaults): {exc}")
        return conn

    @staticmethod
    def _fts_match(query: str) -> str | None:
        """FTS5 MATCH expression: any query group, each group's terms as a phrase.

        OR, not AND: RRF already rewards chunks found by both legs, and BM25 ranks chunks with
        more of the terms first. Terms hold only letters, marks and digits, so quoting them
        cannot inject FTS5 syntax. ``None`` when the query has no terms.
        """
        groups = lexical.query_groups(query)
        return " OR ".join(f'"{" ".join(group)}"' for group in groups) if groups else None

    def _fts_state(self, conn) -> str:
        """``missing``, ``stale`` (another tokenizer version, or no tenant columns) or ``current``."""
        # The column list, not the CREATE text: a collection named e.g. "hr_terms_v1" would match it.
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({self._fts_table()})")}
        if not columns:
            return "missing"
        return "current" if {_TERMS_COLUMN, "tenant_id"} <= columns else "stale"

    def _ensure_fts_table(self, conn, wait: bool = True) -> bool:
        """Create the FTS table, rebuilt from the vector table when it is missing or stale.

        The keyword index is derived data: every chunk's id, tenant, instance, source, page and
        text are in the vector table. So a collection ingested before the keyword index existed,
        or indexed by another tokenizer, or without tenant columns, gets a complete index here.

        Checked once per adapter. The write lock is taken only when there is work, and the
        state is re-read under it, so concurrent adapters rebuild a table once. The rebuild is
        one transaction; callers close the connection, which rolls back a failed attempt.
        ``False`` only when ``wait`` is false and another call in this process is setting the
        table up.
        """
        if self._fts_ready:
            return True
        if not self._fts_ensure_lock.acquire(blocking=wait):
            return False
        try:
            self._ensure_fts_table_locked(conn)
        finally:
            self._fts_ensure_lock.release()
        return True

    def _ensure_fts_table_locked(self, conn) -> None:
        if self._fts_ready:
            return
        if self._fts_state(conn) != "current":
            table = self._fts_table()
            # Every collection writes to this database file, and SQLite waits 5 s for its write
            # lock: a rebuild that held it for one long transaction (16 s at 50,000 chunks of 300
            # words) made uploads to other collections fail with "database is locked". So the
            # chunks are read and tokenized without the lock, written to a staging table in short
            # transactions, and swapped in by one short transaction that reconciles the chunks
            # deleted or stored meanwhile.
            rows = self._fts_rows_from_vectors(conn)
            build = f"{table}_build"
            if rows is not None:
                conn.execute(f"DROP TABLE IF EXISTS {build}")  # a leftover from an interrupted rebuild
                conn.execute(_fts_create_sql(build))
                insert = f"INSERT INTO {build} ({_FTS_STORED_COLUMNS}, {_TERMS_COLUMN}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                for start in range(0, len(rows), _FTS_BUILD_BATCH):
                    conn.execute("BEGIN IMMEDIATE")
                    conn.executemany(insert, rows[start : start + _FTS_BUILD_BATCH])
                    conn.commit()
                    # A waiting writer checks the lock about every 100 ms; without a gap it would
                    # rarely catch one between batches and could still wait past its 5 s.
                    time.sleep(_FTS_BUILD_PAUSE_S)
            conn.execute("BEGIN IMMEDIATE")
            state = self._fts_state(conn)
            if state == "current":  # another adapter finished first
                if rows is not None:
                    conn.execute(f"DROP TABLE {build}")
            else:
                if state == "stale":
                    conn.execute(f"DROP TABLE {table}")
                if rows is None:
                    conn.execute(_fts_create_sql(table))
                else:
                    # Chunks deleted since the read must not come back as keyword hits; chunks
                    # stored since are few, so they are tokenized under the lock.
                    conn.execute(
                        f"DELETE FROM {build} WHERE chunk_id NOT IN (SELECT id FROM {self._collection})"
                    )
                    conn.create_function("lexical_terms", 1, lambda text: " ".join(lexical.terms(text or "")))
                    conn.create_function("section_path_of", 1, _section_path_of)
                    late = conn.execute(
                        f"INSERT INTO {build} ({_FTS_STORED_COLUMNS}, {_TERMS_COLUMN}) "
                        "SELECT id, tenant_id, instance_id, source, filename, page, "
                        f"section_path_of(meta_json), chunk_text, lexical_terms(chunk_text) FROM {self._collection} "
                        f"WHERE id NOT IN (SELECT chunk_id FROM {build})"
                    ).rowcount
                    conn.execute(f"ALTER TABLE {build} RENAME TO {table}")
                    logger.info(
                        "Built keyword table {} (tokenizer v{}) from {} stored chunks",
                        table,
                        lexical.VERSION,
                        len(rows) + late,
                    )
            conn.commit()
        self._fts_ready = True

    def _fts_rows_from_vectors(self, conn) -> list[tuple] | None:
        """A keyword row per stored chunk, read and tokenized without the write lock; ``None``
        when the collection has no vector table yet."""
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (self._collection,)).fetchone():
            return None
        import sqlite_vec

        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
        return [
            (
                cid,
                tenant,
                instance,
                source,
                filename,
                page,
                _section_path_of(meta),
                text,
                " ".join(lexical.terms(text or "")),
            )
            for cid, tenant, instance, source, filename, page, meta, text in conn.execute(
                f"SELECT id, tenant_id, instance_id, source, filename, page, meta_json, chunk_text FROM {self._collection}"
            ).fetchall()
        ]

    def _pg_keyword_run(self, work):
        """Run ``work(conn)`` on a connection of its own. The engine runs the dense and keyword
        legs concurrently, each in a thread with its own event loop, so the dense store's pool
        (bound to one loop, and closed after each dense call) cannot be shared."""

        async def _go():
            import asyncpg

            conn = await asyncpg.connect(self._postgres_url, command_timeout=60)
            try:
                return await work(conn)
            finally:
                await conn.close()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_go())
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(_go())).result()

    async def _pg_ensure_terms(self, conn) -> bool:
        """Add the Postgres keyword column and its indexes if missing, then fill every row
        without terms (rows ingested before the column existed, or whose term write failed).

        The column lives on the knowledge table, so tenant scope, deletes and drops apply to it
        with no extra code. Set up once per adapter, and filled again at most every
        ``_PG_TERMS_RECHECK_S`` for rows an earlier version stores meanwhile. ``False`` when the
        table does not exist yet.
        """
        if self._fts_ready and time.monotonic() < self._pg_recheck_at:
            return True
        # One backfill per adapter. Concurrent keyword calls skip it rather than scan the same rows
        # again and hold more connections; before the first one completes, their keyword leg is
        # empty this once.
        if not self._pg_ensure_lock.acquire(blocking=False):
            return self._fts_ready
        try:
            return await self._pg_add_and_fill_terms(conn)
        finally:
            self._pg_ensure_lock.release()

    async def _pg_add_and_fill_terms(self, conn) -> bool:
        table = self._collection
        if not self._fts_ready:
            if await conn.fetchval("SELECT to_regclass($1)", table) is None:
                return False
            has_column = await conn.fetchval(
                "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass($1) AND attname = $2 AND NOT attisdropped",
                table,
                _TERMS_COLUMN,
            )
            todo = _pg_todo_index(table)
            if not has_column or await conn.fetchval("SELECT to_regclass($1)", todo) is None:
                index = f"idx_{hashlib.sha256(table.encode()).hexdigest()[:16]}_{_TERMS_COLUMN}"
                async with conn.transaction():  # column and indexes together, or none
                    # ALTER TABLE queues behind any open transaction on the table, and every query
                    # on the table queues behind the ALTER. Give up after 2 s; the next keyword call
                    # retries.
                    await conn.execute("SET LOCAL lock_timeout = '2s'")
                    if not has_column:
                        await conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_TERMS_COLUMN} tsvector"
                        )
                        await conn.execute(
                            f"CREATE INDEX IF NOT EXISTS {index} ON {table} USING gin ({_TERMS_COLUMN})"
                        )
                    await conn.execute(
                        f"CREATE INDEX IF NOT EXISTS {todo} ON {table} (tenant_id, instance_id, id) "
                        f"WHERE {_TERMS_COLUMN} IS NULL"
                    )
        # ponytail: one pass on first use; a very large collection pays it on its first query.
        # Move it to engine warmup if that first-query latency matters.
        filled, after = 0, ("", "", "")
        while rows := await conn.fetch(_PG_FILL_BATCH.format(table=table), *after):
            after = (rows[-1]["tenant_id"], rows[-1]["instance_id"], rows[-1]["id"])
            await conn.executemany(
                f"UPDATE {table} SET {_TERMS_COLUMN} = $1::text::tsvector "
                f"WHERE id = $2 AND tenant_id = $3 AND instance_id = $4 AND {_TERMS_COLUMN} IS NULL",
                [(_pg_tsvector(r["chunk_text"]), r["id"], r["tenant_id"], r["instance_id"]) for r in rows],
            )
            filled += len(rows)
        if filled:
            logger.info("Indexed keyword terms for {} chunks stored without them in {}", filled, table)
        self._fts_ready = True
        self._pg_recheck_at = time.monotonic() + _PG_TERMS_RECHECK_S
        return True

    def _pg_batch_terms(self, batch: list[tuple[str, list[float], dict[str, Any]]], bare: list[bool]):
        """The keyword terms of one ``add_many`` batch, written in the INSERT that stores the
        chunks: once the keyword column exists, no chunk is stored without terms, even if the
        process dies. A second UPDATE of the same rows would write every chunk into the vector
        (HNSW) index twice, since the terms column is indexed and the update cannot be in place.

        Without the column (a collection from before keyword search, or a new table) the rows go
        in bare, and ``bare`` records it. Adding the column waits for this transaction to end, and
        the backfill that runs after it fills them; until the column exists no adapter has marked
        its terms complete.
        """
        table = self._collection
        terms = [_pg_tsvector(meta.get("chunk_text", "") or "") for _cid, _embedding, meta in batch]

        async def _columns(conn) -> dict[str, tuple[str, list[str]]]:
            # The INSERT's own lock, taken before the check: adding the column needs a lock that
            # conflicts with it, so the column cannot appear between this check and the insert.
            await conn.execute(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE")
            if await conn.fetchval(
                "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass($1) AND attname = $2 AND NOT attisdropped",
                table,
                _TERMS_COLUMN,
            ):
                return {_TERMS_COLUMN: ("::text::tsvector", terms)}
            bare.append(True)
            return {}

        return _columns

    async def _pg_scope_stats(self, conn, scope: tuple[str, str], left: Callable[[], float]) -> _PgScopeStats:
        """The scope's chunk count and average length: cached, or counted now.

        The average comes from the 3,000 chunks with the lowest ids, an index range scan on the
        primary key (tenant, instance, id). Ids are random uuids, so they are a random sample, and
        the cost is the same however big the table or the scope: averaging every chunk's terms is
        what made each search O(chunks). A scope of fewer chunks is averaged whole.
        """
        stats = self._pg_stats.get(scope)
        if stats is not None:
            return stats
        generation = self._pg_stats.generation  # counts that race a write are not kept
        n = await conn.fetchval(
            f"SELECT count(*) FROM {self._collection} WHERE tenant_id = $1 AND instance_id = $2",
            *scope,
            timeout=left(),
        )
        avgdl = await conn.fetchval(
            f"SELECT avg(length({_TERMS_COLUMN})) FROM (SELECT {_TERMS_COLUMN} FROM {self._collection} "
            f"WHERE tenant_id = $1 AND instance_id = $2 ORDER BY id LIMIT {_PG_STATS_SAMPLE}) AS sample",
            *scope,
            timeout=left(),
        )
        return self._pg_stats.put(scope, float(n), max(float(avgdl or 1.0), 1.0), generation)

    async def _pg_group_dfs(
        self,
        conn,
        stats: _PgScopeStats,
        scope: tuple[str, str],
        queries: list[str],
        left: Callable[[], float],
    ) -> list[float]:
        """How many chunks of the scope match each query group: cached, or counted now through the
        GIN index (one count per group not seen since the stats were taken)."""
        dfs = self._pg_stats.known_df(stats, queries)
        missing = [q for q in dict.fromkeys(queries) if q not in dfs]
        if missing:
            rows = await conn.fetch(
                f"SELECT g.q, df.df FROM unnest($1::text[]) AS g(q) CROSS JOIN LATERAL ("
                f"SELECT count(*)::float8 AS df FROM {self._collection} "
                f"WHERE tenant_id = $2 AND instance_id = $3 AND {_TERMS_COLUMN} @@ g.q::tsquery) df",
                missing,
                *scope,
                timeout=left(),
            )
            counted = {r["q"]: float(r["df"]) for r in rows}
            self._pg_stats.remember_df(stats, counted)
            dfs.update(counted)
        return [dfs[q] for q in queries]

    def _pg_search_lexical(self, groups: list[list[str]], k: int) -> list[tuple[Any, Any, float]]:
        from cuga.backend.knowledge.engine import _KEYWORD_LEG_BUDGET_S

        key = self._pg_stats_key()

        async def _search(conn):
            if not await self._pg_ensure_terms(conn):
                return []
            # The engine drops a keyword search slower than this anyway; the server then cancels
            # it instead of running on for command_timeout. One limit for the statistics queries
            # and the search together.
            deadline = time.monotonic() + _KEYWORD_LEG_BUDGET_S

            def left() -> float:
                return max(deadline - time.monotonic(), 0.001)

            # SQLite FTS5's BM25 formula (k1 1.2, b 0.75). Each query group gets FTS5's inverse
            # document frequency in the caller's scope, floored near zero: a group in half or more
            # of the chunks adds nothing, as "the" should not, so it is not matched or scored at
            # all (``_pg_scoring_groups``). Its count in the chunk (ts_rank_cd with unit weights: 1
            # per match) saturates, and the chunk's length, against the scope's average,
            # normalises it. One difference: the length here is the chunk's distinct terms (a
            # tsvector has one entry per term), where FTS5 counts every token. So a chunk that
            # repeats its words counts as shorter here, and can rank above a chunk that SQLite puts
            # first. The chunk count, average length and per-group counts are cached (see
            # ``_PgKeywordStats``) and passed in: candidates come from one indexed match on the
            # union of the scored groups, and only they are read.
            stats = await self._pg_scope_stats(conn, key, left)
            queries = [_pg_tsquery(group) for group in groups]
            scoring = _pg_scoring_groups(
                queries, await self._pg_group_dfs(conn, stats, key, queries, left), stats.n
            )
            return await conn.fetch(
                f"""
                WITH w AS MATERIALIZED (
                    SELECT g.q::tsquery AS q, g.idf FROM unnest($1::text[], $2::float8[]) AS g(q, idf)
                )
                SELECT c.chunk_text, c.meta_json,
                       (SELECT sum(w.idf * t.tf * 2.2 / (t.tf + 1.2 * (0.25 + 0.75 * length(d.tv) / $5::float8)))
                        FROM w CROSS JOIN LATERAL (
                            SELECT ts_rank_cd('{{1,1,1,1}}'::float4[], d.tv, w.q, 0) AS tf
                        ) t
                        WHERE d.tv @@ w.q) AS rank
                FROM {self._collection} c
                -- Each candidate's terms are read (detoasted) once here, not once per group in the
                -- scoring subquery; OFFSET 0 keeps the planner from inlining it back.
                CROSS JOIN LATERAL (SELECT c.{_TERMS_COLUMN} || ''::tsvector AS tv OFFSET 0) d
                WHERE c.tenant_id = $3 AND c.instance_id = $4 AND c.{_TERMS_COLUMN} @@ $7::text::tsquery
                ORDER BY rank DESC, c.id LIMIT $6  -- a stable order for ties, so results reproduce
                """,
                [q for q, _ in scoring],
                [idf for _, idf in scoring],
                *key,
                stats.avgdl,
                max(1, int(k)),
                " | ".join(f"({q})" for q, _ in scoring),
                timeout=left(),
            )

        return [(r["chunk_text"], r["meta_json"], float(r["rank"])) for r in self._pg_keyword_run(_search)]

    def _fts_add(self, items: list[tuple[str, dict[str, Any], str]]) -> None:
        """Insert ``[(chunk_id, meta_payload, chunk_text), ...]`` rows into the SQLite keyword table.

        Called from ``add_documents`` after the dense insert succeeded.
        Failures here are logged + swallowed: a transient FTS write
        problem must not roll back a successful vector insert (the user
        would lose ingest progress for a recall optimisation). On Postgres
        the terms were written with the vectors (``_pg_batch_terms``).
        """
        if not items or self._use_prod:
            return
        for attempt in (1, 2):
            try:
                self._fts_insert(items, replace=attempt == 2)
                return
            except Exception as exc:  # noqa: BLE001 — never fail the ingest
                # Another adapter may have dropped the table since this one checked it: check the
                # table again and retry once.
                self._fts_ready = False
                if attempt == 2:
                    logger.warning(
                        "BM25 FTS write failed for collection={} items={}: {} "
                        "(dense insert succeeded; lexical leg will return empty until backfill)",
                        self._collection,
                        len(items),
                        exc,
                    )

    def _fts_insert(self, items: list[tuple[str, dict[str, Any], str]], replace: bool = False) -> None:
        """``replace``: on a retry, the table may just have been rebuilt from the vector table,
        which already holds these chunks; delete them first so they are not indexed twice."""
        scope = self._scope()
        conn = self._fts_connect()
        try:
            self._ensure_fts_table(conn)
            if replace:
                conn.executemany(
                    f"DELETE FROM {self._fts_table()} WHERE chunk_id = ?", [(cid,) for cid, _, _ in items]
                )
            conn.executemany(
                f"INSERT INTO {self._fts_table()} ({_FTS_STORED_COLUMNS}, {_TERMS_COLUMN}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        cid,
                        scope["tenant_id"],
                        scope["instance_id"],
                        str(meta.get("source", "")),
                        str(meta.get("filename", "")),
                        int(meta.get("page", -1)) if meta.get("page", -1) is not None else -1,
                        str(meta.get("section_path", "") or ""),
                        text,
                        " ".join(lexical.terms(text)),
                    )
                    for cid, meta, text in items
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def _fts_delete_by_source(self, source_id: str) -> None:
        """Delete FTS rows matching a source. Called from
        ``delete_by_source`` BEFORE the dense leg's delete loop so a
        crash between legs leaves orphan dense rows (invisible to RRF)
        rather than orphan FTS rows (visible ghost hits)."""
        if self._use_prod:
            return
        try:
            conn = self._fts_connect()
            try:
                self._ensure_fts_table(conn)
                scope = self._scope()
                conn.execute(
                    f"DELETE FROM {self._fts_table()} WHERE source = ? AND tenant_id = ? AND instance_id = ?",
                    (source_id, scope["tenant_id"], scope["instance_id"]),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — best-effort
            logger.warning(
                "BM25 FTS delete_by_source failed for collection=%s source=%s: %s",
                self._collection,
                source_id,
                exc,
            )

    def _fts_drop(self) -> None:
        if self._use_prod:
            return
        try:
            conn = self._fts_connect()
            try:
                conn.execute(f"DROP TABLE IF EXISTS {self._fts_table()}")
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — best-effort
            logger.debug(
                "BM25 FTS drop noop for collection=%s: %s",
                self._collection,
                exc,
            )

    def search_lexical(self, query: str, k: int = 10) -> list[tuple[Document, float]]:
        """BM25 lexical retrieval, parallel sibling of :meth:`search`.

        Returns the same shape ``[(Document, score), ...]`` as dense
        search so the engine can fuse them by chunk identity without
        per-leg branching. Scores are normalised to [0, 1] (1 = best
        match) — SQLite FTS5's raw ``bm25()`` returns *negative* numbers
        where larger magnitude = better, so we invert + clip.

        Postgres ranks with ``ts_rank_cd`` (non-negative, larger = better),
        mapped to [0, 1] the same way.

        Returns ``[]`` when:
          - the collection has no keyword rows for the caller's tenant,
          - the query has no keyword terms (``lexical.query_groups``),
          - the underlying keyword query raises (defensive — never let a
            lexical-leg failure kill the dense leg).
        """
        if self._use_prod:
            groups = lexical.query_groups(query)
            if not groups:
                return []
            try:
                rows = self._pg_search_lexical(groups, k)
            except Exception as exc:  # noqa: BLE001 — defensive, as for SQLite below
                logger.warning(
                    "Postgres keyword search failed for collection={} query={!r}: {}",
                    self._collection,
                    query[:40],
                    exc,
                )
                return []
            return [(_doc_from_row(text, meta), rank / (1.0 + rank)) for text, meta, rank in rows]
        normalized = self._fts_match(query)
        if not normalized:
            return []
        scope = self._scope()
        try:
            conn = self._fts_connect()
            try:
                if not self._ensure_fts_table(conn, wait=False):
                    return []  # another call is re-indexing; this search ranks by meaning only
                # FTS5's hidden rank column is bm25() (no custom rank is configured), and ordering
                # by it lets FTS5 sort inside the index and stop after k rows pass the tenant
                # filter; "bm25(...) AS rank" sorted every match in a temporary B-tree instead.
                rows = conn.execute(
                    f"SELECT chunk_id, source, filename, page, section_path, chunk_text, rank "
                    f"FROM {self._fts_table()} "
                    f"WHERE {self._fts_table()} MATCH ? AND tenant_id = ? AND instance_id = ? "
                    f"ORDER BY rank LIMIT ?",
                    (normalized, scope["tenant_id"], scope["instance_id"], max(1, int(k))),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            # Another engine sharing the database may have dropped or rebuilt the table: check
            # it again on the next call (which rebuilds it from the stored chunks) instead of
            # staying empty until the next write.
            self._fts_ready = False
            logger.debug(
                "BM25 FTS not available for collection=%s (query degrades to dense-only): %s",
                self._collection,
                exc,
            )
            return []
        except Exception as exc:  # noqa: BLE001 — defensive
            logger.warning(
                "BM25 FTS search failed for collection=%s query=%r: %s",
                self._collection,
                query[:40],
                exc,
            )
            return []

        out: list[tuple[Document, float]] = []
        for row in rows:
            chunk_id, source, filename, page, section_path, chunk_text, raw_rank = row
            # Map raw BM25 (negative; more-negative = better match) to
            # [0, 1] with "higher = better" semantics so RRF can treat
            # the lexical leg symmetrically with the dense leg.
            #
            # Earlier this used ``1/(1+|raw|)``, which INVERTED the
            # semantics — a more-negative raw_rank (better match) got a
            # SMALLER score. ``|raw| / (1 + |raw|)`` is monotonically
            # increasing in ``|raw|``: raw=-10 → 0.91, raw=-1 → 0.50,
            # raw≈0 → 0. Closes CodeRabbit M3.
            _abs_rank = abs(float(raw_rank))
            score = _abs_rank / (1.0 + _abs_rank)
            metadata: dict[str, Any] = {
                "source": source or "",
                "filename": filename or "",
                "page": page if page not in (-1, None) else None,
            }
            if section_path:
                metadata["section_path"] = section_path
            out.append((Document(page_content=str(chunk_text or ""), metadata=metadata), score))
        return out

    def add_documents(
        self,
        documents: list[Document],
        stage_timings: dict[str, Any] | None = None,
        progress_cb: Any = None,
    ) -> dict[str, int]:
        if not documents:
            return {"num_added": 0, "num_skipped": 0}
        if not self._use_prod:
            # Create or re-index the keyword table BEFORE any vector commits. A lock timeout
            # during a one-time re-index then fails the ingest with nothing written, so a retry
            # is safe; after it, no chunk can end up with a vector but no keyword row.
            conn = self._fts_connect()
            try:
                self._ensure_fts_table(conn)
            finally:
                conn.close()
        self._ensure_store()
        texts = [d.page_content for d in documents]
        n = len(texts)
        bs = self._embedding_batch_size
        # C3/C4 (issue #183 step 4): sub-batch the embed call. Network
        # providers (openai/ollama) benefit from concurrent gather; local
        # providers (fastembed/huggingface) stay sequential because their
        # ONNX/torch runtimes already use internal threads and adding asyncio
        # gather on top just adds overhead without true parallelism.
        t_embed = time.monotonic()
        starts = list(range(0, n, bs))
        vectors: list[list[float] | None] = [None] * n

        # C5 (issue #183 step 6): emit a progress event after each sub-batch
        # completes. The callback is sync; if the caller wants to hop to an
        # async event loop, that bridge lives in the engine (run_coroutine_
        # threadsafe). Failures here are swallowed because progress is
        # best-effort and must never fail an ingest.
        embed_done = [0]

        def _safe_progress(stage: str, done: int, total: int) -> None:
            if progress_cb is None:
                return
            try:
                progress_cb(stage, done, total)
            except Exception:
                # Best-effort instrumentation; never let it surface to ingest.
                pass

        def _record_sub(start: int, sub: list[list[float]]) -> None:
            end = min(start + bs, n)
            if len(sub) != end - start:
                raise RuntimeError(
                    f"Embedder returned {len(sub)} vectors for {end - start} "
                    f"texts at offset {start}; bailing before any insert."
                )
            for i, emb in enumerate(sub):
                vectors[start + i] = emb
            embed_done[0] += end - start
            _safe_progress("embed", embed_done[0], n)

        if self._embedder_is_network and self._embedding_concurrency > 1 and len(starts) > 1:
            # Network providers: prefer ``aembed_documents``. LangChain's
            # default falls back to run_in_executor over embed_documents, so
            # this is equivalent for embedders without a native async impl,
            # and strictly better for ones that have one (langchain-openai
            # uses httpx natively, etc.). Either way, gather still gives us
            # the concurrent dispatch we want.
            sem = asyncio.Semaphore(self._embedding_concurrency)

            async def _embed_one(start: int) -> None:
                end = min(start + bs, n)
                async with sem:
                    sub = await self._embeddings.aembed_documents(texts[start:end])
                _record_sub(start, sub)

            async def _embed_all() -> None:
                await asyncio.gather(*(_embed_one(s) for s in starts))

            self._run_embedding_coro(_embed_all())
        else:
            # Local providers: embedder runtime already exploits threads.
            for start in starts:
                end = min(start + bs, n)
                _record_sub(start, self._embeddings.embed_documents(texts[start:end]))

        if any(v is None for v in vectors):
            raise RuntimeError(
                "Internal: at least one chunk had no embedding after sub-batched embed; "
                "this indicates a logic bug — failing before insert."
            )
        if stage_timings is not None:
            stage_timings["embed_s"] = round(time.monotonic() - t_embed, 3)
        scope = self._scope()

        # C2 (issue #183 step 4): build (id, embedding, metadata) tuples once
        # and bulk-insert via ``add_many``. Replaces a per-row ``await
        # self._store.add(...)`` loop that paid one commit/round-trip per row.
        items: list[tuple[str, list[float], dict[str, Any]]] = []
        for doc, emb in zip(documents, vectors, strict=True):
            chunk_id = str(uuid.uuid4())
            page_raw = doc.metadata.get("page")
            page_val: int
            if page_raw is None:
                page_val = -1
            else:
                try:
                    page_val = int(page_raw)
                except (TypeError, ValueError):
                    page_val = -1
            # Strip and require non-empty: the rollback path
            # (``_fts_delete_by_source``) deletes by exact source string.
            # If a caller smuggled in ``source=""``, a partial-insert
            # rollback would over-delete every prior chunk in the same
            # scope that also has an empty source — a silent data-loss
            # path. Reject loudly instead. Closes CodeRabbit M4.
            source = str(doc.metadata.get("source", "") or "").strip()
            if not source:
                raise ValueError(
                    "Document metadata.source must be a non-empty string for "
                    "add_documents — rollback and delete_by_source rely on it "
                    "as the primary key for source-scoped cleanup."
                )
            filename = str(doc.metadata.get("filename", "") or "")
            # Preserve section_path (Docling headings collapsed into a flat
            # breadcrumb) — the upstream metadata-normalization step in
            # ``engine._insert_documents_async`` carefully populates this
            # to give the LLM context for caption-only chunks like
            # ``'Table 27: ...'``. Without persisting it here the field
            # silently dies at the storage boundary and the search-side
            # restore (engine.search) gets an empty string.
            section_path = str(doc.metadata.get("section_path", "") or "")
            meta_payload: dict[str, Any] = {
                "source": source,
                "filename": filename,
                "page": page_val,
            }
            if section_path:
                meta_payload["section_path"] = section_path
            meta = {
                "id": chunk_id,
                "tenant_id": scope["tenant_id"],
                "instance_id": scope["instance_id"],
                "source": source,
                "filename": filename,
                "page": page_val,
                "chunk_text": doc.page_content,
                "meta_json": json.dumps(meta_payload, ensure_ascii=False),
            }
            items.append((chunk_id, emb, meta))

        # Sub-batch the bulk insert by ``vector_insert_batch_size`` so each
        # ``add_many`` call is a short transaction. Critical on prod (pgvector)
        # for documents large enough that one giant transaction would: blow
        # past ``command_timeout``, hold the HNSW write lock for many seconds,
        # or overflow asyncpg's binary-protocol buffer. Locally (sqlite-vec)
        # this just splits one ``executemany`` into a few; same total cost.
        insert_bs = self._vector_insert_batch_size
        total_items = len(items)

        # Compensating-delete tracker: each ``add_many`` is its own transaction
        # on pgvector, so a failure in batch N+1 leaves batches 1..N as orphan
        # vectors. Without cleanup the retry path appends duplicates because
        # ``delete_by_source`` only runs when the document is already in the
        # metadata store, and a first-time failure may never have written
        # metadata. Track the source on first successful batch and roll back
        # on any subsequent batch failure. Per Sami's review (Dec 2026).
        # ``source`` is identical for every chunk of one document — items
        # carry it in ``meta["source"]``. Codify the invariant so a future
        # caller that batches chunks from multiple documents can't slip
        # through and produce a half-cleaned rollback. (CodeRabbit
        # 2026-06-09 #3381207466 — single-source precondition.)
        if items:
            _sources = {str(m.get("source", "")) for *_rest, m in items}
            if len(_sources) > 1:
                raise ValueError(
                    "add_documents expects a single ``source`` per call; "
                    f"got {len(_sources)} distinct sources. The orphan-vector "
                    "rollback path only tracks one source — batching multiple "
                    "documents here would leave a partial-failure cleanup "
                    "incomplete."
                )
        source_for_rollback = items[0][2].get("source") if items else None
        bare: list[bool] = []  # Postgres batches stored before the keyword column existed

        async def _add_all() -> int:
            n = 0
            partial = False
            for i in range(0, total_items, insert_bs):
                chunk = items[i : i + insert_bs]
                try:
                    if self._use_prod:
                        await self._store.add_many(chunk, columns=self._pg_batch_terms(chunk, bare))
                    else:
                        await self._store.add_many(chunk)
                except Exception:
                    # If we'd already committed earlier batches, clean them
                    # up before re-raising so the next ingest attempt
                    # doesn't encounter duplicate vectors on the same
                    # source_id. Inline the delete loop here (mirror of
                    # ``delete_by_source``) so we stay on the current event
                    # loop — the adapter-level helper would call
                    # ``_run_embedding_coro`` which would deadlock against
                    # the loop we're already inside.
                    if partial and source_for_rollback:
                        try:
                            _scope = self._scope()
                            _filt = {**_scope, "source": source_for_rollback}
                            while True:
                                _rows = await self._store.list(_filt, 5000)
                                if not _rows:
                                    break
                                for _row in _rows:
                                    _cid = _row.get("id")
                                    if _cid:
                                        await self._store.delete(
                                            _cid,
                                            tenant_id=_scope["tenant_id"],
                                            instance_id=_scope["instance_id"],
                                        )
                            # FTS rollback is best-effort and synchronous;
                            # FTS write failure here doesn't undo what we
                            # already cleaned up on the dense side. Log the
                            # divergence so incident triage can see when
                            # FTS + dense state drifted (was silently
                            # swallowed — CodeRabbit-flagged 2026-06-09).
                            try:
                                self._fts_delete_by_source(source_for_rollback)
                            except Exception as _fts_err:  # noqa: BLE001
                                logger.warning(
                                    "FTS compensating delete failed for %r "
                                    "after partial-insert rollback: %s — "
                                    "dense + FTS state may have diverged; "
                                    "the next re-ingest of the same source "
                                    "will resync via delete_by_source.",
                                    source_for_rollback,
                                    _fts_err,
                                )
                            logger.warning(
                                "Rolled back %d orphan vectors for %r after "
                                "partial-insert failure at batch offset %d",
                                n,
                                source_for_rollback,
                                i,
                            )
                        except Exception as rb_err:  # noqa: BLE001
                            logger.error(
                                "Compensating rollback for %r failed after "
                                "partial-insert at batch offset %d: %s — "
                                "orphan vectors may persist. The next "
                                "re-ingest of the same source will replace "
                                "them via delete_by_source.",
                                source_for_rollback,
                                i,
                                rb_err,
                            )
                    raise
                n += len(chunk)
                partial = True
                # Progress emit fires inside the worker thread's loop. Safe
                # because ``_safe_progress`` swallows callback errors.
                _safe_progress("insert", n, total_items)
            return n

        _safe_progress("insert_start", 0, total_items)

        t_insert = time.monotonic()
        try:
            count = self._run_embedding_coro(_add_all())
        finally:
            self._pg_stats.invalidate(self._pg_stats_key())  # also after a failure that stored batches
        if bare:
            # No keyword column yet (a new table, or one from before keyword search): add it and
            # fill these rows now if the table is free; if it is busy, the next keyword search does.
            try:
                self._pg_keyword_run(self._pg_ensure_terms)
            except Exception as exc:  # noqa: BLE001 — the chunks are stored; only keywords wait
                logger.info("Keyword column for {} not added yet: {}", self._collection, exc)
        if stage_timings is not None:
            stage_timings["insert_s"] = round(time.monotonic() - t_insert, 3)

        # BM25 sidecar: mirror the same chunks into the FTS5 table so a
        # subsequent ``search_lexical`` can rank by keyword presence.
        # Done AFTER the dense insert succeeded — a failure on this leg
        # is logged + swallowed so the user keeps their ingest progress
        # (recall-side optimisation must never block correctness).
        _fts_items = [
            (
                cid,
                {
                    "source": meta.get("source", ""),
                    "filename": meta.get("filename", ""),
                    "page": meta.get("page", -1),
                    "section_path": json.loads(meta.get("meta_json", "{}") or "{}").get("section_path", ""),
                },
                meta.get("chunk_text", "") or "",
            )
            for cid, _emb, meta in items
        ]
        _t_fts = time.monotonic()
        self._fts_add(_fts_items)
        if stage_timings is not None:
            stage_timings["fts_s"] = round(time.monotonic() - _t_fts, 3)
        return {"num_added": count, "num_skipped": 0}

    def search(self, query: str, k: int = 10) -> list[tuple[Document, float]]:
        self._ensure_store()
        q_emb = self._embeddings.embed_query(query)
        filt = dict(self._scope())

        async def _go():
            return await self._store.search(q_emb, k, filt)

        rows = self._run_embedding_coro(_go())
        out: list[tuple[Document, float]] = []
        sim_fn = self._cosine_similarity if self._use_prod else self._l2_similarity
        for row in rows:
            if len(row) < 4:
                continue
            _, chunk_text, meta_json, distance = row[0], row[1], row[2], row[3]
            out.append((_doc_from_row(chunk_text, meta_json), sim_fn(distance)))
        return out

    def delete_by_source(self, source_id: str) -> None:
        self._ensure_store()
        scope = self._scope()
        filt: dict[str, Any] = {**scope, "source": source_id}

        # F3 — FTS-first deletion order. A crash between the two legs
        # produces orphan rows on whichever side ran LAST. Orphan FTS
        # rows are user-visible (ghost hits in search_lexical referring
        # to chunk_ids the dense leg no longer materialises, which RRF
        # then ranks as "lexical-only winners"). Orphan dense rows are
        # invisible — RRF gives them lexical_rank=None which contributes
        # 0, and the next ingest of the same source replaces them. So
        # we delete FTS first; the rebuild cost is strictly lower.
        self._fts_delete_by_source(source_id)

        async def _delete_loop():
            while True:
                rows = await self._store.list(filt, 5000)
                if not rows:
                    break
                for row in rows:
                    cid = row.get("id")
                    if not cid:
                        continue
                    await self._store.delete(
                        cid,
                        tenant_id=scope["tenant_id"],
                        instance_id=scope["instance_id"],
                    )

        try:
            self._run_embedding_coro(_delete_loop())
        finally:
            self._pg_stats.invalidate(self._pg_stats_key())  # also after a failure that deleted some

    def drop(self) -> None:
        # F2 — drop FTS *after* the main DROP succeeds. The previous
        # FTS-first order left an inconsistent state on partial failure:
        # if the main DROP raised (locked file, missing permissions)
        # the FTS table was already gone, violating the invariant
        # "FTS exists iff dense exists". Re-ordering ensures that on
        # any failure we still have both legs intact.
        if self._use_prod:
            if not self._postgres_url:
                return

            async def _drop_pg():
                from cuga.backend.storage.embedding.prod import ProdEmbeddingStore

                if self._store is not None and isinstance(self._store, ProdEmbeddingStore):
                    await self._store.close_pool()
                import asyncpg

                pool = await asyncpg.create_pool(
                    self._postgres_url,
                    min_size=1,
                    max_size=1,
                    command_timeout=60,
                )
                try:
                    async with pool.acquire() as conn:
                        await conn.execute(f"DROP TABLE IF EXISTS {self._collection}")
                finally:
                    await pool.close()

            self._run_embedding_coro(_drop_pg())
        else:
            if not self._local_db_path:
                return
            import sqlite_vec

            conn = sqlite3.connect(self._local_db_path)
            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
            finally:
                conn.enable_load_extension(False)
            try:
                conn.execute(f"DROP TABLE IF EXISTS {self._collection}")
                conn.commit()
            finally:
                conn.close()
        # F2 — only drop FTS now, after the main DROP has succeeded.
        # If we reach here both legs are coming down; if the main DROP
        # raised, we've already propagated the exception and skipped this.
        self._fts_drop()
        self._store = None
        self._dim = None
        self._fts_ready = False
        self._pg_stats.invalidate()
