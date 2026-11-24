"""The chunking tokenizer is loaded once, even when several files start ingesting together.

Each ingest thread builds its own chunker, which loads the embedding model's tokenizer. lru_cache
alone does not stop concurrent first calls, so 8 files starting at once loaded 8 copies (about
400 MB each for multilingual-e5-large).
"""

from __future__ import annotations

import threading
import time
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
    def slow_load(repo_id):
        # Long enough that every thread misses the cache while the first load runs.
        time.sleep(0.3)
        return object()

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=slow_load) as load:
        results = _run_concurrently(8)

    assert load.call_count == 1
    assert results[0] is not None and all(r is results[0] for r in results)


def test_concurrent_failed_loads_share_one_attempt_and_are_not_cached():
    """Callers that arrive while a load is failing share that failure instead of each retrying in
    turn. A Hub lookup that times out (~10 s) would otherwise cost one timeout per waiting ingest.
    The failure is still not cached: a later call loads again."""

    def failing_load(repo_id):
        # Long enough that every thread arrives while the first load is still running.
        time.sleep(0.3)
        raise OSError("Hub 503")

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=failing_load) as load:
        results = _run_concurrently(6)
        assert results == [None] * 6
        assert load.call_count == 1
        assert _load_hf_tokenizer_for_chunking(_REPO) is None
        assert load.call_count == 2


def test_cache_hit_does_not_wait_for_another_repos_load():
    """A collection pinned to another model, or a model switch during ingest, loads a second
    tokenizer. A slow download of it must not stall chunker builds for the tokenizer already
    cached."""
    other_started = threading.Event()
    release_other = threading.Event()

    def load(repo_id):
        if repo_id == "other/model":
            other_started.set()
            release_other.wait(timeout=30)
        return object()

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=load):
        cached = _load_hf_tokenizer_for_chunking(_REPO)
        other = threading.Thread(target=_load_hf_tokenizer_for_chunking, args=("other/model",))
        other.start()
        try:
            assert other_started.wait(timeout=10)
            hit: list = []
            caller = threading.Thread(target=lambda: hit.append(_load_hf_tokenizer_for_chunking(_REPO)))
            caller.start()
            caller.join(timeout=2)
            assert not caller.is_alive(), "cache hit waited for another repo's load"
            assert hit == [cached]
        finally:
            release_other.set()
            other.join(timeout=30)


def test_local_only_load_in_flight_does_not_answer_a_hub_caller():
    """A self-hosted model reads its tokenizer from HF_HOME only, while another path may fetch the
    same repo from the Hub. A local-only miss still in flight must not hand its failure to a caller
    that may use the Hub."""
    local_started = threading.Event()
    release_local = threading.Event()

    def load(repo_id, local_files_only=False):
        if local_files_only:
            local_started.set()
            release_local.wait(timeout=30)
            raise OSError("not in HF_HOME")
        return object()

    with patch("transformers.AutoTokenizer.from_pretrained", side_effect=load) as m:
        local = threading.Thread(target=_load_hf_tokenizer_for_chunking, args=(_REPO, True))
        local.start()
        try:
            assert local_started.wait(timeout=10)
            hub: list = []
            caller = threading.Thread(target=lambda: hub.append(_load_hf_tokenizer_for_chunking(_REPO)))
            caller.start()
            caller.join(timeout=5)
            assert not caller.is_alive(), "Hub caller waited for the local-only load"
        finally:
            release_local.set()
            local.join(timeout=30)
        assert hub[0] is not None
        assert m.call_count == 2
