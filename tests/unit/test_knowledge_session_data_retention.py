"""A conversation's knowledge is deleted for real: by a conversation delete and by the 7-day sweep.

Before, ``drop_collection`` dropped the vector table only when this process had the collection's
adapter cached. After a restart, an eviction from the adapter cache, or on another replica, the
vectors and chunk text stayed forever, while the metadata that would let a later sweep find them
was deleted. The first sweep ran only after an hour, so a pod restarted more often never swept,
and the sweep left the session's filenames and overrides in the session record.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path

import pytest

from cuga.backend.knowledge import engine as engine_mod
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine
from cuga.backend.knowledge.session_provider import (
    PersistentSessionProvider,
    SessionKnowledgeState,
    session_collection_name,
)
from cuga.backend.knowledge.storage.adapter import _table_name
from cuga.backend.knowledge.vector_store import KNOWLEDGE_LOCAL_VECTORS_DB

pytestmark = pytest.mark.unit


class _Words:
    model_max_length = 512

    def tokenize(self, text):
        return text.split()


class _FakeEmbedder:
    _tokenizer = _Words()

    @staticmethod
    def _vec(text: str) -> list[float]:
        return [b / 255.0 for b in (hashlib.sha256(text.encode()).digest() * 12)[:384]]

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


@pytest.fixture(autouse=True)
def fake_models(monkeypatch):
    monkeypatch.setattr(engine_mod, "create_embeddings", lambda cfg: _FakeEmbedder())
    monkeypatch.setattr(engine_mod, "_load_hf_tokenizer_for_chunking", lambda name: _Words())


def _engine(persist: Path) -> KnowledgeEngine:
    return KnowledgeEngine(
        KnowledgeConfig(
            enabled=True,
            persist_dir=persist,
            embedding_provider="huggingface",
            embedding_model="fake-384",
            chunk_size=400,
            chunk_overlap=0,
        )
    )


def _doc(tmp_path: Path, name: str) -> Path:
    path = tmp_path / "src" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n\nPrivate notes. " + " ".join(f"word{i}" for i in range(200)))
    return path


def _vector_tables(persist: Path, collection: str) -> list[str]:
    """The collection's tables in the local vector database: the vectors, their shadow tables and
    the keyword index."""
    table = _table_name(collection, postgres=False)
    with sqlite3.connect(persist / KNOWLEDGE_LOCAL_VECTORS_DB) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE ?", (f"{table}%",)
        )
        return sorted(r[0] for r in rows)


def _ingest_then_close(persist: Path, tmp_path: Path, collection: str) -> None:
    engine = _engine(persist)

    async def run():
        assert (await engine.ingest(collection, _doc(tmp_path, f"{collection}.md")))["status"] == "completed"
        await engine.aclose()

    asyncio.run(run())
    engine.shutdown()


def test_a_conversation_delete_after_a_restart_drops_its_vectors(tmp_path):
    persist = tmp_path / "knowledge"
    collection = session_collection_name("thread-restart")
    _ingest_then_close(persist, tmp_path, collection)
    assert _vector_tables(persist, collection)

    restarted = _engine(persist)  # a new process: the collection's adapter is not cached

    async def delete():
        dropped = await restarted.drop_collection(collection)
        config = await restarted._metadata.get_collection_config(collection)
        await restarted.aclose()
        return dropped, config

    dropped, config = asyncio.run(delete())
    restarted.shutdown()

    assert _vector_tables(persist, collection) == [], "the vectors and chunk text outlived the delete"
    assert dropped is True
    assert config is None


def test_a_failed_drop_keeps_the_metadata_so_the_next_sweep_retries(tmp_path):
    persist = tmp_path / "knowledge"
    collection = session_collection_name("thread-unreachable")
    _ingest_then_close(persist, tmp_path, collection)
    engine = _engine(persist)

    class _Unreachable:
        def drop(self):
            raise ConnectionError("server closed the connection")

    async def scenario():
        await engine._ensure_metadata_ready()
        engine._vector_stores[collection] = _Unreachable()
        first = await engine.drop_collection(collection)  # a conversation delete still succeeds
        kept = await engine._metadata.get_collection_config(collection)
        second = await engine.drop_collection(collection)  # the next sweep, with the database back
        gone = await engine._metadata.get_collection_config(collection)
        await engine.aclose()
        return first, kept, second, gone

    first, kept, second, gone = asyncio.run(scenario())
    engine.shutdown()

    assert first is False and kept is not None, "the metadata went, so no later sweep could find the vectors"
    assert second is True and gone is None
    assert _vector_tables(persist, collection) == []


def test_the_sweep_runs_soon_after_start_and_clears_the_session_record(tmp_path, monkeypatch):
    persist = tmp_path / "knowledge"
    old = session_collection_name("thread-old")
    new = session_collection_name("thread-new")
    for collection in (old, new):
        _ingest_then_close(persist, tmp_path, collection)

    provider = PersistentSessionProvider(tmp_path / "session_knowledge.json")
    for thread in ("thread-old", "thread-new"):
        provider.save_session(
            thread,
            SessionKnowledgeState(
                thread_id=thread,
                user_id="u1",
                tenant_id="t1",
                filenames=[f"{thread}.md"],
                overrides={"citations": False},
                created_at="2026-11-01T00:00:00+00:00",
            ),
        )

    monkeypatch.setattr(engine_mod, "_FIRST_SWEEP_DELAY_S", 0.05)
    engine = _engine(persist)
    engine.on_session_expired = provider.clear_collection

    async def scenario():
        await engine._ensure_metadata_ready()
        # First upload more than 7 days ago.
        await engine._metadata.execute(
            "UPDATE collection_config SET created_at = ? WHERE collection = ?",
            ("2026-11-01T00:00:00+00:00", old),
        )
        await engine._metadata.commit()
        engine.start_background_tasks()
        for _ in range(200):  # the first sweep, long before the hourly one
            if not _vector_tables(persist, old):
                break
            await asyncio.sleep(0.05)
        await engine.aclose()

    asyncio.run(scenario())
    engine.shutdown()

    assert _vector_tables(persist, old) == []
    assert _vector_tables(persist, new), "a collection younger than 7 days was swept"
    swept = PersistentSessionProvider(tmp_path / "session_knowledge.json").get_session("thread-old")
    assert swept is not None and swept.user_id == "u1", "the thread's owner must survive (see clear_session)"
    assert swept.filenames == [] and swept.overrides == {}
    kept = PersistentSessionProvider(tmp_path / "session_knowledge.json").get_session("thread-new")
    assert kept.filenames == ["thread-new.md"]
