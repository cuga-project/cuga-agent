"""Replaces credentials in the content that CUGA records on its own spans. Best effort.

It knows a short list of names, not values: a password under another name, or passed without a name, stays.
Names that only contain "key" or "token" (``page_token``, ``keywords``, ``max_tokens``) are not credentials.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from cuga.backend.observability.otel.content import truncate

REDACTED = "***"
MAX_DEPTH = 20
_INT64 = 2**63

# A name that ends with one of these is a credential: api_key, openai_api_key, X-API-Key, dbPassword.
_ENDINGS = (
    r"api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|password|passwd|passphrase|secret|credentials?"
    r"|(?:access|refresh|id|auth|bearer|session|api|secret)[_-]?token"
)
# These are credentials only as the whole name.
_WHOLE = r"token|pwd|jwt|authorization|proxy-authorization|cookie|set-cookie"
_NAME = rf"(?:[A-Za-z0-9_\-]{{0,60}}?(?:{_ENDINGS})|{_WHOLE})"

_CREDENTIAL_NAME = re.compile(_NAME, re.IGNORECASE)
# A name with its value inside text: JSON, Python (also with a type annotation), headers, query strings.
_NAMED_VALUE = re.compile(
    rf"""(?<![A-Za-z0-9_\-])(?P<name>{_NAME}\\*["']?\s*(?::\s*[\w.\[\]| ]{{1,40}}=(?!=)|={{1,2}}|:)\s*)"""
    r'''(?P<value>"""(?:.|\n)*?"""|\'\'\'(?:.|\n)*?\'\'\''''
    r'''|[rbfuRBFU]{0,2}"(?:[^"\\]|\\.)*"|[rbfuRBFU]{0,2}'(?:[^'\\]|\\.)*'|\\+"(?:.|\n)*?\\+"'''
    r"""|(?:Bearer|Basic|Token)\s+[^\s"'\\]+|[^\s,;&)}\]"'\\]+)""",
    re.IGNORECASE,
)
_BEARER = re.compile(r"\b(Bearer\s+)(?=[A-Za-z0-9._~+/=\-]*\d)[A-Za-z0-9._~+/=\-]{8,}", re.IGNORECASE)
_URL_LOGIN = re.compile(r"(?<=://)[^/\s:@\"']*:[^/\s@\"']+(?=@)")
_NOT_A_SECRET = re.compile(r"(?:none|null|true|false)", re.IGNORECASE)


def is_credential_name(name: Any) -> bool:
    return isinstance(name, str) and _CREDENTIAL_NAME.fullmatch(name.strip()) is not None


def _hide_value(match: re.Match[str]) -> str:
    value = match["value"]
    if _NOT_A_SECRET.fullmatch(value):
        return match[0]
    # Keep the quotes: the text stays readable as JSON or Python.
    quote = re.match(r"""\\*["']+""", value)
    closed = quote and len(value) >= 2 * len(quote[0]) and value.endswith(quote[0])
    return match["name"] + (f"{quote[0]}{REDACTED}{quote[0]}" if closed else REDACTED)


def redact_text(text: str) -> str:
    # Named values last: they also cover a value that the first two changed.
    text = _URL_LOGIN.sub(REDACTED, text)
    text = _BEARER.sub(rf"\g<1>{REDACTED}", text)
    return _NAMED_VALUE.sub(_hide_value, text)


def _clean_text(text: str, max_length: int) -> str:
    # A character that UTF-8 cannot encode (a lone surrogate) would make the exporter drop the whole batch.
    text = text.encode("utf-8", "replace").decode("utf-8")
    return truncate(redact_text(text), max_length)


def clean(value: Any, max_length: int = 0, _depth: int = 0) -> Any:
    """``value`` as plain data for a span attribute: credentials replaced, every text cut to ``max_length``."""
    if value is None or isinstance(value, (bool, float)):
        return value
    if isinstance(value, int):
        return value if -_INT64 <= value < _INT64 else str(value)  # OTLP has no larger numbers
    if isinstance(value, str):
        return _clean_text(value, max_length)
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if _depth >= MAX_DEPTH:
        return "..."
    if callable(getattr(value, "model_dump", None)) and not isinstance(value, type):
        value = value.model_dump()
    if isinstance(value, Mapping):
        return {
            _clean_text(str(key), max_length): REDACTED
            if is_credential_name(key) and item is not None and not isinstance(item, bool)
            else clean(item, max_length, _depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [clean(item, max_length, _depth + 1) for item in value]
    return _clean_text(str(value), max_length)
