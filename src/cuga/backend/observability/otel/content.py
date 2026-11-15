"""Content-capture policy for native OTel spans (see ``facade.py`` for what is recorded).

Controlled only by ``[observability.otel] capture_message_content`` and
``max_content_length``; no OTEL_* environment variable changes it.
"""

from __future__ import annotations

import json
import traceback
from dataclasses import dataclass
from typing import Any

from cuga.backend.observability.otel.mode import as_bool, otel_settings

DEFAULT_MAX_CONTENT_LENGTH = 8192
TRUNCATION_MARKER = "...[truncated]"


@dataclass(frozen=True)
class ContentPolicy:
    capture: bool = False
    max_length: int = DEFAULT_MAX_CONTENT_LENGTH


def content_policy(settings: Any) -> ContentPolicy:
    """Build the policy from settings, falling back to the defaults on bad values."""
    section = otel_settings(settings)
    capture = as_bool(getattr(section, "capture_message_content", False))
    try:
        max_length = int(getattr(section, "max_content_length", DEFAULT_MAX_CONTENT_LENGTH))
    except (TypeError, ValueError):
        max_length = DEFAULT_MAX_CONTENT_LENGTH
    if max_length <= 0:
        max_length = DEFAULT_MAX_CONTENT_LENGTH
    return ContentPolicy(capture=capture, max_length=max_length)


def truncate(text: str, *, max_length: int) -> str:
    """Cut ``text`` to at most ``max_length`` characters, ending with TRUNCATION_MARKER when cut."""
    if len(text) <= max_length:
        return text
    return text[: max(max_length - len(TRUNCATION_MARKER), 0)] + TRUNCATION_MARKER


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
