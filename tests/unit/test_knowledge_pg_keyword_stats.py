"""The Postgres keyword leg keeps its collection statistics (chunk count, average length, word
frequencies) in a short-lived cache, so a search no longer counts every chunk in its scope.

These tests cover the cache and the decisions made from it, without a database; the same
behaviour against Postgres is in tests/integration/test_knowledge_keyword_gaps.py.
"""

from __future__ import annotations

import asyncio
import math
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cuga.backend.knowledge.storage.adapter import (
    StorageBackedKnowledgeVectorStore,
    _PgKeywordStats,
    _pg_scoring_groups,
)

pytestmark = pytest.mark.unit

SCOPE_A = ("tenant_a", "inst")
SCOPE_B = ("tenant_b", "inst")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _cache(ttl: float = 60.0) -> tuple[_PgKeywordStats, _Clock]:
    clock = _Clock()
    return _PgKeywordStats(ttl_s=ttl, clock=clock), clock


def _put(cache: _PgKeywordStats, scope=SCOPE_A, n: float = 100.0, avgdl: float = 10.0):
    return cache.put(scope, n, avgdl, cache.generation)


# --- the cache ---------------------------------------------------------------------------


def test_stats_are_served_until_the_ttl_ends():
    cache, clock = _cache(ttl=60.0)
    assert cache.get(SCOPE_A) is None

    stats = _put(cache)
    clock.now += 59.9
    assert cache.get(SCOPE_A) is stats

    clock.now += 0.2
    assert cache.get(SCOPE_A) is None  # expired: the next search counts again


def test_group_frequencies_expire_with_their_stats():
    cache, clock = _cache(ttl=60.0)
    stats = _put(cache)
    cache.remember_df(stats, {"'kw'": 7.0})
    assert cache.get(SCOPE_A).df == {"'kw'": 7.0}

    clock.now += 61
    _put(cache)
    assert cache.get(SCOPE_A).df == {}


def test_invalidating_one_scope_keeps_the_others():
    cache, _ = _cache()
    a, b = _put(cache, SCOPE_A), _put(cache, SCOPE_B)

    cache.invalidate(SCOPE_A)

    assert cache.get(SCOPE_A) is None
    assert cache.get(SCOPE_B) is b
    assert a is not b


def test_invalidating_without_a_scope_clears_every_scope():
    cache, _ = _cache()
    _put(cache, SCOPE_A)
    _put(cache, SCOPE_B)

    cache.invalidate()

    assert cache.get(SCOPE_A) is None and cache.get(SCOPE_B) is None


def test_stats_counted_before_a_write_are_not_kept_after_it():
    """A search that started counting, then an upload that finished: its counts are stale, so
    they serve that one search and are not stored."""
    cache, _ = _cache()
    generation = cache.generation  # the search starts counting

    cache.invalidate(SCOPE_A)  # an upload ends

    stats = cache.put(SCOPE_A, 100.0, 10.0, generation)  # the search finishes counting
    assert stats.n == 100.0  # it still gets its numbers
    assert cache.get(SCOPE_A) is None  # but the next search counts again


def test_remembered_frequencies_are_bounded():
    cache, _ = _cache()
    stats = _put(cache)

    for i in range(0, 20_000, 1000):
        cache.remember_df(stats, {f"'w{j}'": 1.0 for j in range(i, i + 1000)})

    assert 0 < len(stats.df) <= 4096
    assert stats.df.get("'w19999'") == 1.0  # the newest are kept


def test_the_oldest_scope_is_dropped_when_there_are_too_many():
    cache, _ = _cache()
    for i in range(300):
        _put(cache, (f"tenant_{i}", "inst"))

    kept = [i for i in range(300) if cache.get((f"tenant_{i}", "inst")) is not None]
    assert len(kept) == 256
    assert kept[-1] == 299 and kept[0] == 300 - 256


def test_the_cache_is_safe_to_use_from_worker_threads():
    cache, _ = _cache()
    errors: list[BaseException] = []

    def work(worker: int) -> None:
        try:
            for i in range(400):
                scope = (f"t{(worker + i) % 3}", "inst")
                stats = cache.get(scope) or cache.put(scope, float(i), 5.0, cache.generation)
                cache.remember_df(stats, {f"'w{i % 50}'": float(i)})
                if i % 40 == 0:
                    cache.invalidate(scope if i % 80 else None)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(w,)) for w in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors


# --- which groups are scored --------------------------------------------------------------


def _idf(n: float, df: float) -> float:
    return math.log((n - df + 0.5) / (df + 0.5))


def test_groups_in_half_the_chunks_or_more_are_left_out_when_another_group_is_rarer():
    queries = ["'rare'", "'common'", "'edge'", "'mid'"]

    scoring = _pg_scoring_groups(queries, [10.0, 900.0, 500.0, 499.0], 1000.0)

    # df 500 of 1000 is where the idf reaches zero (the floor); 499 is just above it
    assert [q for q, _ in scoring] == ["'rare'", "'mid'"]
    assert scoring[0][1] == pytest.approx(_idf(1000, 10))
    assert scoring[1][1] == pytest.approx(_idf(1000, 499))


def test_a_word_in_no_chunk_still_counts_with_a_high_idf():
    scoring = _pg_scoring_groups(["'ghost'", "'common'"], [0.0, 900.0], 1000.0)

    assert scoring == [("'ghost'", pytest.approx(_idf(1000, 0)))]


def test_a_query_of_only_common_words_scores_all_of_them_at_the_floor():
    """Main's behaviour: every group is a candidate, with idf 1e-6, so the search still returns
    chunks, ranked by how often and how densely they hold the words."""
    scoring = _pg_scoring_groups(["'the'", "'of'"], [900.0, 500.0], 1000.0)

    assert scoring == [("'the'", 1e-6), ("'of'", 1e-6)]


def test_an_empty_scope_scores_every_group():
    assert _pg_scoring_groups(["'a'"], [0.0], 0.0) == [("'a'", 1e-6)]


def test_a_frequency_above_the_cached_count_does_not_break_the_idf():
    """The frequencies are counted live and the count may be a minute old, so a word can be in more
    chunks than the cache says exist; that is a floored word, not a math error."""
    scoring = _pg_scoring_groups(["'grown'", "'ghost'"], [150.0, 3.0], 100.0)

    assert [q for q, _ in scoring] == ["'ghost'"]
    assert scoring[0][1] == pytest.approx(_idf(100, 3))
    assert _pg_scoring_groups(["'grown'"], [150.0], 100.0) == [("'grown'", 1e-6)]


# --- the search uses the cache ------------------------------------------------------------


class _FakeConn:
    """Answers the statements the keyword search issues, and records them."""

    def __init__(self, n: float, avgdl: float, dfs: dict[str, float]) -> None:
        self.n, self.avgdl, self.dfs = n, avgdl, dfs
        self.calls: list[SimpleNamespace] = []

    def _record(self, kind: str, sql: str, args, timeout) -> None:
        self.calls.append(SimpleNamespace(kind=kind, sql=sql, args=args, timeout=timeout))

    async def fetchval(self, sql: str, *args, timeout=None):
        self._record("stats", sql, args, timeout)
        return self.avgdl if "avg(" in sql else self.n

    async def fetch(self, sql: str, *args, timeout=None):
        if "AS df" in sql:
            self._record("df", sql, args, timeout)
            return [{"q": q, "df": self.dfs[q]} for q in args[0]]
        self._record("search", sql, args, timeout)
        return []

    def count(self, kind: str) -> int:
        return sum(c.kind == kind for c in self.calls)

    def last(self, kind: str) -> SimpleNamespace:
        return [c for c in self.calls if c.kind == kind][-1]


def _adapter(monkeypatch, conn: _FakeConn) -> StorageBackedKnowledgeVectorStore:
    adapter = StorageBackedKnowledgeVectorStore(
        "kb_stats",
        object(),
        postgres_url="postgresql://u@h/db",  # type: ignore[arg-type]
    )
    monkeypatch.setattr(adapter, "_pg_ensure_terms", AsyncMock(return_value=True))
    monkeypatch.setattr(adapter, "_pg_keyword_run", lambda work: asyncio.run(work(conn)))
    return adapter


def _as_tenant(monkeypatch, tenant: str) -> None:
    monkeypatch.setattr("cuga.backend.knowledge.storage.adapter.get_tenant_id", lambda: tenant)
    monkeypatch.setattr("cuga.backend.knowledge.storage.adapter.get_service_instance_id", lambda: "inst")


_DFS = {"'rare'": 10.0, "'other'": 20.0, "'common'": 900.0, "'the'": 950.0}


def test_searches_count_the_scope_once_and_each_word_once(monkeypatch):
    conn = _FakeConn(n=1000.0, avgdl=40.0, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)
    _as_tenant(monkeypatch, "tenant_a")

    adapter._pg_search_lexical([["rare"], ["common"]], 10)
    assert (conn.count("stats"), conn.count("df"), conn.count("search")) == (2, 1, 1)
    assert conn.last("df").args[0] == ["'rare'", "'common'"]

    adapter._pg_search_lexical([["other"], ["common"]], 10)  # "common" is known
    assert (conn.count("stats"), conn.count("df"), conn.count("search")) == (2, 2, 2)
    assert conn.last("df").args[0] == ["'other'"]

    adapter._pg_search_lexical([["rare"], ["other"]], 10)  # both known: only the search runs
    assert (conn.count("stats"), conn.count("df"), conn.count("search")) == (2, 2, 3)


def test_a_write_makes_the_next_search_count_again(monkeypatch):
    conn = _FakeConn(n=1000.0, avgdl=40.0, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)
    _as_tenant(monkeypatch, "tenant_a")
    adapter._pg_search_lexical([["rare"]], 10)

    adapter._pg_stats.invalidate(SCOPE_A)
    adapter._pg_search_lexical([["rare"]], 10)

    assert (conn.count("stats"), conn.count("df")) == (4, 2)


def test_each_scope_is_counted_on_its_own(monkeypatch):
    conn = _FakeConn(n=1000.0, avgdl=40.0, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)

    for tenant in ("tenant_a", "tenant_b", "tenant_a", "tenant_b"):
        _as_tenant(monkeypatch, tenant)
        adapter._pg_search_lexical([["rare"]], 10)

    stats_scopes = [c.args for c in conn.calls if c.kind == "stats"]
    assert stats_scopes == [SCOPE_A, SCOPE_A, SCOPE_B, SCOPE_B]  # count and average, once per scope
    assert conn.count("df") == 2


def test_the_search_scores_with_the_cached_statistics(monkeypatch):
    conn = _FakeConn(n=1000.0, avgdl=37.5, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)
    _as_tenant(monkeypatch, "tenant_a")

    adapter._pg_search_lexical([["rare"], ["other"]], 7)

    queries, idfs, tenant, instance, avgdl, k, candidates = conn.last("search").args
    assert queries == ["'rare'", "'other'"]
    assert idfs == pytest.approx([_idf(1000, 10), _idf(1000, 20)])
    assert (tenant, instance, avgdl, k) == ("tenant_a", "inst", 37.5, 7)
    assert candidates == "('rare') | ('other')"


def test_words_in_half_the_chunks_are_not_candidates_when_a_rarer_word_is_present(monkeypatch):
    conn = _FakeConn(n=1000.0, avgdl=40.0, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)
    _as_tenant(monkeypatch, "tenant_a")

    adapter._pg_search_lexical([["the"], ["rare"], ["common"]], 10)

    queries, _idfs, *_rest, candidates = conn.last("search").args
    assert queries == ["'rare'"]
    assert candidates == "('rare')"


def test_a_query_of_only_common_words_still_searches_them_all(monkeypatch):
    conn = _FakeConn(n=1000.0, avgdl=40.0, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)
    _as_tenant(monkeypatch, "tenant_a")

    adapter._pg_search_lexical([["the"], ["common"]], 10)

    queries, idfs, *_rest, candidates = conn.last("search").args
    assert queries == ["'the'", "'common'"]
    assert idfs == [1e-6, 1e-6]
    assert candidates == "('the') | ('common')"


def test_the_whole_keyword_call_runs_within_the_engine_budget(monkeypatch):
    """One time limit for the statistics queries and the search together, not one per statement:
    the engine gives up on the call after the budget, and Postgres should too."""
    from cuga.backend.knowledge.engine import _KEYWORD_LEG_BUDGET_S

    conn = _FakeConn(n=1000.0, avgdl=40.0, dfs=_DFS)
    adapter = _adapter(monkeypatch, conn)
    _as_tenant(monkeypatch, "tenant_a")

    adapter._pg_search_lexical([["rare"], ["common"]], 10)

    limits = [c.timeout for c in conn.calls]
    assert len(limits) == 4 and all(t is not None and 0 < t <= _KEYWORD_LEG_BUDGET_S for t in limits)
    assert limits == sorted(limits, reverse=True)  # each statement has what the earlier ones left
    assert limits[0] > _KEYWORD_LEG_BUDGET_S - 1
