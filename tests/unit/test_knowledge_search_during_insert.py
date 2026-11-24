"""Search must not wait for an upload. Inserting a file embeds all of its chunks (minutes with a
local embedder on 2 CPUs), and every search takes the engine's vector-store lock to find its
collection; holding that lock for the whole insert stopped every agent's search until the upload
finished (seen as searches over 60 s during ingest)."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _sanitize_collection

pytestmark = pytest.mark.unit

UPLOADING, OTHER = _sanitize_collection("kb_uploading"), _sanitize_collection("kb_other")


def _doc(text: str):
    return SimpleNamespace(page_content=text, metadata={"filename": "f.txt", "page": 1})


class _Adapter:
    """``add_documents`` blocks until released, as a long embedding does."""

    def __init__(self) -> None:
        self.inserting, self.release = threading.Event(), threading.Event()
        self.dropped_while_inserting = None

    def add_documents(self, docs, **_kwargs):
        self.inserting.set()
        assert self.release.wait(timeout=10)
        return {"num_added": len(docs), "num_skipped": 0}

    def search(self, q, k=10):
        return [(_doc("dense hit"), 0.9)]

    def search_lexical(self, q, k=10):
        return []

    def drop(self) -> None:
        self.dropped_while_inserting = self.inserting.is_set() and not self.release.is_set()


def _engine(monkeypatch) -> tuple[KnowledgeEngine, _Adapter]:
    cfg = KnowledgeConfig(
        enabled=True,
        persist_dir=Path(tempfile.mkdtemp(prefix="cuga-search-insert-")),
        embedding_provider="fastembed",
        search_hybrid_mode="auto",
        search_junk_filter="off",
        rerank_enabled=False,
    )
    eng = KnowledgeEngine(cfg)

    async def _noop(*_a, **_k):
        return None

    async def _not_stored(*_a, **_k):
        return False

    async def _no_tasks(*_a, **_k):
        return []

    monkeypatch.setattr(eng, "_ensure_metadata_ready", _noop)
    monkeypatch.setattr(eng, "_ensure_vector_store_cached", _noop)
    monkeypatch.setattr(
        eng,
        "_metadata",
        SimpleNamespace(document_exists=_not_stored, delete_collection_metadata=_noop, list_tasks=_no_tasks),
    )
    uploading = _Adapter()
    eng._vector_stores[UPLOADING] = uploading
    eng._vector_stores[OTHER] = _Adapter()
    return eng, uploading


def _insert(eng: KnowledgeEngine):
    return eng._insert_documents_async(UPLOADING, [_doc("chunk")], f"{UPLOADING}/f.txt", "f.txt", True)


@pytest.mark.parametrize("collection", [OTHER, UPLOADING], ids=["another collection", "the same collection"])
def test_a_search_returns_while_a_file_is_being_inserted(monkeypatch, collection):
    eng, uploading = _engine(monkeypatch)

    async def scenario():
        insert = asyncio.create_task(_insert(eng))
        await asyncio.to_thread(uploading.inserting.wait, 5)
        t = time.monotonic()
        results, _ = await asyncio.wait_for(
            eng.search_with_stats(collection, "question", limit=5, scope="agent"), 5
        )
        waited = time.monotonic() - t
        uploading.release.set()
        await insert
        return results, waited

    results, waited = asyncio.run(scenario())

    assert waited < 1.0, f"search waited {waited:.1f}s for the upload"
    assert [r.text for r in results] == ["dense hit"]


def test_dropping_a_conversations_collection_waits_for_an_insert_in_progress(monkeypatch):
    # The ingest holds the collection's lock while it inserts; the drop takes the same lock, so it
    # cannot remove the table under the insert (it used to rely on the global lock for that).
    eng, uploading = _engine(monkeypatch)

    async def scenario():
        async def ingest():
            async with eng._get_collection_lock(UPLOADING):
                await _insert(eng)

        insert = asyncio.create_task(ingest())
        await asyncio.to_thread(uploading.inserting.wait, 5)
        drop = asyncio.create_task(eng.drop_collection(UPLOADING))
        await asyncio.sleep(0.2)
        uploading.release.set()
        await asyncio.gather(insert, drop)

    asyncio.run(scenario())

    assert uploading.dropped_while_inserting is False


# --- deletes and drops: the global lock is held only to look the adapter up ---


class _SlowWriteAdapter(_Adapter):
    """``delete_by_source`` and ``drop`` block until the test releases them, as a long
    Postgres delete (one row at a time) or a DROP TABLE waiting on a lock does. They give up
    after 3 s, so on code that blocks the search the test fails instead of hanging."""

    def __init__(self) -> None:
        super().__init__()
        self.writing = threading.Event()
        self.released_by_test: bool | None = None

    def _block(self) -> None:
        self.writing.set()
        self.released_by_test = self.release.wait(timeout=3)

    def delete_by_source(self, source_id: str) -> None:
        self._block()

    def drop(self) -> None:
        self._block()


def _delete(eng: KnowledgeEngine):
    return asyncio.to_thread(eng._delete_vector_and_file, UPLOADING, "f.txt")


def _drop(eng: KnowledgeEngine):
    return eng.drop_collection(UPLOADING)


def _drop_vectors(eng: KnowledgeEngine):
    return eng.drop_collection_vectors(UPLOADING)


@pytest.mark.unit
@pytest.mark.parametrize("write", [_delete, _drop, _drop_vectors], ids=["delete", "drop", "drop vectors"])
def test_a_search_returns_while_another_collection_is_deleted_from_or_dropped(monkeypatch, write):
    eng, _ = _engine(monkeypatch)

    async def _default_embeddings(*_a, **_k):
        return None

    monkeypatch.setattr(eng, "_resolve_embeddings_for_collection", _default_embeddings)
    busy = _SlowWriteAdapter()
    eng._vector_stores[UPLOADING] = busy

    async def scenario():
        task = asyncio.create_task(write(eng))
        await asyncio.to_thread(busy.writing.wait, 5)
        results, _ = await asyncio.wait_for(
            eng.search_with_stats(OTHER, "question", limit=5, scope="agent"), 5
        )
        busy.release.set()
        await task
        return results

    results = asyncio.run(scenario())

    assert busy.released_by_test, "the search waited for the delete or drop to finish"
    assert [r.text for r in results] == ["dense hit"]


@pytest.mark.unit
@pytest.mark.parametrize("write", [_drop, _drop_vectors], ids=["drop", "drop vectors"])
def test_an_adapter_cached_during_a_drop_is_evicted(monkeypatch, write):
    # A search in the collection being dropped can cache a new adapter while the table is
    # dropped; it must not survive the drop (a reindex would insert through its stale store).
    eng, _ = _engine(monkeypatch)

    async def _default_embeddings(*_a, **_k):
        return None

    monkeypatch.setattr(eng, "_resolve_embeddings_for_collection", _default_embeddings)
    busy = _SlowWriteAdapter()
    eng._vector_stores[UPLOADING] = busy

    async def scenario():
        task = asyncio.create_task(write(eng))
        await asyncio.to_thread(busy.writing.wait, 5)
        with eng._vector_store_lock:
            eng._vector_stores[UPLOADING] = _Adapter()
        busy.release.set()
        await task

    asyncio.run(scenario())

    assert busy.released_by_test
    assert UPLOADING not in eng._vector_stores
