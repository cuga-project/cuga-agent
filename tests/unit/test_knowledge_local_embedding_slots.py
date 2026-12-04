"""Uploads embed concurrently since the embedding moved out of the collection lock. With a local
model each file being embedded holds about 0.8 GiB, so 8 at once peaked at 8.6 GiB in a 6 GB pod.
Local embedding is now bounded by what fits the container's memory limit (or an explicit setting);
network embedders keep their concurrency."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import time
from pathlib import Path

import pytest

from cuga.backend.knowledge import engine as engine_mod
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import KnowledgeEngine, _local_embedding_slots, _sanitize_collection
from cuga.backend.utils import memory_limit

pytestmark = pytest.mark.unit

GIB = 1024**3


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    v2, v1 = tmp_path / "memory.max", tmp_path / "memory.limit_in_bytes"
    monkeypatch.setattr(memory_limit, "_CGROUP_V2_MEMORY_MAX", v2)
    monkeypatch.setattr(memory_limit, "_CGROUP_V1_MEMORY_LIMIT", v1)
    monkeypatch.setattr(memory_limit, "_host_memory_bytes", lambda: 64 * GIB)
    memory_limit.memory_limit_bytes.cache_clear()
    yield v2, v1
    memory_limit.memory_limit_bytes.cache_clear()


@pytest.mark.parametrize(
    ("v2", "v1", "expected"),
    [
        ("6442450944\n", None, 6 * GIB),
        ("max\n", None, None),
        (None, "4294967296\n", 4 * GIB),
        (None, "9223372036854771712\n", None),  # cgroup v1's "no limit"
        ("137438953472\n", None, None),  # 128 GiB: at or above the host's RAM counts as none
        (None, None, None),  # no cgroup files (macOS, a VM)
        ("garbage\n", None, None),
    ],
)
def test_memory_limit_reads_the_container_limit(cgroup, v2, v1, expected):
    v2_path, v1_path = cgroup
    if v2 is not None:
        v2_path.write_text(v2)
    if v1 is not None:
        v1_path.write_text(v1)
    assert memory_limit.memory_limit_bytes() == expected


def _config(**kw) -> KnowledgeConfig:
    return KnowledgeConfig(enabled=True, persist_dir=Path(tempfile.mkdtemp(prefix="cuga-slots-")), **kw)


@pytest.mark.parametrize(
    ("limit_gib", "workers", "setting", "expected"),
    [
        (None, 2, 0, 2),  # no limit: the ingest workers alone
        (4, 2, 0, 1),  # the chart's 4 GiB pod: one file at a time
        (6, 2, 0, 2),  # 6 GiB fits 3, capped by the 2 workers
        (6, 8, 0, 3),  # 8 workers in a 6 GiB pod: 3, not 8 (8 peaked at 8.6 GiB)
        (2, 4, 0, 1),  # never below one
        (None, 4, 1, 1),  # an explicit setting wins
        (6, 4, 9, 4),  # but never above the ingest workers
    ],
)
def test_local_embedding_slots(monkeypatch, limit_gib, workers, setting, expected):
    monkeypatch.setattr(memory_limit, "memory_limit_bytes", lambda: limit_gib and limit_gib * GIB)
    slots, why = _local_embedding_slots(
        _config(max_ingest_workers=workers, max_concurrent_local_embeddings=setting)
    )
    assert slots == expected
    assert why


class _Adapter:
    """Records how many files embed at once."""

    embeddings = object()

    def __init__(self) -> None:
        self.running = 0
        self.peak = 0
        self._lock = threading.Lock()

    def embed_for_insert(self, docs, stage_timings=None, progress_cb=None):
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(0.1)
        with self._lock:
            self.running -= 1
        return [[0.0]] * len(docs)


def _peak_concurrent_embeddings(monkeypatch, provider: str) -> int:
    monkeypatch.setattr(memory_limit, "memory_limit_bytes", lambda: None)
    eng = KnowledgeEngine(
        _config(embedding_provider=provider, max_ingest_workers=4, max_concurrent_local_embeddings=1)
    )

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(eng, "_ensure_vector_store_cached", _noop)
    adapter = _Adapter()
    collection = _sanitize_collection("kb")
    eng._vector_stores[collection] = adapter

    async def four_uploads():
        await asyncio.gather(
            *(eng._embed_for_insert_async(collection, ["chunk"], None, None) for _ in range(4))
        )

    asyncio.run(four_uploads())
    eng.shutdown()
    return adapter.peak


def test_a_local_embedder_embeds_only_as_many_files_at_once_as_allowed(monkeypatch):
    assert _peak_concurrent_embeddings(monkeypatch, "fastembed") == 1


def test_a_network_embedder_is_not_limited_by_the_local_slots(monkeypatch):
    # Its memory is in the embedding service, not here; ingest workers and rate limits bound it.
    assert _peak_concurrent_embeddings(monkeypatch, "openai") == 4


def test_the_setting_rejects_a_negative_value():
    with pytest.raises(ValueError, match="max_concurrent_local_embeddings"):
        _config(max_concurrent_local_embeddings=-1).validate()


def test_the_environment_variable_sets_it(monkeypatch):
    from cuga.config import settings

    monkeypatch.setenv("CUGA_MAX_CONCURRENT_LOCAL_EMBEDDINGS", "3")
    assert KnowledgeConfig.from_settings(settings).max_concurrent_local_embeddings == 3


def test_the_engine_logs_how_many_files_it_embeds_at_once(monkeypatch):
    from loguru import logger

    monkeypatch.setattr(memory_limit, "memory_limit_bytes", lambda: 4 * GIB)
    lines: list[str] = []
    handler = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    try:
        eng = KnowledgeEngine(_config(embedding_provider="fastembed", max_ingest_workers=2))
        eng.shutdown()
    finally:
        logger.remove(handler)
    assert any("embeds 1 file(s) at once" in line and "4.0 GiB" in line for line in lines)
    assert engine_mod._LOCAL_EMBED_PER_FILE_BYTES == int(0.8 * GIB)
