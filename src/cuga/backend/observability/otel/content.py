"""Whether native OTel exports content (prompts, answers, tool data, exception text), and how much.

Only ``[observability.otel] capture_message_content`` and ``max_content_length`` decide this; no
OTEL_* variable does. ``export.py`` applies the policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loguru import logger

from cuga.backend.observability.otel.mode import read_setting

MIN_CONTENT_LENGTH = 256
TRUNCATION_MARKER = "...[truncated]"


@dataclass(frozen=True)
class ContentPolicy:
    capture: bool = False
    max_length: int = 0  # 0 = no limit from this setting
    as_json: bool = False  # lists and objects as JSON text; else in the form of the conventions


def _max_length(value: Any) -> int:
    try:
        length = int(str(value).strip())
    except ValueError:
        length = -1
    if length < 0:
        logger.warning(
            f"observability.otel.max_content_length = {value!r} is not a valid length: the setting is ignored."
        )
        return 0
    if 0 < length < MIN_CONTENT_LENGTH:
        logger.warning(
            f"observability.otel.max_content_length = {length} is too low: using {MIN_CONTENT_LENGTH}."
        )
        return MIN_CONTENT_LENGTH
    return length


def _as_json(value: Any) -> bool:
    name = str(value).strip().lower()
    if name not in ("structured", "json"):
        logger.warning(
            f"observability.otel.content_format = {value!r} is not 'structured' or 'json': using 'structured'."
        )
    return name == "json"


def content_policy(settings: Any) -> ContentPolicy:
    # Dynaconf parses true/false; other words from an environment variable stay strings. Only a
    # clear yes turns capture on.
    capture = read_setting(settings, "observability.otel.capture_message_content", False)
    return ContentPolicy(
        capture=str(capture).strip().lower() in ("true", "1", "on", "yes"),
        max_length=_max_length(read_setting(settings, "observability.otel.max_content_length", 0)),
        as_json=_as_json(read_setting(settings, "observability.otel.content_format", "structured")),
    )


def truncate(text: str, max_length: int) -> str:
    """Cut ``text`` to ``max_length`` characters, the marker included. 0 = no limit."""
    if not max_length or len(text) <= max_length:
        return text
    return text[: max_length - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
