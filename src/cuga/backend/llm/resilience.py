"""Retry policy, error classification, and backoff helpers for LiteLLM calls.

Classifies provider/gateway exceptions into ``FATAL`` (do not retry) and
``RETRYABLE`` (retry with exponential backoff + jitter, honoring ``Retry-After``
and stopping at a total per-call deadline).

Kept free of top-level ``litellm`` / ``langchain_litellm`` imports so importing
this module preserves CUGA's lazy-import cold-start budget.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping, Optional, TypeVar

from loguru import logger

T = TypeVar("T")

DEFAULT_RESILIENCE_DEADLINE_S = 120.0
DEFAULT_RESILIENCE_MAX_BACKOFF_S = 30.0
DEFAULT_RESILIENCE_BASE_BACKOFF_S = 2.0


class ErrorDisposition(str, Enum):
    """Classification of an LLM call failure."""

    RETRYABLE = "retryable"
    FATAL = "fatal"


@dataclass(frozen=True)
class ResilienceConfig:
    """Retry and deadline configuration for a single LiteLLM call."""

    deadline_s: float = DEFAULT_RESILIENCE_DEADLINE_S
    max_backoff_s: float = DEFAULT_RESILIENCE_MAX_BACKOFF_S
    base_backoff_s: float = DEFAULT_RESILIENCE_BASE_BACKOFF_S


# Exception class names (matched against type MRO so we never eagerly import litellm/openai/httpx).
_RETRYABLE_CLASS_NAMES = frozenset(
    {
        "RateLimitError",
        "Timeout",
        "APITimeoutError",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "TimeoutException",
        "APIConnectionError",
        "ConnectError",
        "RemoteProtocolError",
        "ServiceUnavailableError",
        "InternalServerError",
        "BadGatewayError",
        "GatewayTimeoutError",
        "OverloadedError",
    }
)

_FATAL_CLASS_NAMES = frozenset(
    {
        "BadRequestError",
        "PermissionDeniedError",
        "NotFoundError",
        "UnprocessableEntityError",
        "ContextWindowExceededError",
        "ContentPolicyViolationError",
        "InvalidRequestError",
        "BudgetExceededError",
        "AuthenticationError",
    }
)

# HTTP status codes that indicate a transient problem safe to retry.
_RETRYABLE_STATUS_CODES = frozenset({408, 429})

# Classes in an error's cause chain that show the request reached the network: a server
# response (httpx, openai, aiohttp) or a connection, read or write failure. Matched by
# class name, so this module imports none of these libraries.
_NETWORK_EVIDENCE_CLASS_NAMES = frozenset(
    {
        "HTTPStatusError",
        "NetworkError",
        "TimeoutException",
        "RemoteProtocolError",
        "APIStatusError",
        "APITimeoutError",
        "ClientConnectionError",
        "ClientResponseError",
        "ClientPayloadError",
        "ServerTimeoutError",
        # A response arrived but its body could not be read (for example HTTP 200 with non-JSON).
        "JSONDecodeError",
    }
)

# Patterns indicating a LiteLLM gateway's own database/proxy outage reported as HTTP 401 (#793).
_GATEWAY_DB_OUTAGE_401_RE = re.compile(
    r"(?:"
    r"prisma|"
    r"can'?t reach database server|"
    r"database\s+(?:error|unavailable|connection|timeout|outage)|"
    r"db[_\s]+(?:error|connection|unavailable|timeout)|"
    r"timed out fetching a new connection|"
    r"connection pool|"
    r"too many clients|"
    r"error querying the database|"
    r"connection slots are reserved|"
    r"postgres(?:ql)?\s+(?:error|connection|timeout|unavailable)|"
    r"failed to connect to (?:the )?database|"
    r"database is starting up|"
    r"terminating connection due to administrator command"
    r")",
    re.IGNORECASE,
)


def _extract_status_code(exc: BaseException) -> Optional[int]:
    """Extract an integer HTTP status code from an exception, if present."""
    for candidate in (
        getattr(exc, "status_code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
    ):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
        if isinstance(candidate, str) and candidate.isdigit():
            return int(candidate)
    return None


def _mro_names(exc: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


def _error_text(exc: BaseException) -> str:
    parts = [str(exc)]
    body = getattr(exc, "body", None)
    if body is not None:
        parts.append(str(body))
    message = getattr(exc, "message", None)
    if message is not None:
        parts.append(str(message))
    return " ".join(parts)


def is_gateway_db_outage_401(exc: BaseException) -> bool:
    """Return True when an HTTP 401 is caused by a LiteLLM gateway DB outage (#793).

    Some LiteLLM proxy deployments fail key lookup with HTTP 401 when their backing
    database (e.g. Postgres / Prisma pool) is briefly unreachable. Those 401s are
    transient and should be retried instead of aborting the run as bad credentials.
    """
    status_code = _extract_status_code(exc)
    names = _mro_names(exc)
    if status_code != 401 and "AuthenticationError" not in names:
        return False
    return bool(_GATEWAY_DB_OUTAGE_401_RE.search(_error_text(exc)))


def _cause_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: Optional[BaseException] = exc
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _reached_the_network(exc: BaseException) -> bool:
    """Return True when the error shows a server response or a network failure."""
    if getattr(exc, "litellm_response_headers", None):
        return True
    for cause in _cause_chain(exc)[1:]:
        if isinstance(cause, (ConnectionError, TimeoutError)):
            return True
        if _mro_names(cause) & _NETWORK_EVIDENCE_CLASS_NAMES:
            return True
    return False


def _is_litellm_local_error(exc: BaseException, status_code: Optional[int]) -> bool:
    """Return True for LiteLLM's status-500 wrapper around an error raised before any HTTP exchange.

    LiteLLM reports errors it cannot map (a bad tool schema, missing credentials) as
    ``InternalServerError`` or ``APIConnectionError`` with status 500. Retrying them cannot help.
    """
    return status_code == 500 and type(exc).__module__.startswith("litellm") and not _reached_the_network(exc)


def classify_llm_error(exc: BaseException) -> ErrorDisposition:
    """Classify an LLM call exception as ``RETRYABLE`` or ``FATAL``."""
    # Check gateway DB outage 401 before generic 401 / AuthenticationError fatal handling (#793).
    if is_gateway_db_outage_401(exc):
        return ErrorDisposition.RETRYABLE

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return ErrorDisposition.RETRYABLE

    status_code = _extract_status_code(exc)
    if _is_litellm_local_error(exc, status_code):
        return ErrorDisposition.FATAL
    if status_code is not None:
        if status_code in _RETRYABLE_STATUS_CODES or 500 <= status_code < 600:
            return ErrorDisposition.RETRYABLE
        if 400 <= status_code < 500:
            return ErrorDisposition.FATAL

    names = _mro_names(exc)
    if names & _FATAL_CLASS_NAMES:
        return ErrorDisposition.FATAL
    if names & _RETRYABLE_CLASS_NAMES:
        return ErrorDisposition.RETRYABLE

    # Generic APIError without a 4xx status code is treated as transient upstream failure.
    if "APIError" in names:
        return ErrorDisposition.RETRYABLE

    return ErrorDisposition.FATAL


def is_retryable_llm_error(exc: BaseException) -> bool:
    """Convenience boolean wrapper around :func:`classify_llm_error`."""
    return classify_llm_error(exc) is ErrorDisposition.RETRYABLE


def _get_headers(exc: BaseException) -> Optional[Mapping[str, Any]]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if isinstance(headers, Mapping):
        return headers
    direct = getattr(exc, "headers", None)
    if isinstance(direct, Mapping):
        return direct
    return None


def parse_retry_after(
    exc: BaseException,
    *,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Parse ``Retry-After`` (seconds or HTTP-date) from an exception's response headers.

    Returns non-negative seconds to wait, or ``None`` if absent or unparseable.
    """
    headers = _get_headers(exc)
    if not headers:
        return None

    raw_value: Any = None
    for key, val in headers.items():
        if isinstance(key, str) and key.lower() == "retry-after":
            raw_value = val
            break
    if raw_value is None:
        return None

    text = str(raw_value).strip()
    if not text:
        return None

    # Numeric delta-seconds (accepts integer or float)
    try:
        seconds = float(text)
    except ValueError:
        seconds = None

    if seconds is not None:
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)

    # HTTP-date (RFC 7231)
    try:
        target = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc)
    delta = (target - ref).total_seconds()
    return max(0.0, delta)


def compute_backoff_delay(
    attempt: int,
    config: ResilienceConfig,
    *,
    retry_after_s: Optional[float] = None,
    rng: Optional[Callable[[float, float], float]] = None,
) -> float:
    """Compute wait duration in seconds before the next retry attempt.

    Honors ``retry_after_s`` when present (capped at ``config.max_backoff_s``).
    Otherwise uses exponential backoff ``base * 2**attempt`` capped at
    ``max_backoff_s`` with equal jitter in ``[0.5 * cap, cap]``.
    """
    max_backoff = max(0.0, config.max_backoff_s)
    if retry_after_s is not None:
        return min(max(0.0, retry_after_s), max_backoff)

    base = max(0.0, config.base_backoff_s)
    raw = min(base * (2**attempt), max_backoff)
    if raw <= 0.0:
        return 0.0
    uniform = rng if rng is not None else random.uniform
    return float(uniform(raw * 0.5, raw))


def _positive_float(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0 or not math.isfinite(parsed):
        return default
    return parsed


def load_resilience_config(settings_obj: Any = None) -> ResilienceConfig:
    """Read ``[llm.resilience]`` settings with safe fallbacks to moderate defaults."""
    if settings_obj is None:
        from cuga.config import settings as settings_obj

    llm_section = getattr(settings_obj, "llm", None)
    resilience = getattr(llm_section, "resilience", None) if llm_section is not None else None
    if resilience is None and isinstance(settings_obj, Mapping):
        llm_map = settings_obj.get("llm")
        if isinstance(llm_map, Mapping):
            resilience = llm_map.get("resilience")

    def _read(name: str) -> Any:
        if resilience is None:
            return None
        if isinstance(resilience, Mapping):
            return resilience.get(name)
        return getattr(resilience, name, None)

    return ResilienceConfig(
        deadline_s=_positive_float(_read("deadline_s"), DEFAULT_RESILIENCE_DEADLINE_S),
        max_backoff_s=_positive_float(_read("max_backoff_s"), DEFAULT_RESILIENCE_MAX_BACKOFF_S),
        base_backoff_s=_positive_float(_read("base_backoff_s"), DEFAULT_RESILIENCE_BASE_BACKOFF_S),
    )


def _clamp_attempt_timeout(kwargs: dict[str, Any], remaining_s: float) -> dict[str, Any]:
    """Ensure a single attempt's HTTP timeout does not exceed the remaining deadline."""
    if remaining_s <= 0:
        return kwargs
    existing = kwargs.get("timeout")
    if isinstance(existing, (int, float)) and not isinstance(existing, bool) and math.isfinite(existing):
        if remaining_s < existing:
            updated = dict(kwargs)
            updated["timeout"] = remaining_s
            return updated
    return kwargs


def execute_with_retry_sync(
    fn: Callable[..., T],
    *,
    config: ResilienceConfig,
    kwargs: Mapping[str, Any],
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: Optional[Callable[[float, float], float]] = None,
) -> T:
    """Execute a synchronous callable with retry, backoff, ``Retry-After``, and deadline.

    The first attempt keeps the configured HTTP timeout. The deadline limits the retries:
    no retry starts after it, and each retry's timeout is cut to the time left.
    """
    start = clock()
    deadline = start + max(0.0, config.deadline_s)
    attempt = 0

    remaining = deadline - clock()
    while remaining > 0:
        # The first attempt keeps the configured HTTP timeout; only retries are cut to the time left.
        call_kwargs = dict(kwargs) if attempt == 0 else _clamp_attempt_timeout(dict(kwargs), remaining)
        try:
            return fn(**call_kwargs)
        except Exception as exc:
            if not is_retryable_llm_error(exc):
                raise

            now = clock()
            remaining = deadline - now
            if remaining <= 0:
                logger.warning(
                    "LiteLLM call exhausted deadline ({:.1f}s) after {} attempt(s): {}",
                    config.deadline_s,
                    attempt + 1,
                    exc,
                )
                raise

            retry_after = parse_retry_after(exc)
            delay = compute_backoff_delay(attempt, config, retry_after_s=retry_after, rng=rng)
            if delay >= remaining:
                logger.warning(
                    "LiteLLM retry wait ({:.2f}s) would exceed remaining deadline ({:.2f}s); "
                    "aborting after {} attempt(s): {}",
                    delay,
                    remaining,
                    attempt + 1,
                    exc,
                )
                raise

            logger.warning(
                "Retryable LiteLLM error (attempt {}, retrying in {:.2f}s, {:.1f}s left): {}",
                attempt + 1,
                delay,
                remaining,
                exc,
            )
            sleep_fn(delay)
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            attempt += 1
    raise TimeoutError("LiteLLM call deadline expired before an attempt could start")


async def execute_with_retry_async(
    fn: Callable[..., Awaitable[T]],
    *,
    config: ResilienceConfig,
    kwargs: Mapping[str, Any],
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: Optional[Callable[[float, float], float]] = None,
) -> T:
    """Execute an async callable with retry, backoff, ``Retry-After``, and deadline.

    The first attempt keeps the configured HTTP timeout. The deadline limits the retries:
    no retry starts after it, and each retry is cut to the time left.
    """
    start = clock()
    deadline = start + max(0.0, config.deadline_s)
    attempt = 0

    remaining = deadline - clock()
    while remaining > 0:
        if attempt == 0:
            call_kwargs = dict(kwargs)
        else:
            call_kwargs = _clamp_attempt_timeout(dict(kwargs), remaining)
        try:
            if attempt == 0:
                # The first attempt keeps the configured HTTP timeout, like the sync path.
                return await fn(**call_kwargs)
            async with asyncio.timeout(remaining):
                return await fn(**call_kwargs)
        except Exception as exc:
            if not is_retryable_llm_error(exc):
                raise

            now = clock()
            remaining = deadline - now
            if remaining <= 0:
                logger.warning(
                    "LiteLLM async call exhausted deadline ({:.1f}s) after {} attempt(s): {}",
                    config.deadline_s,
                    attempt + 1,
                    exc,
                )
                raise

            retry_after = parse_retry_after(exc)
            delay = compute_backoff_delay(attempt, config, retry_after_s=retry_after, rng=rng)
            if delay >= remaining:
                logger.warning(
                    "LiteLLM async retry wait ({:.2f}s) would exceed remaining deadline ({:.2f}s); "
                    "aborting after {} attempt(s): {}",
                    delay,
                    remaining,
                    attempt + 1,
                    exc,
                )
                raise

            logger.warning(
                "Retryable LiteLLM async error (attempt {}, retrying in {:.2f}s, {:.1f}s left): {}",
                attempt + 1,
                delay,
                remaining,
                exc,
            )
            await sleep_fn(delay)
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            attempt += 1
    raise TimeoutError("LiteLLM async call deadline expired before an attempt could start")
