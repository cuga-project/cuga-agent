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
# The most text, in characters, that is cleaned for one value: it happens on the event loop, and this much takes up to
# about 100 ms. Each entry of a list or a dict counts as ``_VALUE_WORK`` characters more.
MAX_WORK = 500_000
TOO_LARGE = "...[too large to record]"
_VALUE_WORK = 10
_SCHEMA_VALUES = ("default", "examples", "example", "enum", "const")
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
# A name with its value inside text: JSON, Python (also with a type annotation), headers, query strings. A quoted
# value without its end reaches to the end of the text: a text that was cut must not show the start of a credential.
# The possessive repeats (*+, ++) keep the time linear.
_NAMED_VALUE = re.compile(
    rf"""(?<![A-Za-z0-9_\-])(?P<name>{_NAME}\\*["']?\s*(?::\s*[\w.\[\]| ]{{1,40}}=(?!=)|={{1,2}}|:)\s*)"""
    r'''(?P<value>(?P<triple>"{3}|'{3})(?:(?!(?P=triple))[\s\S])*+(?:(?P=triple)|\Z)'''
    r'''|[rbfu]{0,2}"(?:[^"\\]|\\[\s\S])*+(?:"|\\?\Z)|[rbfu]{0,2}'(?:[^'\\]|\\[\s\S])*+(?:'|\\?\Z)'''
    r'''|(?P<escaped>\\++["'])(?:(?!(?P=escaped))(?:[^\\]|\\++(?:[^\\]|\Z)))*+(?:(?P=escaped)|\Z)'''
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


def _cut_to(text: str, length: int) -> str:
    """The start of ``text``, without its last word: half a credential would no longer look like one."""
    text = text[:length]
    return text[: max(0, *(text.rfind(end) for end in (" ", "\n", "\t", ',"')))]


class _Cleaner:
    """Cleans one value, with a limit for the work in total: see ``MAX_WORK``."""

    def __init__(self, max_length: int, *, schemas: bool) -> None:
        self.max_length = max_length
        self.schemas = schemas
        self.left = MAX_WORK
        self.parents: set[int] = set()

    def text(self, text: str) -> str:
        left, self.left = self.left, self.left - len(text)
        if left <= 0:
            return TOO_LARGE
        too_large = len(text) > left
        # A character that UTF-8 cannot encode (a lone surrogate) would make the exporter drop the whole batch.
        text = (_cut_to(text, left) if too_large else text).encode("utf-8", "replace").decode("utf-8")
        return truncate(redact_text(text) + (TOO_LARGE if too_large else ""), self.max_length)

    def value(self, value: Any, name: Any = None) -> Any:
        self.left -= _VALUE_WORK
        if self.left <= 0:
            return TOO_LARGE
        if value is None or isinstance(value, (bool, float)):
            return value
        if isinstance(value, int):
            return value if -_INT64 <= value < _INT64 else str(value)  # OTLP has no larger numbers
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (bytes, bytearray)):
            return f"<{len(value)} bytes>"
        if isinstance(fields := getattr(type(value), "model_fields", None), dict):  # pydantic, one level only
            value = {k: getattr(value, k, None) for k, field in fields.items() if not field.exclude}
        elif not isinstance(value, (Mapping, list, tuple, set, frozenset)):
            return self.text(str(value))
        if id(value) in self.parents or len(self.parents) >= MAX_DEPTH:
            return "..."
        self.parents.add(id(value))
        try:
            return self._items(value, name) if isinstance(value, Mapping) else self._list(value)
        finally:
            self.parents.discard(id(value))

    def _list(self, values: Any) -> list[Any]:
        found = []
        for value in values:
            found.append(self.value(value))
            if self.left <= 0:
                break
        return found

    def _items(self, items: Mapping[Any, Any], name: Any) -> dict[str, Any]:
        found = {}
        for key, item in items.items():
            if self.left <= 0:
                found[TOO_LARGE] = TOO_LARGE
                break
            if is_credential_name(key) and item is not None and not isinstance(item, bool):
                if self.schemas and name == "properties" and isinstance(item, Mapping):
                    # The description of a parameter, not its value. An example or a default could be a real one.
                    item = {k: v for k, v in item.items() if k not in _SCHEMA_VALUES}
                else:
                    self.left -= _VALUE_WORK
                    found[self.text(str(key))] = REDACTED
                    continue
            found[self.text(str(key))] = self.value(item, key)
        return found


def clean(value: Any, max_length: int = 0, *, schemas: bool = False) -> Any:
    """``value`` as plain data for a span attribute: credentials replaced, every text cut to ``max_length``.

    ``schemas``: the value holds JSON schemas, where a parameter named ``password`` is not a password.
    """
    return _Cleaner(max_length, schemas=schemas).value(value)
