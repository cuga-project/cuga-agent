"""An upload that a server restart interrupts is finished after the restart.

Before, a restart (a deploy, an eviction, an OOM kill) marked every upload in flight
"interrupted by server restart" and nothing retried it: users had to find and repeat them. Uploads
are now staged next to the knowledge files before they are processed; at start the server resumes
the ones a restart left behind, without the chunks the interrupted run had already inserted.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from langchain_core.documents import Document

from cuga.backend.knowledge import engine as engine_mod
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _sanitize_collection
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


COLLECTION = _sanitize_collection("kb_agent_resume")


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
    path = tmp_path / "upload" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n\nThe policy covers dental. " + " ".join(f"word{i}" for i in range(300)))
    return path


def _rows(persist: Path) -> int:
    table = _table_name(COLLECTION, postgres=False)
    with sqlite3.connect(persist / KNOWLEDGE_LOCAL_VECTORS_DB) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}__fts").fetchone()[0]


def _staging(persist: Path) -> list[Path]:
    root = persist / "staging"
    return sorted(root.iterdir()) if root.exists() else []


def _crash_during_upload(persist: Path, upload: Path, filename: str, resumes: int = 0) -> str:
    """What a process that died mid-upload leaves behind: the staged file, the task marked running,
    and the chunks it had inserted so far."""
    engine = _engine(persist)

    async def crash():
        await engine._ensure_metadata_ready()
        task_id = (await engine._create_task_entry(COLLECTION, filename))["task_id"]
        engine._stage_upload(COLLECTION, upload, filename, task_id, True)
        if resumes:
            meta = persist / "staging" / task_id / "meta.json"
            meta.write_text(json.dumps({**json.loads(meta.read_text()), "resumes": resumes}))
        await engine._ensure_vector_store_cached(COLLECTION)
        engine._vector_stores[COLLECTION].add_documents(
            [Document(page_content="half of the file", metadata={"source": f"{COLLECTION}/{filename}"})]
        )
        await engine._metadata.update_task(task_id, status="running")
        await engine.aclose()
        return task_id

    task_id = asyncio.run(crash())
    engine.shutdown()
    return task_id


def _restart_and_wait(persist: Path, task_id: str) -> tuple[dict, list[dict]]:
    engine = _engine(persist)

    async def restart():
        engine.start_background_tasks()
        task = None
        for _ in range(200):
            task = await engine.get_task(task_id)
            if (
                task
                and task["status"] in ("completed", "cancelled")
                or (task and task["status"] == "failed" and not _staging(persist))
            ):
                break
            await asyncio.sleep(0.05)
        documents = await engine._metadata.list_documents(COLLECTION)
        await engine.aclose()
        return task, documents

    result = asyncio.run(restart())
    engine.shutdown()
    return result


def test_an_upload_interrupted_by_a_restart_finishes_after_it_without_duplicates(tmp_path):
    persist = tmp_path / "knowledge"
    task_id = _crash_during_upload(persist, _doc(tmp_path, "policy.md"), "policy.md")

    task, documents = _restart_and_wait(persist, task_id)

    assert task["status"] == "completed"
    assert [d["filename"] for d in documents] == ["policy.md"]
    # Only the resumed run's chunks: the interrupted run's partial insert is gone.
    assert _rows(persist) == documents[0]["chunk_count"]
    assert (persist / "files" / COLLECTION / "policy.md").exists()
    assert _staging(persist) == []


def test_an_upload_that_interrupted_the_server_twice_is_not_retried_again(tmp_path):
    persist = tmp_path / "knowledge"
    task_id = _crash_during_upload(persist, _doc(tmp_path, "huge.md"), "huge.md", resumes=2)

    task, documents = _restart_and_wait(persist, task_id)

    assert task["status"] == "failed", "a file that keeps killing the server must not loop forever"
    assert documents == []
    assert _staging(persist) == []


def test_a_finished_upload_leaves_nothing_staged(tmp_path):
    persist = tmp_path / "knowledge"
    engine = _engine(persist)

    async def run():
        result = await engine.ingest(COLLECTION, _doc(tmp_path, "done.md"))
        await engine.aclose()
        return result

    assert asyncio.run(run())["status"] == "completed"
    engine.shutdown()
    assert _staging(persist) == []


def test_a_cancelled_ingest_keeps_its_staged_upload_for_the_next_start(tmp_path, monkeypatch):
    # A rolling deploy stops the server gracefully: its running ingests are cancelled, not failed.
    persist = tmp_path / "knowledge"
    engine = _engine(persist)
    started = asyncio.Event()

    async def _never_finishes(*_a, **_k):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(engine, "_ingest_inner", _never_finishes)

    async def stop_during_upload():
        await engine._ensure_metadata_ready()
        task_id = (await engine._create_task_entry(COLLECTION, "slow.md"))["task_id"]
        run = asyncio.ensure_future(
            engine._run_ingest(COLLECTION, _doc(tmp_path, "slow.md"), "slow.md", task_id, True)
        )
        await started.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        await engine.aclose()

    asyncio.run(stop_during_upload())
    engine.shutdown()
    assert [p.name for p in _staging(persist)], "the staged upload went, so the next start cannot resume it"


def test_the_first_request_after_the_restart_sees_the_upload_pending_not_failed(tmp_path):
    # The UI polls the task and stops at a terminal status: a resumed upload that reads "failed"
    # for a moment would show as failed although it then completes.
    persist = tmp_path / "knowledge"
    task_id = _crash_during_upload(persist, _doc(tmp_path, "policy.md"), "policy.md")
    engine = _engine(persist)

    async def first_poll():
        engine._resume_uploads = True  # what start_background_tasks sets before any request
        task = await engine.get_task(task_id)  # the first request after the restart
        await engine.aclose()
        return task

    task = asyncio.run(first_poll())
    engine.shutdown()
    assert task["status"] == "pending"
