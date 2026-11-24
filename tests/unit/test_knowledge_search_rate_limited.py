"""A rate-limited query embedding answers 503 with Retry-After, not 500.

When the embedding provider keeps answering 429 past the query retry budget,
search used to raise ``litellm.RateLimitError`` out of the route: the client
saw HTTP 500 and the agent's tool saw an opaque failure. Search now raises
``EmbeddingRateLimitedError``, which the route maps to 503 + Retry-After and
the in-process knowledge tool returns as a structured ``error``.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import litellm
import openai
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cuga.backend.knowledge.auth import KnowledgeIdentity, require_internal_or_auth
from cuga.backend.knowledge.client import KnowledgeClient
from cuga.backend.knowledge.config import KnowledgeConfig
from cuga.backend.knowledge.engine import (
    EmbeddingRateLimitedError,
    KnowledgeEngine,
    SearchResult,
    _JunkFilterStats,
    _sanitize_collection,
)
from cuga.backend.knowledge.routes import knowledge_router
from cuga.backend.knowledge.session_provider import SessionProvider

pytestmark = pytest.mark.unit


def _response_429(headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(429, headers=headers or {}, request=httpx.Request("POST", "https://x"))


def _litellm_429(headers: dict[str, str] | None = None) -> litellm.RateLimitError:
    return litellm.RateLimitError(
        message="WatsonxException - rate_limit_reached_requests: Rate limit of 8 requests per 1s was reached",
        llm_provider="watsonx",
        model="watsonx/intfloat/multilingual-e5-large",
        response=_response_429(headers),
    )


class _RateLimitedAdapter:
    """A vector store whose query embedding is rate limited."""

    def __init__(self, exc: Exception):
        self._exc = exc

    def search(self, q, k=10):
        raise self._exc

    def search_lexical(self, q, k=10):
        return []


def _engine(monkeypatch, adapter) -> KnowledgeEngine:
    cfg = KnowledgeConfig(
        enabled=True,
        persist_dir=Path(tempfile.mkdtemp(prefix="cuga-ratelimited-")),
        embedding_provider="fastembed",
        search_hybrid_mode="auto",
        search_junk_filter="off",
        rerank_enabled=False,
    )
    eng = KnowledgeEngine(cfg)

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(eng, "_ensure_metadata_ready", _noop)
    monkeypatch.setattr(eng, "_ensure_vector_store_cached", _noop)
    eng._vector_stores[_sanitize_collection("kb")] = adapter
    return eng


# --- engine: the provider's 429 becomes one typed error ---


def test_search_raises_typed_error_with_provider_retry_after(monkeypatch):
    eng = _engine(monkeypatch, _RateLimitedAdapter(_litellm_429({"retry-after": "3"})))

    with pytest.raises(EmbeddingRateLimitedError) as info:
        asyncio.run(eng.search_with_stats("kb", "q", limit=5, scope="agent"))

    assert info.value.retry_after_s == 3
    assert str(info.value) == "embedding service is rate limited, retry in 3 s"


def test_openai_rate_limit_without_retry_after_gets_default(monkeypatch):
    """The openai/openrouter embedders raise openai.RateLimitError after their own retries."""
    exc = openai.RateLimitError("Rate limit reached", response=_response_429(), body=None)
    eng = _engine(monkeypatch, _RateLimitedAdapter(exc))

    with pytest.raises(EmbeddingRateLimitedError) as info:
        asyncio.run(eng.search_with_stats("kb", "q", limit=5, scope="agent"))

    assert info.value.retry_after_s == 1


def test_fractional_retry_after_rounds_up():
    assert EmbeddingRateLimitedError(0.2).retry_after_s == 1
    assert EmbeddingRateLimitedError(2.1).retry_after_s == 3


def test_other_embedding_errors_are_not_reported_as_rate_limited(monkeypatch):
    eng = _engine(monkeypatch, _RateLimitedAdapter(RuntimeError("model crashed")))

    with pytest.raises(RuntimeError, match="model crashed"):
        asyncio.run(eng.search_with_stats("kb", "q", limit=5, scope="agent"))


def _multi(eng, outcomes: dict[str, object]):
    async def _impl(*, collection, query, limit, score_threshold, scope=""):
        outcome = outcomes[collection]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, _JunkFilterStats(candidates=len(outcome))

    eng.search_with_stats = _impl
    return asyncio.run(
        eng.search_multi(scoped_collections=[("agent", "kb_agent"), ("session", "kb_sess")], query="q")
    )


def test_search_multi_raises_when_every_scope_is_rate_limited(monkeypatch):
    """An empty 200 with ``partial`` set would tell the agent there is nothing to find."""
    eng = _engine(monkeypatch, _RateLimitedAdapter(RuntimeError("unused")))
    outcomes = {"kb_agent": EmbeddingRateLimitedError(2), "kb_sess": EmbeddingRateLimitedError(5)}

    with pytest.raises(EmbeddingRateLimitedError):
        _multi(eng, outcomes)


def test_search_multi_keeps_partial_results_when_one_scope_is_rate_limited(monkeypatch):
    eng = _engine(monkeypatch, _RateLimitedAdapter(RuntimeError("unused")))
    hit = SearchResult(text="s", filename="s.pdf", page=1, score=0.8, scope="session")
    outcomes = {"kb_agent": EmbeddingRateLimitedError(2), "kb_sess": [hit]}

    results, stats = _multi(eng, outcomes)

    assert [r.text for r in results] == ["s"]
    assert stats.failed_scopes == ["agent"]


# --- route: 503 + Retry-After instead of 500 ---


def _route_app(*, search_with_stats=None, search_multi=None) -> FastAPI:
    eng = SimpleNamespace(
        _config=SimpleNamespace(
            enabled=True,
            agent_level_enabled=True,
            session_level_enabled=True,
            default_limit=10,
            default_score_threshold=0.0,
            search_junk_filter="dry_run",
        ),
        search_with_stats=AsyncMock(side_effect=search_with_stats),
        search_multi=AsyncMock(side_effect=search_multi),
    )
    app = FastAPI()
    app.include_router(knowledge_router)
    app.state.app_state = SimpleNamespace(
        knowledge_engine=eng,
        knowledge_provider=SessionProvider(),
        knowledge_config_hash="hash",
    )
    app.dependency_overrides[require_internal_or_auth] = lambda: KnowledgeIdentity(
        user_id="u",
        tenant_id="t",
        agent_id="agent-x",
        thread_id="thread-aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa",
        auth_mode="internal",
        roles=None,
    )
    return app


def test_single_scope_search_answers_503_with_retry_after():
    app = _route_app(search_with_stats=EmbeddingRateLimitedError(3))

    resp = TestClient(app).post("/api/knowledge/search", json={"query": "q", "scope": "agent"})

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "3"
    assert resp.json() == {"detail": "embedding service is rate limited, retry in 3 s"}


def test_all_scope_search_answers_503_with_retry_after():
    app = _route_app(search_multi=EmbeddingRateLimitedError(None))

    resp = TestClient(app).post("/api/knowledge/search", json={"query": "q", "scope": "all"})

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "1"
    assert resp.json() == {"detail": "embedding service is rate limited, retry in 1 s"}


# --- in-process agent tool: a structured error, as over MCP ---


@pytest.mark.asyncio
async def test_in_process_search_tool_returns_error_instead_of_raising():
    engine = SimpleNamespace(
        _config=KnowledgeConfig(enabled=True, agent_level_enabled=True, session_level_enabled=True),
        get_settings=Mock(return_value={}),
    )
    client = KnowledgeClient(engine)
    client.search_envelope = AsyncMock(side_effect=EmbeddingRateLimitedError(4))
    tool = next(
        t for t in client.get_langchain_tools(thread_id="t1") if t.name == "knowledge_search_knowledge"
    )

    result = await tool.coroutine(query="q", scope="agent")

    assert result == {
        "scope": "agent",
        "results": [],
        "error": "embedding service is rate limited, retry in 4 s",
    }
