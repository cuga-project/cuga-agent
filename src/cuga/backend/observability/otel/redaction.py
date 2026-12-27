"""Replaces credentials in the content that CUGA records on its own spans. Best effort.

It knows a short list of names, not values: a password under another name, or passed without a name, stays.
Names that only contain "key" or "token" (``page_token``, ``keywords``, ``max_tokens``) are not credentials.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from cuga.backend.observability.otel.content import TRUNCATION_MARKER, truncate

REDACTED = "***"
MAX_DEPTH = 20
# The most text, in characters, that is cleaned for one value: it happens on the event loop, and this much takes up to
# about 100 ms. Each entry of a list or a dict counts as ``_VALUE_WORK`` characters more.
MAX_WORK = 500_000
TOO_LARGE = "...[too large to record]"
_VALUE_WORK = 10
_LEAST_WORK = 500  # less is not worth a message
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
_STRING = r""""(?:[^"\\]|\\[\s\S])*+(?:"|\Z)|'(?:[^'\\]|\\[\s\S])*+(?:'|\Z)"""


def _object(depth: int) -> str:
    """An object or a list in text. Deeper than ``depth``, or without its end, it reaches to the end of the text."""
    inner = f"|{_object(depth - 1)}" if depth else ""
    return rf"""[\[{{](?:[^\[\]{{}}"'\\]|\\[\s\S]|{_STRING}{inner})*+(?:[\]}}]|[\s\S]*)"""


# ``name: X = value``. X is a type only when all its words are: else it can be the credential ("token: abc= Host").
_TYPE = r"[A-Za-z_][\w.]{0,40}(?:\[[\w.,|\[\] ]{0,40}\])?(?:[ \t]?\|[ \t]?[A-Za-z_][\w.]{0,40}){0,3}"
_TYPE_WORDS = frozenset(
    "str bytes int None Any Optional Union SecretStr SecretBytes typing t pydantic list dict".split()
)
_NAMED_VALUE = re.compile(
    rf"""(?<![A-Za-z0-9_\-])(?P<name>{_NAME}\\*["']?\s*"""
    rf"""(?::[ \t]*(?P<type>{_TYPE})[ \t]*=(?!=)[ \t]*|={{1,2}}\s*|:\s*))"""
    r'''(?P<value>(?P<triple>"{3}|'{3})(?:(?!(?P=triple))[\s\S])*+(?:(?P=triple)|\Z)'''
    r'''|[rbfu]{0,2}"(?:[^"\\]|\\[\s\S])*+(?:"|\\?\Z)|[rbfu]{0,2}'(?:[^'\\]|\\[\s\S])*+(?:'|\\?\Z)'''
    r'''|(?P<escaped>\\++["'])(?:(?!(?P=escaped))(?:[^\\]|\\++(?:[^\\]|\Z)))*+(?:(?P=escaped)|\Z)'''
    rf"""|{_object(5)}"""
    r"""|(?:Bearer|Basic|Token)\s+[^\s"'\\]+|[^\s,;&)}\]"'\\]+)""",
    re.IGNORECASE,
)
# A header in text. A cookie holds several values, so all of the line goes; ``\\n`` ends it too, in JSON text.
_COOKIE = re.compile(
    r"(?<![A-Za-z0-9_\-])((?:set-)?cookie[ \t]*:[ \t]*)(?:(?!\\[rn])[^\r\n])+", re.IGNORECASE
)
_BEARER = re.compile(r"\b(Bearer\s+)(?=[A-Za-z0-9._~+/=\-]*\d)[A-Za-z0-9._~+/=\-]{8,}", re.IGNORECASE)
# After a name (``x: Bearer abc``) or as the whole text, any token to the end of the header. "note: bearer of this
# letter" goes on after the word, so it stays.
_BEARER_HEADER = re.compile(
    r"""((?:[:=]\s*\\*["']?|\A)Bearer[ \t]+)[^\s"'\\]+(?=[ \t]*(?:["'\\\r\n]|\Z))""", re.IGNORECASE
)
_URL_LOGIN = re.compile(r"(?<=://)[^/\s:@\"']*:[^/\s@\"']+(?=@)")
# At the end of a text that was cut: the start of a login or a token that the two patterns above need as a whole.
_CUT_SECRET = re.compile(r"(?:(?<=://)[^/\s:@\"']*:[^/\s@\"']*|(?<=\bBearer\s)\s*[^\s\"']*)\Z", re.IGNORECASE)
_NOT_A_SECRET = re.compile(r"(?:none|null|true|false)", re.IGNORECASE)


def is_credential_name(name: Any) -> bool:
    return isinstance(name, str) and _CREDENTIAL_NAME.fullmatch(name.strip()) is not None


def _hide_value(match: re.Match[str]) -> str:
    value = match["value"]
    if _NOT_A_SECRET.fullmatch(value):
        return match[0]
    if (hint := match["type"]) and not _TYPE_WORDS.issuperset(re.findall(r"\w+", hint)):
        return match[0][: match.start("type") - match.start()] + REDACTED
    # Keep the quotes: the text stays readable as JSON or Python.
    quote = re.match(r"""\\*["']+""", value)
    closed = quote and len(value) >= 2 * len(quote[0]) and value.endswith(quote[0])
    return match["name"] + (f"{quote[0]}{REDACTED}{quote[0]}" if closed else REDACTED)


def redact_text(text: str) -> str:
    # Named values last: they also cover a value that the others changed.
    text = _URL_LOGIN.sub(REDACTED, text)
    text = _COOKIE.sub(rf"\g<1>{REDACTED}", text)
    text = _BEARER.sub(rf"\g<1>{REDACTED}", text)
    text = _BEARER_HEADER.sub(rf"\g<1>{REDACTED}", text)
    return _NAMED_VALUE.sub(_hide_value, text)


class _Cleaner:
    """Cleans one value, with a limit for the work in total: see ``MAX_WORK``."""

    def __init__(self, max_length: int, *, schemas: bool, again: bool = False) -> None:
        self.max_length = max_length
        self.schemas = schemas
        self.again = again
        self.left = 2 * MAX_WORK if again else MAX_WORK  # what the first time wrote counts too
        self.parents: set[int] = set()

    def text(self, text: str) -> str:
        for marker in (TOO_LARGE, TRUNCATION_MARKER) if self.again else ():
            if text.endswith(
                marker
            ):  # the marker would look like a part of a value that is cut in the middle
                self.left -= len(text)
                return truncate(redact_text(text.removesuffix(marker)) + marker, self.max_length)
        left, self.left = max(self.left, 0), self.left - len(text)
        # A character that UTF-8 cannot encode (a lone surrogate) would make the exporter drop the whole batch.
        start = redact_text(text[:left].encode("utf-8", "replace").decode("utf-8"))
        if len(text) > left:
            start = _CUT_SECRET.sub(REDACTED, start) + TOO_LARGE
        return truncate(start, self.max_length)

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
            if self.left <= 0:
                found.append(TOO_LARGE)
                break
            found.append(self.value(value))
        return found

    def _items(self, items: Mapping[Any, Any], name: Any) -> dict[str, Any]:
        found = {}
        for key, item in items.items():
            if self.left <= 0:
                found.setdefault(TOO_LARGE, TOO_LARGE)
                break
            label = self.text(str(key))  # before the value, which can use up the rest
            if is_credential_name(key) and item is not None and not isinstance(item, bool):
                if self.schemas and name == "properties" and isinstance(item, Mapping):
                    # The description of a parameter, not its value. An example or a default could be a real one.
                    item = {k: v for k, v in item.items() if k not in _SCHEMA_VALUES}
                else:
                    self.left -= _VALUE_WORK
                    found[label] = REDACTED
                    continue
            found[label] = self.value(item, key)
        return found


def clean_newest(messages: list[Any], max_length: int = 0) -> list[Any]:
    """``clean`` for a conversation: when it is too large, the newest messages stay.

    One message gets at most half of what is left, so a large tool result cannot push out the question before it.
    """
    cleaner = _Cleaner(max_length, schemas=False)
    found: list[Any] = []
    for message in reversed(messages):
        half = cleaner.left // 2
        if half < _LEAST_WORK:
            found.append({"role": "system", "parts": [{"type": "text", "content": TOO_LARGE}]})
            break
        cleaner.left -= half
        found.append(cleaner.value(message))
        cleaner.left = max(cleaner.left, 0) + half
    return found[::-1]


def clean(value: Any, max_length: int = 0, *, schemas: bool = False) -> Any:
    """``value`` as plain data for a span attribute: credentials replaced, every text cut to ``max_length``.

    ``schemas``: the value holds JSON schemas, where a parameter named ``password`` is not a password.
    """
    return _Cleaner(max_length, schemas=schemas).value(value)


def clean_again(value: Any, max_length: int = 0, *, schemas: bool = False) -> Any:
    """``clean`` for a value that can be clean already: that one stays as it is."""
    return _Cleaner(max_length, schemas=schemas, again=True).value(value)
