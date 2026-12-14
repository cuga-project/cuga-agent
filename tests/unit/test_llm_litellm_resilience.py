"""Unit tests for LiteLLM retry policy, error classification, backoff, and timeout (#1226)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import HumanMessage

from cuga.backend.llm.models import LLMManager, _get_reasoning_chat_litellm
from cuga.backend.llm.resilience import (
    DEFAULT_RESILIENCE_BASE_BACKOFF_S,
    DEFAULT_RESILIENCE_DEADLINE_S,
    DEFAULT_RESILIENCE_MAX_BACKOFF_S,
    ErrorDisposition,
    ResilienceConfig,
    classify_llm_error,
    compute_backoff_delay,
    execute_with_retry_async,
    execute_with_retry_sync,
    is_gateway_db_outage_401,
    is_retryable_llm_error,
    load_resilience_config,
    parse_retry_after,
)
from cuga.config import settings


class _FakeHTTPError(Exception):
    def __init__(
        self,
        message: str = "error",
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body: object = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})
        self.body = body


class AuthenticationError(_FakeHTTPError):
    pass


class BadRequestError(_FakeHTTPError):
    pass


class RateLimitError(_FakeHTTPError):
    pass


class ServiceUnavailableError(_FakeHTTPError):
    pass


class APIConnectionError(_FakeHTTPError):
    pass


class APIError(_FakeHTTPError):
    pass


class ContextWindowExceededError(_FakeHTTPError):
    pass


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.unit
class TestErrorClassification:
    @pytest.mark.parametrize(
        "exc",
        [
            BadRequestError("invalid parameter", status_code=400),
            AuthenticationError("Invalid API key provided", status_code=401),
            _FakeHTTPError("forbidden", status_code=403),
            _FakeHTTPError("not found", status_code=404),
            _FakeHTTPError("unprocessable", status_code=422),
            ContextWindowExceededError("context length exceeded", status_code=400),
            ValueError("programming error"),
        ],
    )
    def test_fatal_errors_are_not_retried(self, exc: Exception) -> None:
        assert classify_llm_error(exc) is ErrorDisposition.FATAL
        assert not is_retryable_llm_error(exc)

    @pytest.mark.parametrize(
        "exc",
        [
            RateLimitError("rate limit exceeded", status_code=429),
            _FakeHTTPError("request timeout", status_code=408),
            ServiceUnavailableError("bad gateway", status_code=502),
            ServiceUnavailableError("service unavailable", status_code=503),
            _FakeHTTPError("internal server error", status_code=500),
            _FakeHTTPError("gateway timeout", status_code=504),
            APIConnectionError("connection reset"),
            APIError("upstream stream broke"),
            TimeoutError("timed out"),
            asyncio.TimeoutError(),
            ConnectionResetError("peer reset"),
        ],
    )
    def test_retryable_errors_are_retried(self, exc: Exception) -> None:
        assert classify_llm_error(exc) is ErrorDisposition.RETRYABLE
        assert is_retryable_llm_error(exc)

    @pytest.mark.parametrize(
        "message",
        [
            "PrismaClientKnownRequestError: Can't reach database server at db:5432",
            "Timed out fetching a new connection from the connection pool",
            "AuthenticationError: database connection timeout while verifying virtual key",
            "db_error: too many clients already",
            "PostgreSQL error: database is starting up",
        ],
    )
    def test_gateway_db_outage_401_is_retryable(self, message: str) -> None:
        """Issue #793: LiteLLM gateway DB outages reported as HTTP 401 must be retryable."""
        exc = AuthenticationError(message, status_code=401)
        assert is_gateway_db_outage_401(exc) is True
        assert classify_llm_error(exc) is ErrorDisposition.RETRYABLE

    def test_plain_401_remains_fatal(self) -> None:
        exc = AuthenticationError("Incorrect API key provided: sk-***", status_code=401)
        assert is_gateway_db_outage_401(exc) is False
        assert classify_llm_error(exc) is ErrorDisposition.FATAL


@pytest.mark.unit
class TestRetryAfterAndBackoff:
    def test_parse_retry_after_seconds(self) -> None:
        exc = RateLimitError("429", status_code=429, headers={"Retry-After": "7.5"})
        assert parse_retry_after(exc) == pytest.approx(7.5)

    def test_parse_retry_after_case_insensitive(self) -> None:
        exc = RateLimitError("429", status_code=429, headers={"retry-after": "3"})
        assert parse_retry_after(exc) == pytest.approx(3.0)

    def test_parse_retry_after_http_date(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        target = now + timedelta(seconds=12)
        exc = RateLimitError(
            "429", status_code=429, headers={"Retry-After": format_datetime(target, usegmt=True)}
        )
        assert parse_retry_after(exc, now=now) == pytest.approx(12.0, abs=1.0)

    def test_parse_retry_after_invalid_returns_none(self) -> None:
        exc = RateLimitError("429", status_code=429, headers={"Retry-After": "not-a-date"})
        assert parse_retry_after(exc) is None

    def test_exponential_backoff_with_jitter_and_cap(self) -> None:
        cfg = ResilienceConfig(deadline_s=120, max_backoff_s=10, base_backoff_s=2)
        # Deterministic midpoint RNG
        mid = lambda lo, hi: (lo + hi) / 2.0  # noqa: E731
        assert compute_backoff_delay(0, cfg, rng=mid) == pytest.approx(1.5)  # [1, 2]
        assert compute_backoff_delay(1, cfg, rng=mid) == pytest.approx(3.0)  # [2, 4]
        assert compute_backoff_delay(2, cfg, rng=mid) == pytest.approx(6.0)  # [4, 8]
        assert compute_backoff_delay(3, cfg, rng=mid) == pytest.approx(7.5)  # capped at 10 -> [5, 10]

    def test_retry_after_honored_and_capped_at_max_backoff(self) -> None:
        cfg = ResilienceConfig(deadline_s=120, max_backoff_s=30, base_backoff_s=2)
        assert compute_backoff_delay(0, cfg, retry_after_s=12.0) == pytest.approx(12.0)
        assert compute_backoff_delay(0, cfg, retry_after_s=60.0) == pytest.approx(30.0)


@pytest.mark.unit
class TestSyncAndAsyncRetryExecutors:
    def test_sync_retries_transient_then_succeeds(self) -> None:
        clock = _FakeClock()
        sleeps: list[float] = []

        def sleep_fn(d: float) -> None:
            sleeps.append(d)
            clock.advance(d)

        calls = 0

        def fn(**_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RateLimitError("429", status_code=429, headers={"Retry-After": "4"})
            if calls == 2:
                raise AuthenticationError("Can't reach database server", status_code=401)
            return "ok"

        cfg = ResilienceConfig(deadline_s=60, max_backoff_s=30, base_backoff_s=2)
        result = execute_with_retry_sync(
            fn,
            config=cfg,
            kwargs={"timeout": 30},
            clock=clock,
            sleep_fn=sleep_fn,
            rng=lambda _lo, hi: hi,
        )
        assert result == "ok"
        assert calls == 3
        assert sleeps == [4.0, 4.0]  # attempt 0 -> Retry-After 4s; attempt 1 -> base*2^1 = 4s

    def test_sync_fatal_error_fails_immediately(self) -> None:
        sleeps: list[float] = []
        calls = 0

        def fn(**_kwargs):
            nonlocal calls
            calls += 1
            raise BadRequestError("bad param", status_code=400)

        with pytest.raises(BadRequestError):
            execute_with_retry_sync(
                fn,
                config=ResilienceConfig(deadline_s=60, max_backoff_s=30, base_backoff_s=2),
                kwargs={},
                sleep_fn=sleeps.append,
            )
        assert calls == 1
        assert sleeps == []

    def test_sync_keeps_first_timeout_and_clamps_retries(self) -> None:
        clock = _FakeClock()
        sleeps: list[float] = []
        seen_timeouts: list[float] = []

        def sleep_fn(d: float) -> None:
            sleeps.append(d)
            clock.advance(d)

        def fn(**kwargs):
            seen_timeouts.append(kwargs["timeout"])
            clock.advance(3.0)
            raise ServiceUnavailableError("503", status_code=503)

        cfg = ResilienceConfig(deadline_s=10.0, max_backoff_s=30.0, base_backoff_s=2.0)
        with pytest.raises(ServiceUnavailableError):
            execute_with_retry_sync(
                fn,
                config=cfg,
                kwargs={"timeout": 61.0},
                clock=clock,
                sleep_fn=sleep_fn,
                rng=lambda _lo, hi: hi,
            )
        # Attempt 0: t=0, keeps the configured 61.0, fails at t=3, sleeps 2s -> t=5
        # Attempt 1: t=5, timeout clamped to 5.0, fails at t=8, next delay 4s >= remaining 2s -> abort
        assert seen_timeouts == [61.0, 5.0]
        assert sleeps == [2.0]

    def test_sync_retry_does_not_start_after_backoff_oversleeps(self) -> None:
        clock = _FakeClock()
        fn = MagicMock(side_effect=ServiceUnavailableError("503", status_code=503))

        with pytest.raises(ServiceUnavailableError):
            execute_with_retry_sync(
                fn,
                config=ResilienceConfig(deadline_s=5),
                kwargs={},
                clock=clock,
                sleep_fn=lambda delay: clock.advance(delay + 5),
            )
        fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_retry_does_not_start_after_backoff_oversleeps(self) -> None:
        clock = _FakeClock()
        fn = AsyncMock(side_effect=ServiceUnavailableError("503", status_code=503))

        async def oversleep(delay: float) -> None:
            clock.advance(delay + 5)

        with pytest.raises(ServiceUnavailableError):
            await execute_with_retry_async(
                fn,
                config=ResilienceConfig(deadline_s=5),
                kwargs={},
                clock=clock,
                sleep_fn=oversleep,
            )
        fn.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_async_first_attempt_is_not_cut_by_the_deadline(self) -> None:
        async def completion() -> str:
            await asyncio.sleep(0.05)
            return "done"

        result = await execute_with_retry_async(
            completion, config=ResilienceConfig(deadline_s=0.01), kwargs={}
        )
        assert result == "done"

    @pytest.mark.asyncio
    async def test_async_deadline_cancels_an_in_flight_retry(self) -> None:
        calls = 0
        cancelled = False

        async def completion() -> None:
            nonlocal calls, cancelled
            calls += 1
            if calls == 1:
                raise ServiceUnavailableError("503", status_code=503)
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                cancelled = True
                raise

        cfg = ResilienceConfig(deadline_s=0.2, max_backoff_s=0.01, base_backoff_s=0.01)
        with pytest.raises(TimeoutError):
            await execute_with_retry_async(completion, config=cfg, kwargs={})
        assert calls == 2
        assert cancelled

    @pytest.mark.asyncio
    async def test_async_retries_transient_then_succeeds(self) -> None:
        clock = _FakeClock()
        sleeps: list[float] = []

        async def sleep_fn(d: float) -> None:
            sleeps.append(d)
            clock.advance(d)

        calls = 0

        async def fn(**_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RateLimitError("429", status_code=429, headers={"Retry-After": "5"})
            return "async-ok"

        result = await execute_with_retry_async(
            fn,
            config=ResilienceConfig(deadline_s=60, max_backoff_s=30, base_backoff_s=2),
            kwargs={"timeout": 30},
            clock=clock,
            sleep_fn=sleep_fn,
        )
        assert result == "async-ok"
        assert calls == 2
        assert sleeps == [5.0]

    @pytest.mark.asyncio
    async def test_async_fatal_error_fails_immediately(self) -> None:
        sleeps: list[float] = []

        async def sleep_fn(d: float) -> None:
            sleeps.append(d)

        calls = 0

        async def fn(**_kwargs):
            nonlocal calls
            calls += 1
            raise AuthenticationError("Invalid API key", status_code=401)

        with pytest.raises(AuthenticationError):
            await execute_with_retry_async(
                fn,
                config=ResilienceConfig(deadline_s=60, max_backoff_s=30, base_backoff_s=2),
                kwargs={},
                sleep_fn=sleep_fn,
            )
        assert calls == 1
        assert sleeps == []


@pytest.mark.unit
class TestSettingsAndLiteLLMIntegration:
    def test_default_resilience_settings(self) -> None:
        assert settings.llm.resilience.deadline_s == DEFAULT_RESILIENCE_DEADLINE_S
        assert settings.llm.resilience.max_backoff_s == DEFAULT_RESILIENCE_MAX_BACKOFF_S
        assert settings.llm.resilience.base_backoff_s == DEFAULT_RESILIENCE_BASE_BACKOFF_S
        cfg = load_resilience_config(settings)
        assert cfg == ResilienceConfig(deadline_s=120.0, max_backoff_s=30.0, base_backoff_s=2.0)

    def test_reasoning_chat_litellm_invoke_and_ainvoke_retry(self) -> None:
        cls = _get_reasoning_chat_litellm()
        assert cls is not None

        fake_response = {
            "choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
        model = cls(
            model="gpt-4o-mini",
            request_timeout=45.0,
            max_retries=0,
            resilience_config=ResilienceConfig(deadline_s=120.0, max_backoff_s=1.0, base_backoff_s=0.01),
        )

        # Sync invoke retries once on 503 then succeeds
        sync_mock = MagicMock(side_effect=[ServiceUnavailableError("503", status_code=503), fake_response])
        async_mock = AsyncMock(side_effect=[RateLimitError("429", status_code=429), fake_response])
        fake_client = SimpleNamespace(completion=sync_mock, acompletion=async_mock)
        model.client = fake_client

        with patch("cuga.backend.llm.resilience.time.sleep"):
            sync_res = model.invoke([HumanMessage(content="hi")])
        assert sync_res.content == "hello"
        assert sync_mock.call_count == 2
        assert sync_mock.call_args.kwargs["num_retries"] == 0
        assert sync_mock.call_args.kwargs["timeout"] == 45.0

        with patch("cuga.backend.llm.resilience.asyncio.sleep", new=AsyncMock()):
            async_res = asyncio.run(model.ainvoke([HumanMessage(content="hi")]))
        assert async_res.content == "hello"
        assert async_mock.call_count == 2
        assert async_mock.call_args.kwargs["num_retries"] == 0
        assert async_mock.call_args.kwargs["timeout"] == 45.0

    def test_litellm_receives_configured_http_timeout(self) -> None:
        with patch("cuga.backend.llm.models._get_reasoning_chat_litellm") as mock_factory:
            mock_cls = mock_factory.return_value
            mock_cls.return_value = object()
            with patch("cuga.backend.llm.models.resolve_secret", return_value="test-key"):
                mgr = LLMManager()
                mgr._create_llm_instance(
                    {
                        "platform": "litellm",
                        "model": "gpt-4o-mini",
                        "max_tokens": 256,
                        "temperature": 0.1,
                        "api_key": "test-key",  # pragma: allowlist secret
                        "url": "http://localhost:4000",
                        "timeout": 95,
                    }
                )
        assert mock_cls.call_args.kwargs["request_timeout"] == 95.0
        assert mock_cls.call_args.kwargs["max_retries"] == 0


def _raise_chained(outer: Exception, inner: Exception) -> Exception:
    """Return ``outer`` raised while handling ``inner``, as LiteLLM raises its mapped errors."""
    try:
        try:
            raise inner
        except Exception as cause:
            raise outer from cause
    except Exception as raised:
        return raised


@pytest.mark.unit
class TestRealLiteLLMErrorClassification:
    """Classification of the exception classes LiteLLM actually raises."""

    @pytest.mark.parametrize(
        "body",
        [
            "Authentication Error, Error in connector: Error querying the database: "
            "FATAL: sorry, too many clients already",
            "Authentication Error, Error in connector: Error querying the database: "
            "FATAL: remaining connection slots are reserved for roles with the SUPERUSER attribute",
        ],
    )
    def test_gateway_database_401_bodies_from_issue_793_are_retryable(self, body: str) -> None:
        import litellm

        exc = litellm.AuthenticationError(message=body, llm_provider="openai", model="m")
        assert classify_llm_error(exc) is ErrorDisposition.RETRYABLE

    @pytest.mark.parametrize("body", ["token_not_found_in_db", "Invalid proxy server token passed"])
    def test_bad_key_401_is_fatal(self, body: str) -> None:
        import litellm

        exc = litellm.AuthenticationError(message=body, llm_provider="openai", model="m")
        assert classify_llm_error(exc) is ErrorDisposition.FATAL

    @pytest.mark.parametrize(
        "inner", [TypeError("Object of type object is not JSON serializable"), ValueError("x")]
    )
    def test_litellm_wrapper_for_a_local_error_is_fatal(self, inner: Exception) -> None:
        import litellm

        exc = _raise_chained(
            litellm.InternalServerError(message=str(inner), llm_provider="openai", model="m"), inner
        )
        assert exc.status_code == 500
        assert classify_llm_error(exc) is ErrorDisposition.FATAL

    def test_litellm_catch_all_api_connection_error_for_a_local_error_is_fatal(self) -> None:
        import litellm

        exc = _raise_chained(
            litellm.APIConnectionError(message="boom", llm_provider="", model=""), KeyError("x")
        )
        assert classify_llm_error(exc) is ErrorDisposition.FATAL

    def test_real_server_500_is_retryable(self) -> None:
        import httpx
        import litellm

        request = httpx.Request("POST", "http://gateway.invalid/v1/chat/completions")
        response = httpx.Response(500, request=request)
        inner = httpx.HTTPStatusError("server error", request=request, response=response)
        exc = _raise_chained(
            litellm.InternalServerError(message="boom", llm_provider="openai", model="m"), inner
        )
        assert classify_llm_error(exc) is ErrorDisposition.RETRYABLE

    def test_connection_failure_is_retryable(self) -> None:
        import httpx
        import litellm

        inner = httpx.ConnectError("[Errno 61] Connection refused")
        exc = _raise_chained(
            litellm.InternalServerError(message="refused", llm_provider="openai", model="m"), inner
        )
        assert classify_llm_error(exc) is ErrorDisposition.RETRYABLE

    def test_unreadable_response_body_is_retryable(self) -> None:
        """A response arrived but could not be parsed, so the request did reach the server."""
        import json as json_lib

        import litellm

        try:
            json_lib.loads("<html>bad gateway</html>")
        except json_lib.JSONDecodeError as decode_error:
            inner = decode_error
        exc = _raise_chained(
            litellm.InternalServerError(message="bad body", llm_provider="openai", model="m"), inner
        )
        assert classify_llm_error(exc) is ErrorDisposition.RETRYABLE

    def test_real_litellm_calls_against_a_local_server(self) -> None:
        """A server 500 is retried; a local error is raised at once with no HTTP request."""
        import json as json_lib
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        import litellm

        requests: list[int] = []
        ok_body = {
            "id": "r",
            "object": "chat.completion",
            "created": 1,
            "model": "m",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                requests.append(1)
                code, body = (500, {"error": {"message": "boom"}}) if len(requests) == 1 else (200, ok_body)
                data = json_lib.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        cfg = ResilienceConfig(deadline_s=10.0, max_backoff_s=0.05, base_backoff_s=0.01)
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            call = {
                "model": "m",
                "messages": [{"role": "user", "content": "hi"}],
                "custom_llm_provider": "openai",
                "api_base": base,
                "api_key": "test-key",  # pragma: allowlist secret
                "timeout": 5,
                "num_retries": 0,
                "max_retries": 0,
            }
            response = execute_with_retry_sync(litellm.completion, config=cfg, kwargs=call)
            assert response.choices[0].message.content == "ok"
            assert len(requests) == 2

            attempts = MagicMock(side_effect=litellm.completion)
            bad_tool = {"type": "function", "function": {"name": "f", "parameters": object()}}
            with pytest.raises(litellm.InternalServerError):
                execute_with_retry_sync(attempts, config=cfg, kwargs={**call, "tools": [bad_tool]})
            assert attempts.call_count == 1
            assert len(requests) == 2
            server.shutdown()
