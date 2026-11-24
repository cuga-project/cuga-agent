"""Rate-limited LiteLLM embedding requests are retried with bounded backoff.

watsonx.ai allows 8 requests per second per instance and answers HTTP 429
above it. One 429 used to fail a whole ingest file, or turn a search into an
HTTP 500. These tests mock ``litellm.embedding`` and replace the engine
module's clock, so nothing sleeps for real and nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time as real_time
from unittest.mock import MagicMock, patch

import httpx
import litellm
import pytest

from cuga.backend.knowledge import engine
from cuga.backend.knowledge.engine import _LiteLLMEmbeddings

pytestmark = pytest.mark.unit

_MODEL = "watsonx/ibm/slate-125m-english-rtrvr"


def _mock_response(vectors):
    """Build an OpenAI-shaped EmbeddingResponse from a list of vectors."""
    resp = MagicMock()
    resp.data = [{"embedding": v, "index": i} for i, v in enumerate(vectors)]
    return resp


def _rate_limit_error(headers: dict[str, str] | None = None) -> litellm.RateLimitError:
    return litellm.RateLimitError(
        message="WatsonxException - rate_limit_reached_requests: Rate limit of 8 requests per 1s was reached",
        llm_provider="watsonx",
        model=_MODEL,
        response=httpx.Response(429, headers=headers or {}, request=httpx.Request("POST", "https://x")),
    )


class _FakeTime:
    """Stands in for the engine module's ``time``: sleeping only moves the clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def async_sleep(self, seconds: float) -> None:
        self.sleep(seconds)

    def __getattr__(self, name):
        return getattr(real_time, name)


@pytest.fixture
def fake_time(monkeypatch):
    fake = _FakeTime()
    monkeypatch.setattr(engine, "time", fake)
    monkeypatch.setattr(asyncio, "sleep", fake.async_sleep)
    return fake


def _emb() -> _LiteLLMEmbeddings:
    return _LiteLLMEmbeddings(model=_MODEL, api_key="k")


def test_embed_documents_retries_rate_limit_then_succeeds(fake_time):
    side_effect = [_rate_limit_error(), _rate_limit_error(), _mock_response([[0.1, 0.2], [0.3, 0.4]])]
    with patch("litellm.embedding", side_effect=side_effect) as m:
        vecs = _emb().embed_documents(["a", "b"])
    assert vecs == [[0.1, 0.2], [0.3, 0.4]]
    assert m.call_count == 3
    assert len(fake_time.sleeps) == 2
    first = engine._RATE_LIMIT_FIRST_DELAY_S
    assert all(first / 2 <= s <= first * 2 for s in fake_time.sleeps)


def test_embed_query_retries_rate_limit_then_succeeds(fake_time):
    # The search path: one 429 on the query embedding must not become an HTTP 500.
    with patch("litellm.embedding", side_effect=[_rate_limit_error(), _mock_response([[0.7, 0.8]])]) as m:
        vec = _emb().embed_query("q")
    assert vec == [0.7, 0.8]
    assert m.call_count == 2
    assert len(fake_time.sleeps) == 1


def test_retry_after_header_is_honoured(fake_time):
    side_effect = [_rate_limit_error({"retry-after": "2"}), _mock_response([[0.1]])]
    with patch("litellm.embedding", side_effect=side_effect):
        assert _emb().embed_query("q") == [0.1]
    assert fake_time.sleeps[0] >= 2.0


def test_embed_query_gives_up_within_query_budget(fake_time):
    with patch("litellm.embedding", side_effect=_rate_limit_error()) as m:
        with pytest.raises(litellm.RateLimitError):
            _emb().embed_query("q")
    assert m.call_count >= 2
    assert sum(fake_time.sleeps) <= engine._RATE_LIMIT_QUERY_BUDGET_S


def test_embed_documents_waits_longer_than_query_but_bounded(fake_time):
    with patch("litellm.embedding", side_effect=_rate_limit_error()):
        with pytest.raises(litellm.RateLimitError):
            _emb().embed_documents(["a", "b"])
    total = sum(fake_time.sleeps)
    assert engine._RATE_LIMIT_QUERY_BUDGET_S < total <= engine._RATE_LIMIT_BATCH_BUDGET_S
    assert max(fake_time.sleeps) <= engine._RATE_LIMIT_MAX_DELAY_S


def test_aembed_documents_retries_rate_limit(fake_time):
    # The concurrent ingest path: adapter.add_documents awaits aembed_documents
    # for each batch, which runs embed_documents in an executor thread.
    side_effect = [_rate_limit_error(), _mock_response([[0.1], [0.2], [0.3]])]
    with patch("litellm.embedding", side_effect=side_effect) as m:
        vecs = asyncio.run(_emb().aembed_documents(["a", "b", "c"]))
    assert vecs == [[0.1], [0.2], [0.3]]
    assert m.call_count == 2


def test_non_rate_limit_error_is_not_retried(fake_time):
    # Scope guard (passes before and after the change): only 429s are retried.
    err = litellm.AuthenticationError(message="bad key", llm_provider="watsonx", model=_MODEL)
    with patch("litellm.embedding", side_effect=err) as m:
        with pytest.raises(litellm.AuthenticationError):
            _emb().embed_documents(["a"])
    assert m.call_count == 1
    assert fake_time.sleeps == []


def test_non_finite_retry_after_is_ignored(fake_time):
    # A gateway sending "Retry-After: nan" must not turn the 429 into a ValueError from sleep().
    side_effect = [_rate_limit_error({"retry-after": "nan"}), _mock_response([[0.1]])]
    with patch("litellm.embedding", side_effect=side_effect):
        assert _emb().embed_query("q") == [0.1]
    assert fake_time.sleeps and all(math.isfinite(s) for s in fake_time.sleeps)


def test_query_backoff_fails_fast_when_every_backoff_slot_is_taken(fake_time, monkeypatch):
    # A search embeds its query inside the shared default executor; a search sleeping on a
    # 429 holds a slot that every other to_thread call needs. Only a few may sleep at once.
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(engine, "_RATE_LIMIT_QUERY_BACKOFF_SLOTS", slots, raising=False)
    slots.acquire()
    with patch("litellm.embedding", side_effect=[_rate_limit_error(), _mock_response([[0.1]])]) as m:
        with pytest.raises(litellm.RateLimitError):
            _emb().embed_query("q")
    assert m.call_count == 1
    assert fake_time.sleeps == []

    # Ingest batches are not limited by the search slots.
    with patch("litellm.embedding", side_effect=[_rate_limit_error(), _mock_response([[0.2]])]):
        assert _emb().embed_documents(["a"]) == [[0.2]]

    # A free slot lets the search back off, and the slot is given back afterwards.
    slots.release()
    for _ in range(2):
        with patch("litellm.embedding", side_effect=[_rate_limit_error(), _mock_response([[0.3]])]):
            assert _emb().embed_query("q") == [0.3]
    assert slots.acquire(blocking=False)


def test_failed_ingest_batch_stops_sibling_retries(monkeypatch):
    # The adapter embeds an ingest file as asyncio.run(gather(aembed_documents(...) ...)).
    # Once one batch fails, the rate-limited siblings must stop retrying, not keep calling the
    # provider until their own budgets run out. Real clock, scaled-down budget.
    monkeypatch.setattr(engine, "_RATE_LIMIT_FIRST_DELAY_S", 0.05)
    monkeypatch.setattr(engine, "_RATE_LIMIT_BATCH_BUDGET_S", 3.0)
    lock = threading.Lock()
    failed_at: list[float] = []
    calls_after_failure = [0]

    def fake_embedding(**kwargs):
        with lock:
            if failed_at:
                calls_after_failure[0] += 1
            if kwargs["input"] == ["bad"]:
                failed_at.append(real_time.monotonic())
                raise litellm.BadRequestError(message="input too long", model=_MODEL, llm_provider="watsonx")
        real_time.sleep(0.01)
        raise _rate_limit_error()

    emb = _emb()

    async def embed_all():
        await asyncio.gather(*(emb.aembed_documents([t]) for t in ("ok1", "ok2", "bad", "ok3")))

    with patch("litellm.embedding", side_effect=fake_embedding):
        with pytest.raises(litellm.BadRequestError):
            asyncio.run(embed_all())
    assert real_time.monotonic() - failed_at[0] < 1.0
    assert calls_after_failure[0] <= 3
