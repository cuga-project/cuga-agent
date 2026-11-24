"""A new upload must not wait for another file of the same collection to embed.

The ingest held the per-collection lock around ``add_documents``, which embeds
every chunk of the file before inserting it: minutes with a local embedder on
a small machine. Task creation (the upload request), deletes, drop and reindex
take the same lock, so all of them waited for the whole embedding (one upload
request took 194 s on a 2-CPU pod). The ingest now embeds before taking the
lock and holds it only for the insert of the ready vectors.
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine

pytestmark = pytest.mark.unit

COLL = "c"
FNAME = "a.txt"
MISSING = Path("/tmp/a.txt-does-not-exist")


class _ParkedAdapter:
    """Vector store whose embedding parks until the test releases it.

    ``add_documents`` embeds when it gets no vectors, like the real adapter, so
    on the old code the parked embed runs inside the collection lock.
    """

    def __init__(self) -> None:
        self.embeddings = object()
        self.started = threading.Event()
        self.release = threading.Event()
        self.added: list[dict] = []
        self.progress_cb = None

    def embed_for_insert(self, documents, stage_timings=None, progress_cb=None):
        # Kept so a test can emit progress mid-embedding, as the real batches do.
        self.progress_cb = progress_cb
        self.started.set()
        assert self.release.wait(10), "test deadlock: embedding never released"
        if progress_cb is not None:
            # A late progress emit: it must not land after a cancel's terminal write.
            progress_cb("embed", len(documents), len(documents))
        return [[0.5, 0.5] for _ in documents]

    def add_documents(self, documents, vectors=None, stage_timings=None, progress_cb=None):
        given = vectors is not None
        if vectors is None:
            vectors = self.embed_for_insert(documents, stage_timings=stage_timings, progress_cb=progress_cb)
        self.added.append({"docs": documents, "vectors": vectors, "given": given})
        return {"num_added": len(documents), "num_skipped": 0}

    def delete_by_source(self, source_id: str) -> None:
        pass

    def drop(self) -> None:
        pass


def _engine() -> tuple[KnowledgeEngine, _ParkedAdapter]:
    cfg = KnowledgeConfig(
        enabled=True,
        persist_dir=Path(tempfile.mkdtemp(prefix="cuga-embed-lock-")),
        embedding_provider="fastembed",
    )
    eng = KnowledgeEngine(cfg)

    async def _noop(*a, **k):
        return None

    eng._ensure_collection_config = _noop
    eng._ensure_vector_store_cached = _noop
    eng._load_document = lambda path, pinned=None: [Document(page_content="hello", metadata={})]
    adapter = _ParkedAdapter()
    eng._vector_stores[COLL] = adapter
    return eng, adapter


async def _start_ingest(eng: KnowledgeEngine, adapter: _ParkedAdapter) -> asyncio.Task:
    await eng._ensure_metadata_ready()
    await eng._metadata.create_task("t1", COLL, 1, {FNAME: {"filename": FNAME, "status": "pending"}})
    cancel_event = asyncio.Event()
    eng._active_tasks["t1"] = cancel_event
    worker = asyncio.create_task(
        eng._ingest_inner(COLL, MISSING, FNAME, "t1", True, cancel_event, skip_file_copy=True)
    )
    assert await asyncio.to_thread(adapter.started.wait, 5), "embedding never started"
    return worker


async def test_new_upload_is_not_blocked_by_another_files_embedding():
    eng, adapter = _engine()
    worker = await _start_ingest(eng, adapter)
    try:
        # The upload request creates its task under the collection lock.
        task = await asyncio.wait_for(eng._create_task_entry(COLL, "b.txt"), 2)
        assert task["status"] == "pending"
        assert not adapter.release.is_set(), "the upload only got through because the embedding ended"
    finally:
        adapter.release.set()
        await worker

    row = await eng._metadata.get_task("t1")
    assert row["status"] == "completed"
    assert len(adapter.added) == 1
    assert adapter.added[0]["given"], "the insert embedded again instead of using the precomputed vectors"


async def test_delete_of_another_file_is_not_blocked_by_embedding():
    eng, adapter = _engine()
    eng._delete_vector_and_file = lambda collection, filename: None
    await eng._ensure_metadata_ready()
    await eng._metadata.add_document(COLL, "other.txt", 1, preview="x")
    worker = await _start_ingest(eng, adapter)
    try:
        await asyncio.wait_for(eng.delete_document(COLL, "other.txt"), 2)
        assert not await eng._metadata.document_exists(COLL, "other.txt")
    finally:
        adapter.release.set()
        await worker
    assert (await eng._metadata.get_task("t1"))["status"] == "completed"


async def test_cancel_during_embedding_writes_nothing():
    eng, adapter = _engine()
    worker = await _start_ingest(eng, adapter)
    try:
        cancelled = await eng.cancel_task("t1")
        # Embedding writes nothing to any store, so the cancel is honoured, not refused.
        assert cancelled["status"] == "cancelled"
        assert "t1" not in eng._uncancellable_tasks
    finally:
        adapter.release.set()
        await worker

    assert adapter.added == [], "a cancelled ingest inserted its chunks"
    assert not await eng._metadata.document_exists(COLL, FNAME)
    row = await eng._metadata.get_task("t1")
    assert row["status"] == "cancelled"
    assert row["file_tasks"][FNAME].get("status") == "cancelled", row["file_tasks"]


async def test_progress_after_cancel_keeps_the_file_cancelled():
    eng, adapter = _engine()
    worker = await _start_ingest(eng, adapter)
    try:
        await eng.cancel_task("t1")
        # The embedding keeps running after the cancel and reports another batch.
        await asyncio.to_thread(adapter.progress_cb, "embed", 1, 2)
        await asyncio.sleep(0.2)
        row = await eng._metadata.get_task("t1")
        assert row["status"] == "cancelled"
        assert row["file_tasks"][FNAME].get("status") == "cancelled", row["file_tasks"]
    finally:
        adapter.release.set()
        await worker


async def test_slow_progress_write_does_not_land_after_the_cancel():
    eng, adapter = _engine()
    worker = await _start_ingest(eng, adapter)
    real_update = eng._metadata.update_task

    async def slow_embed_update(task_id, **fields):
        # A slow metadata store: this embed progress write finishes after the cancel.
        if any(ft.get("stage") == "embed" for ft in (fields.get("file_tasks") or {}).values()):
            await asyncio.sleep(0.5)
        return await real_update(task_id, **fields)

    eng._metadata.update_task = slow_embed_update
    try:
        # One batch reported before the cancel; its write is still in flight.
        await asyncio.to_thread(adapter.progress_cb, "embed", 1, 2)
        await asyncio.sleep(0.05)
        await eng.cancel_task("t1")
    finally:
        adapter.release.set()
        await worker
    await asyncio.sleep(0.8)

    row = await eng._metadata.get_task("t1")
    assert row["status"] == "cancelled"
    assert row["file_tasks"][FNAME].get("status") == "cancelled", row["file_tasks"]


async def test_drop_collection_during_embedding_stops_the_ingest():
    eng, adapter = _engine()

    async def _recache(collection):
        # Like the real one: a worker that reaches the insert after the drop re-creates the store.
        eng._vector_stores.setdefault(collection, adapter)

    eng._ensure_vector_store_cached = _recache
    worker = await _start_ingest(eng, adapter)
    try:
        await asyncio.wait_for(eng.drop_collection(COLL), 2)
    finally:
        adapter.release.set()
        await worker

    assert adapter.added == [], "the dropped collection got the file's chunks back"
    assert not await eng._metadata.document_exists(COLL, FNAME)
    # The drop deletes the collection's task rows too; none may be left running.
    row = await eng._metadata.get_task("t1")
    assert row is None or row["status"] == "cancelled", row


async def test_changed_embedder_embeds_again_inside_the_lock():
    eng, adapter = _engine()
    adapter.release.set()
    await eng._ensure_metadata_ready()
    docs = [Document(page_content="x", metadata={"source": f"{COLL}/{FNAME}", "filename": FNAME})]
    vecs = [[9.0, 9.0]]

    # Vectors made by another embedder (the adapter was rebuilt meanwhile) are not used.
    await eng._insert_documents_async(
        COLL, docs, f"{COLL}/{FNAME}", FNAME, True, precomputed=(object(), vecs)
    )
    assert adapter.added[-1]["given"] is False
    assert adapter.added[-1]["vectors"] == [[0.5, 0.5]]

    await eng._insert_documents_async(
        COLL, docs, f"{COLL}/{FNAME}", FNAME, True, precomputed=(adapter.embeddings, vecs)
    )
    assert adapter.added[-1]["given"] is True
    assert adapter.added[-1]["vectors"] == vecs


class _CountingEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.calls = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [[float(i + 1), 1.0, 0.0, 0.0] for i in range(len(texts))]

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 1.0, 0.0, 0.0]


def test_add_documents_uses_given_vectors(tmp_path: Path):
    pytest.importorskip("sqlite_vec")
    from cuga.backend.knowledge.storage.local import create_storage_local_knowledge_store

    emb = _CountingEmbeddings()
    store = create_storage_local_knowledge_store(
        "kb_given", emb, str(tmp_path / "kb.db"), embedding_batch_size=2
    )
    docs = [
        Document(page_content=f"chunk {i}", metadata={"source": "kb/a.txt", "filename": "a.txt"})
        for i in range(5)
    ]
    timings: dict = {}
    events: list[tuple[str, int, int]] = []

    vectors = store.embed_for_insert(docs, stage_timings=timings, progress_cb=lambda *e: events.append(e))
    assert len(vectors) == 5
    assert [d for s, d, _ in events if s == "embed"] == [2, 4, 5]
    assert "embed_s" in timings
    embeds_before_insert = emb.calls

    result = store.add_documents(
        docs, vectors=vectors, stage_timings=timings, progress_cb=lambda *e: events.append(e)
    )
    assert result["num_added"] == 5
    assert emb.calls == embeds_before_insert, "add_documents embedded again although vectors were given"
    assert "insert_s" in timings
    stages = [s for s, _, _ in events]
    assert "insert_start" in stages and stages[-1] == "insert"
    assert len(store.search("chunk", k=10)) == 5


async def test_progress_write_slower_than_the_drain_does_not_kill_the_ingest():
    eng, adapter = _engine()
    worker = await _start_ingest(eng, adapter)
    real_update = eng._metadata.update_task

    async def slow_embed_update(task_id, **fields):
        # Slower than the 2 s drain: the first drain gives up on it and cancels it.
        if any(ft.get("stage") == "embed" for ft in (fields.get("file_tasks") or {}).values()):
            await asyncio.sleep(3)
        return await real_update(task_id, **fields)

    eng._metadata.update_task = slow_embed_update
    adapter.release.set()
    # The second drain used to await the cancelled emit again; its CancelledError
    # escaped the drain and left the task processing forever.
    await asyncio.wait_for(worker, 15)

    assert (await eng._metadata.get_task("t1"))["status"] == "completed"
    assert len(adapter.added) == 1


class _ProbeRejectingEmbeddings(_CountingEmbeddings):
    """A rate-limited provider: document batches go through, the dimension probe is rejected."""

    def __init__(self) -> None:
        super().__init__()
        self.queries: list[str] = []

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        raise RuntimeError("429 rate limited")


@pytest.mark.unit
def test_first_insert_with_given_vectors_sizes_the_table_from_them(tmp_path: Path):
    """The file was already embedded outside the lock: probing the embedder for the dimension
    afterwards costs a request, and when it is rate limited the upload failed with its vectors
    thrown away."""
    pytest.importorskip("sqlite_vec")
    from cuga.backend.knowledge.storage.local import create_storage_local_knowledge_store

    emb = _ProbeRejectingEmbeddings()
    store = create_storage_local_knowledge_store("kb_new", emb, str(tmp_path / "kb.db"))
    docs = [
        Document(page_content=f"chunk {i}", metadata={"source": "kb/a.txt", "filename": "a.txt"})
        for i in range(3)
    ]

    vectors = store.embed_for_insert(docs)
    result = store.add_documents(docs, vectors=vectors)

    assert result["num_added"] == 3
    assert emb.queries == []
