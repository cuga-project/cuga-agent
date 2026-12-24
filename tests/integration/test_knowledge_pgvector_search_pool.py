"""A knowledge engine on Postgres keeps one bounded pool for its dense searches, opened on the
loop of its first search and closed by its aclose(). Runs against the pgvector service (see
``test_knowledge_pgvector_rollback.py`` for the local recipe)."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

import pytest

from .test_knowledge_pgvector_rollback import _build_adapter, _docs, _dsn, _setup_extension

asyncpg = pytest.importorskip("asyncpg")
pytest.importorskip("pgvector.asyncpg")

from cuga.backend.knowledge import engine as engine_mod  # noqa: E402
from cuga.backend.storage.embedding import prod  # noqa: E402
from cuga.backend.storage.embedding.prod import SearchTableMissing  # noqa: E402

pytestmark = pytest.mark.pgvector

_DEADLINE_S = 60


async def _pool_connections(conn) -> int:
    return await conn.fetchval(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1 AND datname = current_database()",
        engine_mod._SEARCH_POOL_APPLICATION_NAME,
    )


async def _connections_left(dsn: str) -> int:
    """The server drops closed sessions from pg_stat_activity shortly after they close."""
    watcher = await asyncpg.connect(dsn)
    try:
        for _ in range(100):
            if await _pool_connections(watcher) == 0:
                break
            await asyncio.sleep(0.02)
        return await _pool_connections(watcher)
    finally:
        await watcher.close()


async def _engine_like_pool(dsn: str):
    """The pool an engine opens for its dense searches."""
    return await prod.create_vector_pool(
        dsn,
        min_size=0,
        max_size=engine_mod._SEARCH_POOL_MAX_SIZE,
        application_name=engine_mod._SEARCH_POOL_APPLICATION_NAME,
    )


async def _wait_for(counter: list[int], target: int, errors: list[str], what: str) -> None:
    """Wait until ``counter[0]`` reaches ``target``. A regression that makes searches fail stops the
    counter: fail with the recorded errors instead of hanging the job."""
    deadline = time.monotonic() + _DEADLINE_S
    while counter[0] < target:
        if time.monotonic() > deadline:
            raise AssertionError(
                f"{what}: {counter[0]} of {target} searches in {_DEADLINE_S} s; errors: {errors[:5]}"
            )
        await asyncio.sleep(0.005)


async def _stop(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def test_searches_across_collections_through_one_pool_hold_a_bounded_set(clean_tenant, monkeypatch):
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    adapters = [
        _build_adapter(dsn, clean_tenant, monkeypatch, f"kb_pool_{i}_{uuid.uuid4().hex[:8]}")
        for i in range(12)
    ]
    for i, adapter in enumerate(adapters):
        adapter.add_documents(_docs(3, f"/tmp/pool{i}.pdf"))
    expected = sorted(d.page_content for d, _ in adapters[0].search("chunk text body", k=3))

    async def main():
        pool = await _engine_like_pool(dsn)
        watcher = await asyncpg.connect(dsn)
        peak, stop = 0, asyncio.Event()

        async def watch():
            nonlocal peak
            while not stop.is_set():
                peak = max(peak, await _pool_connections(watcher))
                await asyncio.sleep(0.005)

        watch_task = asyncio.create_task(watch())
        try:
            results = await asyncio.gather(
                *(a.asearch("chunk text body", k=3, pool=pool) for _ in range(8) for a in adapters)
            )
        finally:
            stop.set()
            await watch_task
            await watcher.close()
            await pool.close()
        return results, peak, await _connections_left(dsn)

    try:
        results, peak, left = asyncio.run(main())
        assert len(results) == 96 and all(len(r) == 3 for r in results)
        assert sorted(d.page_content for d, _ in results[0]) == expected  # same rows as the sync path
        assert 1 <= peak <= engine_mod._SEARCH_POOL_MAX_SIZE
        assert left == 0
    finally:
        for adapter in adapters:
            adapter.drop()


def test_dropping_a_collection_while_it_is_searched(clean_tenant, monkeypatch):
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    adapter = _build_adapter(dsn, clean_tenant, monkeypatch, f"kb_pooldrop_{uuid.uuid4().hex[:8]}")
    adapter.add_documents(_docs(6, "/tmp/pooldrop.pdf"))
    errors: list[str] = []

    async def main():
        pool = await _engine_like_pool(dsn)
        searches = [0]

        async def search_forever():
            while True:
                try:
                    await adapter.asearch("chunk text body", k=3, pool=pool)
                except SearchTableMissing:
                    pass  # the table is gone: the engine reads it as nothing found, a finished search
                except Exception as exc:  # noqa: BLE001 - reported below
                    errors.append(repr(exc))
                    await asyncio.sleep(0.01)
                    continue
                searches[0] += 1

        tasks = [asyncio.create_task(search_forever()) for _ in range(16)]
        try:
            await _wait_for(searches, 64, errors, "before the drop")
            await asyncio.to_thread(adapter.drop)
            await _wait_for(searches, searches[0] + 64, errors, "after the drop")  # searches go on
        finally:
            await _stop(tasks)
            await pool.close()

    try:
        asyncio.run(main())
        assert errors == []
    finally:
        adapter.drop()
    assert not asyncio.run(_table_exists(dsn, adapter._collection))


def test_an_upload_while_the_collection_is_searched(clean_tenant, monkeypatch):
    """Writes still run on their own short-lived pool; searches through the engine's pool see them
    once committed."""
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    adapter = _build_adapter(dsn, clean_tenant, monkeypatch, f"kb_poolup_{uuid.uuid4().hex[:8]}")
    adapter.add_documents(_docs(2, "/tmp/first.pdf"))
    errors: list[str] = []

    async def main():
        pool = await _engine_like_pool(dsn)
        done = threading.Event()

        def upload():
            try:
                adapter.add_documents(_docs(40, "/tmp/second.pdf"))
            finally:
                done.set()

        upload_thread = threading.Thread(target=upload)
        upload_thread.start()
        try:
            deadline = time.monotonic() + _DEADLINE_S
            while not done.is_set() and time.monotonic() < deadline:
                try:
                    await asyncio.gather(
                        *(adapter.asearch("chunk text body", k=5, pool=pool) for _ in range(8))
                    )
                except Exception as exc:  # noqa: BLE001 - reported below
                    errors.append(repr(exc))
            assert done.is_set(), f"upload not done in {_DEADLINE_S} s; errors: {errors[:5]}"
            return await adapter.asearch("chunk text body", k=100, pool=pool)
        finally:
            await asyncio.to_thread(upload_thread.join, _DEADLINE_S)  # a hung upload must not hang the job
            await pool.close()
            assert not upload_thread.is_alive(), f"upload thread still running after {_DEADLINE_S} s"

    try:
        rows = asyncio.run(main())
        assert errors == []
        assert len(rows) == 42
    finally:
        adapter.drop()


async def _table_exists(dsn: str, table: str) -> bool:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
    finally:
        await conn.close()


async def _drop_table(dsn: str, table: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f"DROP TABLE {table}")
    finally:
        await conn.close()


def test_a_search_never_creates_a_dropped_table_again(clean_tenant, monkeypatch):
    # Another process drops the table, for example to reindex it with a new embedder. A search must
    # not create it again with the old vector size: the reindex would then fail on insert. Neither
    # a store that has searched nor one that has not may run DDL.
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    name = f"kb_poolddl_{uuid.uuid4().hex[:8]}"
    searched = _build_adapter(dsn, clean_tenant, monkeypatch, name)
    searched.add_documents(_docs(3, "/tmp/ddl.pdf"))
    fresh = _build_adapter(dsn, clean_tenant, monkeypatch, name)
    fresh._ensure_store()  # a store for the table that has not searched yet

    async def main():
        pool = await _engine_like_pool(dsn)
        try:
            assert len(await searched.asearch("chunk text body", k=3, pool=pool)) == 3
            await _drop_table(dsn, name)
            outcomes = []
            for store in (searched, searched, fresh):
                try:
                    outcomes.append(await store.asearch("chunk text body", k=3, pool=pool))
                except SearchTableMissing as missing:
                    outcomes.append(missing.table)
            return outcomes
        finally:
            await pool.close()

    try:
        assert asyncio.run(main()) == [name, name, name]  # each search reports the missing table
        assert not asyncio.run(_table_exists(dsn, name))  # and none created it again
    finally:
        searched.drop()


# --- Real engines ------------------------------------------------------------------------------


def _prod_engine(tmp_path, monkeypatch, dsn: str, name: str):
    from cuga.backend.knowledge.config import KnowledgeConfig
    from cuga.backend.knowledge.engine import KnowledgeEngine

    monkeypatch.setattr(
        "cuga.backend.knowledge.engine.knowledge_vector_backend_for_settings", lambda _s: "storage_prod"
    )
    monkeypatch.setattr(
        "cuga.backend.knowledge.engine.get_storage_connection_params",
        lambda: ("prod", str(tmp_path / "cuga.db"), dsn),
    )
    return KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=tmp_path / name,
            embedding_provider="fastembed",
            embedding_model="",
            pgvector_connection_string=dsn,
        )
    )


_QUESTION = "when are invoices shipped"


def _notes(tmp_path, name: str):
    doc = tmp_path / f"{name}.txt"
    doc.write_text("The warehouse in Haifa ships invoices every Tuesday.\n\n" * 20)
    return doc


async def _ingest(engine, collection: str, doc) -> None:
    await engine.warmup()
    assert (await engine.ingest(collection, doc))["status"] == "completed"
    assert await engine.search(collection, _QUESTION, limit=3)


def test_one_engine_closing_leaves_the_pool_of_another_engine_open(tmp_path, monkeypatch):
    # Two SDK agents on one loop have one engine each. When one agent closes, the other's searches
    # keep working, including those waiting for a connection of its pool.
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    closing = _prod_engine(tmp_path, monkeypatch, dsn, "closing")
    searching = _prod_engine(tmp_path, monkeypatch, dsn, "searching")
    collections = {
        closing: f"kb_closing_{uuid.uuid4().hex[:8]}",
        searching: f"kb_searching_{uuid.uuid4().hex[:8]}",
    }
    errors: list[str] = []

    async def main():
        for engine, collection in collections.items():
            await _ingest(engine, collection, _notes(tmp_path, collection))
        searches = [0]

        async def search_forever():
            while True:
                try:
                    assert await searching.search(collections[searching], _QUESTION, limit=3)
                    searches[0] += 1
                except Exception as exc:  # noqa: BLE001 - reported below
                    errors.append(repr(exc))
                    await asyncio.sleep(0.01)

        # More searchers than the pool has connections, so some wait for one.
        tasks = [asyncio.create_task(search_forever()) for _ in range(2 * engine_mod._SEARCH_POOL_MAX_SIZE)]
        try:
            await _wait_for(searches, 20, errors, "before the other agent closed")
            await closing.drop_collection(collections[closing])
            await closing.aclose()  # the first agent's aclose()
            await _wait_for(searches, searches[0] + 40, errors, "after the other agent closed")
        finally:
            await _stop(tasks)
        await searching.drop_collection(collections[searching])
        await searching.aclose()
        return await _connections_left(dsn)

    try:
        assert asyncio.run(main()) == 0
        assert errors == []
    finally:
        closing.shutdown()
        searching.shutdown()


def test_an_engine_searched_on_a_new_loop_each_call_keeps_one_pool(tmp_path, monkeypatch):
    # SDK code that runs each call with asyncio.run: only the engine's first loop gets its pool;
    # searches on later loops use a pool of their own for the call, as before, instead of leaving
    # one open on every loop that ended.
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    engine = _prod_engine(tmp_path, monkeypatch, dsn, "knowledge")
    collection = f"kb_poolengine_{uuid.uuid4().hex[:8]}"

    async def cleanup():
        await engine.drop_collection(collection)
        await engine.aclose()
        return await _connections_left(dsn)

    home = asyncio.new_event_loop()  # the loop the app keeps, as a server or an SDK app does
    try:
        home.run_until_complete(_ingest(engine, collection, _notes(tmp_path, "notes")))
        home_pool = engine._search_pool
        assert home_pool is not None
        for _ in range(3):  # calls made on a new loop each
            assert asyncio.run(engine.search(collection, _QUESTION, limit=3))
        assert engine._search_pool is home_pool
        assert home.run_until_complete(cleanup()) == 0  # aclose() on the home loop closed it
        assert engine._search_pool is None
    finally:
        home.close()
        engine.shutdown()


def test_a_collection_with_no_upload_yet_is_searched_without_a_warning_and_stays_without_a_table(
    tmp_path, monkeypatch
):
    # The first search of every new session: its collection has no table until the first upload.
    from loguru import logger

    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    engine = _prod_engine(tmp_path, monkeypatch, dsn, "knowledge")
    collection = f"kb_noupload_{uuid.uuid4().hex[:8]}"
    warnings: list[str] = []
    handler = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")

    async def main():
        try:
            await engine.warmup()
            for _ in range(3):
                assert await engine.search(collection, _QUESTION, limit=3) == []
            return await _table_exists(dsn, engine_mod._sanitize_collection(collection))
        finally:
            await engine.aclose()

    try:
        assert asyncio.run(main()) is False  # a search created no table
        assert [w for w in warnings if "does not exist" in w or "documents on record" in w] == []
    finally:
        logger.remove(handler)
        engine.shutdown()


def test_a_table_lost_after_an_upload_is_warned_about_once(tmp_path, monkeypatch):
    from loguru import logger

    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    engine = _prod_engine(tmp_path, monkeypatch, dsn, "knowledge")
    collection = f"kb_lost_{uuid.uuid4().hex[:8]}"
    table = engine_mod._sanitize_collection(collection)
    warnings: list[str] = []
    handler = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")

    async def main():
        try:
            await _ingest(engine, collection, _notes(tmp_path, "lost"))
            await _drop_table(dsn, table)  # lost outside CUGA
            for _ in range(3):
                assert await engine.search(collection, _QUESTION, limit=3) == []
        finally:
            await engine.aclose()

    try:
        asyncio.run(main())
        # The engine's own warning, once; the keyword leg has its own message for a lost table.
        assert len([w for w in warnings if "documents on record" in w]) == 1
    finally:
        logger.remove(handler)
        asyncio.run(engine.drop_collection(collection))
        engine.shutdown()


def test_aclose_does_not_wait_for_a_search_blocked_on_a_table_lock(tmp_path, monkeypatch):
    # A dense search that waits for a lock keeps its connection busy, and Pool.close() waits for
    # every connection in use: aclose() ends after its budget, with the connection cut.
    import contextlib

    monkeypatch.setattr(engine_mod, "_SEARCH_DRAIN_SECONDS", 0.5)
    monkeypatch.setattr(engine_mod, "_SEARCH_CLOSE_GRACE_SECONDS", 0.5)
    dsn = _dsn()
    asyncio.run(_setup_extension(dsn))
    engine = _prod_engine(tmp_path, monkeypatch, dsn, "knowledge")
    collection = f"kb_locked_{uuid.uuid4().hex[:8]}"
    table = engine_mod._sanitize_collection(collection)

    async def main():
        await _ingest(engine, collection, _notes(tmp_path, "locked"))
        locker = await asyncpg.connect(dsn)
        transaction = locker.transaction()
        await transaction.start()
        await locker.execute(f'LOCK TABLE "{table}" IN ACCESS EXCLUSIVE MODE')
        searching = asyncio.create_task(engine.search(collection, _QUESTION, limit=3))
        try:
            for _ in range(500):  # until the search's connection waits for the lock
                waiting = await locker.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1 "
                    "AND datname = current_database() AND wait_event_type = 'Lock'",
                    engine_mod._SEARCH_POOL_APPLICATION_NAME,
                )
                if waiting:
                    break
                await asyncio.sleep(0.02)
            assert waiting, "the search never waited for the lock"
            started = time.monotonic()
            await engine.aclose()
            elapsed = time.monotonic() - started
        finally:
            await transaction.rollback()  # the server ends the cut session once its lock wait is over
            await locker.close()
            searching.cancel()
            with contextlib.suppress(BaseException):
                await searching
        return elapsed, await _connections_left(dsn)

    try:
        elapsed, left = asyncio.run(asyncio.wait_for(main(), _DEADLINE_S))
        assert elapsed < 5  # not for as long as the lock is held
        assert left == 0  # the blocked connection was cut: it is not kept by a pool
    finally:
        asyncio.run(engine.drop_collection(collection))
        engine.shutdown()
