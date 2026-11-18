"""Content-capture policy for native OTel spans (see ``facade.py`` for what is recorded).

Controlled only by ``[observability.otel] capture_message_content`` and
``max_content_length``; no OTEL_* environment variable changes it.
"""

from __future__ import annotations

import json
import traceback
from dataclasses import dataclass
from typing import Any

from loguru import logger

from cuga.backend.observability.otel.mode import as_bool, otel_settings

DEFAULT_MAX_CONTENT_LENGTH = 0  # 0 = no limit
MIN_MAX_CONTENT_LENGTH = 256
TRUNCATION_MARKER = "...[truncated]"

_warned: set[str] = set()


@dataclass(frozen=True)
class ContentPolicy:
    capture: bool = False
    max_length: int = DEFAULT_MAX_CONTENT_LENGTH  # 0 = no limit


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def content_policy(settings: Any) -> ContentPolicy:
    """Build the policy from settings.

    ``max_content_length`` 0 means no limit. A positive value below MIN_MAX_CONTENT_LENGTH is
    raised to it; a negative or non-integer value means no limit. Both log one warning.
    """
    section = otel_settings(settings)
    capture = as_bool(getattr(section, "capture_message_content", False))
    raw = getattr(section, "max_content_length", DEFAULT_MAX_CONTENT_LENGTH)
    try:
        max_length = int(str(raw).strip())
    except ValueError:
        max_length = -1
    if max_length < 0:
        _warn_once(
            f"[observability.otel] max_content_length = {raw!r} is not a valid length; using no limit."
        )
        max_length = 0
    elif 0 < max_length < MIN_MAX_CONTENT_LENGTH:
        _warn_once(
            f"[observability.otel] max_content_length = {max_length} is below the minimum "
            f"{MIN_MAX_CONTENT_LENGTH}; using {MIN_MAX_CONTENT_LENGTH}."
        )
        max_length = MIN_MAX_CONTENT_LENGTH
    return ContentPolicy(capture=capture, max_length=max_length)


def truncate(text: str, *, max_length: int) -> str:
    """Cut ``text`` to at most ``max_length`` characters, ending with TRUNCATION_MARKER when cut.

    ``max_length`` 0 (or less) means no limit.
    """
    if max_length <= 0 or len(text) <= max_length:
        return text
    if max_length <= len(TRUNCATION_MARKER):
        return text[:max_length]
    return text[: max_length - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def serialize(value: Any) -> str:
    """Serialize a value to a string: strings as is, everything else as JSON (str() fallback)."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def content_value(value: Any, *, policy: ContentPolicy) -> str | None:
    """Return the serialized, truncated value, or None when content capture is off."""
    if not policy.capture:
        return None
    return truncate(serialize(value), max_length=policy.max_length)


def error_type(exc: BaseException) -> str:
    """Fully qualified exception type name, used for ``error.type``."""
    cls = type(exc)
    return cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"


def exception_attributes(exc: BaseException, *, policy: ContentPolicy) -> dict[str, str]:
    """Attributes for a recorded exception: the type always; message and stack only when capture is on."""
    attributes = {"exception.type": error_type(exc)}
    if policy.capture:
        attributes["exception.message"] = truncate(str(exc), max_length=policy.max_length)
        stack = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        attributes["exception.stacktrace"] = truncate(stack, max_length=policy.max_length)
    return attributes
