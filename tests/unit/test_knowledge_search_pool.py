"""On Postgres a knowledge engine keeps one pool for its dense searches: opened on the loop of its
first search, shared by every search on that loop, and closed by its own aclose(). A search
through that pool runs no DDL."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from asyncpg.exceptions import UndefinedTableError
from loguru import logger

from cuga.backend.knowledge import engine as engine_mod
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _sanitize_collection
from cuga.backend.knowledge.storage.adapter import StorageBackedKnowledgeVectorStore
from cuga.backend.storage.embedding import prod

pytestmark = pytest.mark.unit

_ROW = ("chunk-1", "chunk text", '{"source": "a.pdf", "filename": "a.pdf", "page": 1}', 0.25)


class _Embeddings:
    def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 384 for _ in texts]


class _Connection:
    def __init__(self) -> None:
        self.fetch = AsyncMock(return_value=[_ROW])
        self.fetchval = AsyncMock(return_value=True)  # the table and its index exist
        self.execute = AsyncMock()


class _Pool:
    def __init__(self, create_kwargs: dict) -> None:
        self.create_kwargs = create_kwargs
        self.connection = _Connection()
        self.close = AsyncMock()

    @contextlib.asynccontextmanager
    async def _acquire(self):
        yield self.connection

    def acquire(self):
        return self._acquire()


@pytest.fixture
def created_pools(monkeypatch) -> list[_Pool]:
    created: list[_Pool] = []

    async def create_vector_pool(postgres_url, **kwargs):
        await asyncio.sleep(0.01)  # connecting takes a while: concurrent first searches overlap here
        created.append(_Pool(kwargs))
        return created[-1]

    monkeypatch.setattr(prod, "create_vector_pool", create_vector_pool)
    monkeypatch.setattr(prod, "_missing_tables_reported", set())
    return created


@contextlib.contextmanager
def _logged(level: str):
    messages: list[str] = []
    handler = logger.add(lambda m: messages.append(m.record["message"]), level=level)
    try:
        yield messages
    finally:
        logger.remove(handler)


def _adapter(collection: str) -> StorageBackedKnowledgeVectorStore:
    return StorageBackedKnowledgeVectorStore(collection, _Embeddings(), postgres_url="postgresql://u@h/db")


# --- The adapter and the store, searching through the engine's pool ---------------------------


def test_searches_through_the_callers_pool_run_no_ddl(created_pools):
    adapters = [_adapter(f"kb_{i}") for i in range(3)]
    pool = _Pool({})

    async def main():
        return await asyncio.gather(
            *(a.asearch("question", k=3, pool=pool) for a in adapters for _ in range(10))
        )

    results = asyncio.run(main())

    assert created_pools == []  # no pool of the store's own
    assert pool.connection.fetch.await_count == 30
    # No table check and no DDL: only the search itself.
    assert pool.connection.fetchval.await_count + pool.connection.execute.await_count == 0
    assert all(len(r) == 1 and r[0][0].page_content == "chunk text" for r in results)


def test_a_missing_table_reads_as_empty_is_not_created_and_is_reported_once(created_pools):
    pool = _Pool({})
    pool.connection.fetch.side_effect = UndefinedTableError("relation does not exist")
    first, second = _adapter("kb_missing_a"), _adapter("kb_missing_b")

    async def main():
        return [await a.asearch("question", pool=pool) for a in (first, first, first, second)]

    with _logged("WARNING") as warnings:
        assert asyncio.run(main()) == [[], [], [], []]

    # One warning per table per process, so a lost table is visible without flooding the log.
    assert len([w for w in warnings if "does not exist" in w]) == 2
    # During a reindex in another process, creating the table again would use the old vector size.
    assert pool.connection.fetchval.await_count + pool.connection.execute.await_count == 0


def test_a_store_searching_on_its_own_pool_still_fails_on_a_missing_table():
    from cuga.backend.knowledge.storage.schema import knowledge_embedding_schema

    store = prod.ProdEmbeddingStore("postgresql://u@h/db", "kb_policy", knowledge_embedding_schema(384))

    async def main():
        pool = _Pool({})
        pool.connection.fetch.side_effect = UndefinedTableError("relation does not exist")
        store._pools[asyncio.get_running_loop()] = pool
        await store.search([0.1] * 384, 3, {})

    with pytest.raises(UndefinedTableError):
        asyncio.run(main())


# --- The engine owns the pool -----------------------------------------------------------------


def _doc(text: str):
    return SimpleNamespace(page_content=text, metadata={"filename": "f.txt", "page": 1})


class _PostgresAdapter:
    """A collection on Postgres: ``asearch`` with the engine's pool, or ``search`` on a pool of
    its own for the call."""

    postgres_url = "postgresql://u@h/db"

    def __init__(self) -> None:
        self.pools: list = []
        self.searches_on_own_pool = 0

    async def asearch(self, q, k=10, *, pool):
        self.pools.append(pool)
        return [(_doc("dense hit"), 0.9)]

    def search(self, q, k=10):
        self.searches_on_own_pool += 1
        return [(_doc("dense hit"), 0.9)]

    def search_lexical(self, q, k=10):
        return []


def _engine(monkeypatch, adapter) -> KnowledgeEngine:
    eng = KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=Path(tempfile.mkdtemp(prefix="cuga-searchpool-")),
            embedding_provider="fastembed",
            search_hybrid_mode="off",
            search_junk_filter="off",
            rerank_enabled=False,
        )
    )

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(eng, "_ensure_metadata_ready", _noop)
    monkeypatch.setattr(eng, "_ensure_vector_store_cached", _noop)
    eng._vector_stores[_sanitize_collection("kb")] = adapter
    return eng


async def _search(eng: KnowledgeEngine):
    results, _ = await eng.search_with_stats("kb", "question", limit=3, scope="agent")
    assert [r.text for r in results] == ["dense hit"]


def test_searches_on_the_engines_loop_share_one_pool_that_aclose_closes(monkeypatch, created_pools):
    adapter = _PostgresAdapter()
    eng = _engine(monkeypatch, adapter)

    async def main():
        await asyncio.gather(*(_search(eng) for _ in range(10)))
        await eng.aclose()

    asyncio.run(main())

    assert len(created_pools) == 1  # concurrent first searches open one pool
    (pool,) = created_pools
    assert pool.create_kwargs == {
        "min_size": 0,
        "max_size": engine_mod._SEARCH_POOL_MAX_SIZE,
        "application_name": engine_mod._SEARCH_POOL_APPLICATION_NAME,
    }
    assert len(adapter.pools) >= 10 and all(p is pool for p in adapter.pools)
    assert adapter.searches_on_own_pool == 0
    pool.close.assert_awaited_once()


def test_a_search_on_another_loop_uses_a_pool_of_its_own_and_is_logged(monkeypatch, created_pools):
    # SDK code that runs each call with asyncio.run: an engine pool on every loop that ended would
    # stay open, so only the first loop gets one.
    adapter = _PostgresAdapter()
    eng = _engine(monkeypatch, adapter)
    home = asyncio.new_event_loop()
    try:
        home.run_until_complete(_search(eng))
        with _logged("DEBUG") as debug:
            asyncio.run(_search(eng))
        home.run_until_complete(eng.aclose())
    finally:
        home.close()

    assert len(created_pools) == 1
    assert adapter.searches_on_own_pool == 1
    assert any("another event loop" in m for m in debug)
    created_pools[0].close.assert_awaited_once()


def test_one_engines_aclose_leaves_the_pool_of_another_engine_open(monkeypatch, created_pools):
    # One engine per CugaAgent: two agents on one loop have a pool each.
    closing, searching = _engine(monkeypatch, _PostgresAdapter()), _engine(monkeypatch, _PostgresAdapter())

    async def main():
        await _search(closing)
        await _search(searching)
        await closing.aclose()
        await _search(searching)
        open_after_the_other_closed = created_pools[1].close.await_count == 0
        await searching.aclose()
        return open_after_the_other_closed

    assert asyncio.run(main()) is True
    assert len(created_pools) == 2
    for pool in created_pools:
        pool.close.assert_awaited_once()


def test_aclose_closes_the_pool_only_on_its_own_loop_and_the_next_loop_opens_a_new_one(
    monkeypatch, created_pools
):
    adapter = _PostgresAdapter()
    eng = _engine(monkeypatch, adapter)
    home = asyncio.new_event_loop()
    try:
        home.run_until_complete(_search(eng))
        asyncio.run(eng.aclose())  # an asyncpg pool can be closed only on the loop that opened it
        created_pools[0].close.assert_not_awaited()
        home.run_until_complete(eng.aclose())
        created_pools[0].close.assert_awaited_once()
    finally:
        home.close()

    # A test or script that calls aclose() at the end of each loop: the next loop opens its own.
    eng._vector_stores[_sanitize_collection("kb")] = adapter

    async def next_loop():
        await _search(eng)
        await eng.aclose()

    asyncio.run(next_loop())
    assert len(created_pools) == 2
    created_pools[1].close.assert_awaited_once()
    assert adapter.searches_on_own_pool == 0
