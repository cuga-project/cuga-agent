"""The chunking tokenizer is loaded once, even when several files start ingesting together.

Each ingest thread builds its own chunker, which loads the embedding model's tokenizer. lru_cache
alone does not stop concurrent first calls, so 8 files starting at once loaded 8 copies (about
400 MB each for multilingual-e5-large).
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cuga.backend.knowledge.engine import _load_hf_tokenizer_for_chunking

pytestmark = pytest.mark.unit

_REPO = "intfloat/multilingual-e5-large"


@pytest.fixture(autouse=True)
def _clear_tokenizer_cache():
    _load_hf_tokenizer_for_chunking.cache_clear()
    yield
    _load_hf_tokenizer_for_chunking.cache_clear()


def _run_concurrently(n: int) -> list:
    # The barrier only lines up the starts. The fake loader never waits on it: once loads are
    # serialized, a wait inside the loader would deadlock.
    barrier = threading.Barrier(n)
    results: list = [None] * n

    def call(i: int) -> None:
        barrier.wait()
        results[i] = _load_hf_tokenizer_for_chunking(_REPO)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    return results


def test_concurrent_first_calls_load_tokenizer_once():
    calls = 0
    count_lock = threading.Lock()

    def slow_load(repo_id):
        nonlocal calls
        with count_lock:
            calls += 1
        # Long enough that every thread misses the cache while the first load runs.
        time.sleep(0.3)
        return SimpleNamespace(model_max_length=512)

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=slow_load):
        results = _run_concurrently(8)

    assert calls == 1
    assert all(r is results[0] for r in results)
    assert results[0].model_max_length == 512


def test_concurrent_failed_loads_are_not_cached():
    calls = 0
    count_lock = threading.Lock()

    def failing_load(repo_id):
        nonlocal calls
        with count_lock:
            calls += 1
        time.sleep(0.05)
        raise OSError("Hub 503")

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=failing_load):
        results = _run_concurrently(4)
        assert results == [None] * 4
        after_concurrent = calls
        assert _load_hf_tokenizer_for_chunking(_REPO) is None

    # A failure is not cached: the later call loads again.
    assert calls == after_concurrent + 1
