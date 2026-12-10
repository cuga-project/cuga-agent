"""On Postgres a knowledge engine keeps one pool for its dense searches: opened on the loop of its
first search, shared by every search on that loop, tied to the database it was opened for, and
closed by its own aclose() once the searches using it have finished. A search through that pool
runs no DDL."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from asyncpg.exceptions import UndefinedTableError
from loguru import logger

from cuga.backend.knowledge import engine as engine_mod
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _sanitize_collection
from cuga.backend.knowledge.storage.adapter import StorageBackedKnowledgeVectorStore
from cuga.backend.storage.embedding import prod
from cuga.backend.storage.embedding.prod import SearchTableMissing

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
    """Like asyncpg's: ``close()`` waits until every connection in use is released."""

    def __init__(self, create_kwargs: dict) -> None:
        self.create_kwargs = create_kwargs
        self.connection = _Connection()
        self.in_use = 0
        self.close = AsyncMock(side_effect=self._wait_until_released)
        self.terminate = MagicMock()

    async def _wait_until_released(self) -> None:
        while self.in_use:
            await asyncio.sleep(0.005)

    @contextlib.asynccontextmanager
    async def _acquire(self):
        self.in_use += 1
        try:
            yield self.connection
        finally:
            self.in_use -= 1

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


def test_a_missing_table_is_reported_to_the_caller_and_never_created(created_pools):
    pool = _Pool({})
    pool.connection.fetch.side_effect = UndefinedTableError("relation does not exist")
    adapter = _adapter("kb_missing")

    async def main():
        for _ in range(2):
            with pytest.raises(SearchTableMissing) as missing:
                await adapter.asearch("question", pool=pool)
            assert missing.value.table == "kb_missing"

    asyncio.run(main())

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
    its own for the call. ``hold`` keeps the searches through the pool running until it is set."""

    def __init__(self, postgres_url: str = "postgresql://u@h/db", hold: asyncio.Event | None = None) -> None:
        self.postgres_url = postgres_url
        self.pools: list = []
        self.searches_on_own_pool = 0
        self.started = 0
        self.finished = 0
        self.missing_table: str | None = None  # the table that ``asearch`` finds missing
        self._hold = hold

    async def asearch(self, q, k=10, *, pool):
        self.pools.append(pool)
        self.started += 1
        async with pool.acquire():  # the connection is in use while the search runs
            if self._hold is not None:
                await self._hold.wait()
        if self.missing_table is not None:
            raise SearchTableMissing(self.missing_table)
        self.finished += 1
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


# --- aclose() and the searches in flight ------------------------------------------------------


_TEST_SECONDS = 20  # a search held by a test never ends on its own: fail instead of hanging


async def _until(condition, what: str, seconds: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


def test_aclose_waits_for_a_search_that_is_using_the_pool(monkeypatch, created_pools):
    hold = asyncio.Event()
    adapter = _PostgresAdapter(hold=hold)
    eng = _engine(monkeypatch, adapter)

    async def main():
        running = asyncio.create_task(_search(eng))
        await _until(lambda: adapter.started == 1, "the search to start")
        closing = asyncio.create_task(eng.aclose())
        await asyncio.sleep(0.1)
        closed_early = created_pools[0].close.await_count  # the search is still embedding its query
        hold.set()
        await running  # it finishes: its pool was not closed under it
        await closing
        return closed_early

    assert asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS)) == 0
    created_pools[0].close.assert_awaited_once()
    created_pools[0].terminate.assert_not_called()  # the search finished: a graceful close
    assert adapter.finished == 1


def test_a_search_that_starts_while_aclose_waits_uses_a_pool_of_its_own(monkeypatch, created_pools):
    hold = asyncio.Event()
    adapter = _PostgresAdapter(hold=hold)
    eng = _engine(monkeypatch, adapter)

    async def main():
        running = asyncio.create_task(_search(eng))
        await _until(lambda: adapter.started == 1, "the search to start")
        closing = asyncio.create_task(eng.aclose())
        await asyncio.sleep(0.05)
        with _logged("DEBUG") as debug:
            await _search(eng)  # starts while aclose() waits: it must not open a pool nothing closes
        hold.set()
        await asyncio.gather(running, closing)
        return debug

    debug = asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert len(created_pools) == 1  # no second pool
    assert adapter.searches_on_own_pool == 1
    assert any("pool is closing" in m for m in debug)
    created_pools[0].close.assert_awaited_once()


def test_aclose_closes_a_pool_that_a_first_search_is_still_opening(monkeypatch, created_pools):
    adapter = _PostgresAdapter()
    eng = _engine(monkeypatch, adapter)

    async def main():
        first = asyncio.create_task(_search(eng))
        # admitted to the pool: ``create_vector_pool`` is mid-way (it takes 10 ms in this test)
        await _until(lambda: eng._search_inflight == 1, "the search to start opening its pool")
        await eng.aclose()
        await first

    asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert len(created_pools) == 1
    created_pools[0].close.assert_awaited_once()  # not left open on the loop that ends


def test_aclose_does_not_wait_forever_for_a_search_that_never_ends(monkeypatch, created_pools):
    monkeypatch.setattr(engine_mod, "_SEARCH_DRAIN_SECONDS", 0.05)
    monkeypatch.setattr(engine_mod, "_SEARCH_CLOSE_GRACE_SECONDS", 0.05)
    adapter = _PostgresAdapter(hold=asyncio.Event())  # never set: its connection is never released
    eng = _engine(monkeypatch, adapter)

    async def main():
        stuck = asyncio.create_task(_search(eng))
        await _until(lambda: adapter.started == 1, "the search to start")
        with _logged("WARNING") as warnings:
            await eng.aclose()  # Pool.close() alone would wait for the connection forever
        stuck.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stuck
        return warnings

    warnings = asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    created_pools[0].close.assert_awaited_once()
    created_pools[0].terminate.assert_called_once()  # its connections are cut once the budget is spent
    assert any("still running" in w for w in warnings)
    assert any("terminated" in w for w in warnings)


# --- The pool belongs to one database ---------------------------------------------------------


def test_a_search_for_another_database_does_not_use_the_pool_of_the_first(monkeypatch, created_pools):
    # The knowledge Postgres URL changes through the config API while the engine runs: the adapters
    # built afterwards point at the new database, and the open pool still points at the old one.
    old_db, new_db = _PostgresAdapter("postgresql://u@h/old"), _PostgresAdapter("postgresql://u@h/new")
    eng = _engine(monkeypatch, old_db)
    eng._vector_stores[_sanitize_collection("kb_new")] = new_db

    async def main():
        await _search(eng)
        results, _ = await eng.search_with_stats("kb_new", "question", limit=3, scope="agent")
        assert [r.text for r in results] == ["dense hit"]
        await _search(eng)  # the old database still uses the pool
        await eng.aclose()

    asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert len(created_pools) == 1
    assert new_db.pools == [] and new_db.searches_on_own_pool == 1  # searched as before the pool
    assert len(old_db.pools) >= 2 and all(p is created_pools[0] for p in old_db.pools)


# --- A missing table ---------------------------------------------------------------------------


def _with_documents(monkeypatch, eng: KnowledgeEngine, documents: list) -> AsyncMock:
    listed = AsyncMock(return_value=documents)
    monkeypatch.setattr(eng._metadata, "list_documents", listed)
    return listed


async def _search_missing(eng: KnowledgeEngine, times: int) -> None:
    for _ in range(times):
        results, _ = await eng.search_with_stats("kb", "question", limit=3, scope="agent")
        assert results == []  # nothing to find, and no error


def test_a_collection_with_no_upload_yet_logs_its_missing_table_only_at_debug(monkeypatch, created_pools):
    # The default scope is a session: its collection has no table until the first upload.
    adapter = _PostgresAdapter()
    adapter.missing_table = "kb"
    eng = _engine(monkeypatch, adapter)
    _with_documents(monkeypatch, eng, [])

    async def main():
        with _logged("DEBUG") as logs:
            await _search_missing(eng, 3)
        return logs

    logs = asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert not [m for m in logs if "does not exist" in m and "documents on record" in m]
    assert any("no upload yet" in m for m in logs)


def test_a_table_lost_after_uploads_is_warned_about_once_per_collection(monkeypatch, created_pools):
    adapter = _PostgresAdapter()
    adapter.missing_table = "kb"
    eng = _engine(monkeypatch, adapter)
    listed = _with_documents(monkeypatch, eng, [{"filename": "a.pdf"}])

    async def main():
        with _logged("WARNING") as warnings:
            await _search_missing(eng, 3)
        return warnings

    warnings = asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert len([w for w in warnings if "documents on record" in w]) == 1
    assert listed.await_count == 1  # the metadata is read once, not on every search


def test_a_missing_table_found_while_aclose_waits_does_not_reopen_closed_metadata(monkeypatch, created_pools):
    hold = asyncio.Event()
    adapter = _PostgresAdapter(hold=hold)
    adapter.missing_table = "kb"
    eng = _engine(monkeypatch, adapter)
    metadata_closed: list[bool] = []
    read_after_close: list[bool] = []

    async def close():
        metadata_closed.append(True)

    async def list_documents(collection):
        read_after_close.append(bool(metadata_closed))  # a read on a closed store reopens its pool
        return [{"filename": "a.pdf"}]

    monkeypatch.setattr(eng._metadata, "close", close)
    monkeypatch.setattr(eng._metadata, "list_documents", list_documents)

    async def main():
        running = asyncio.create_task(_search_missing(eng, 1))
        await _until(lambda: adapter.started == 1, "the search to start")
        closing = asyncio.create_task(eng.aclose())
        await asyncio.sleep(0.05)
        hold.set()  # the search finds its table missing while aclose() waits for it
        await asyncio.gather(running, closing)

    asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert read_after_close == [False]
    assert metadata_closed == [True]  # and it is closed in the end


def test_searches_that_find_the_same_missing_table_together_warn_once(monkeypatch, created_pools):
    adapter = _PostgresAdapter()
    adapter.missing_table = "kb"
    eng = _engine(monkeypatch, adapter)

    async def list_documents(collection):
        await asyncio.sleep(0.05)  # both searches are past the "already reported" check meanwhile
        return [{"filename": "a.pdf"}]

    monkeypatch.setattr(eng._metadata, "list_documents", list_documents)

    async def main():
        with _logged("WARNING") as warnings:
            await asyncio.gather(_search_missing(eng, 1), _search_missing(eng, 1))
        return warnings

    warnings = asyncio.run(asyncio.wait_for(main(), _TEST_SECONDS))
    assert len([w for w in warnings if "documents on record" in w]) == 1
