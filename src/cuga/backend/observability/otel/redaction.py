"""Replaces credentials in the content that CUGA records on its own spans. Best effort.

It knows a short list of names, and the formats of a few well-known keys. Any other credential stays when its name is
not on the list, or when it has no name.
Names that only contain "key" or "token" (``page_token``, ``keywords``, ``max_tokens``) are not credentials.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any

from cuga.backend.observability.otel.content import TRUNCATION_MARKER, truncate

REDACTED = "***"
MAX_DEPTH = 20
# The most text, in characters, that is cleaned for one value: it happens on the event loop, and this much usually
# takes up to about 250 ms, about 500 ms in the worst case. Each entry of a list or a dict counts as ``_VALUE_WORK``
# characters more.
MAX_WORK = 500_000
TOO_LARGE = "...[too large to record]"
_VALUE_WORK = 10
_LEAST_WORK = 500  # less is not worth a message
_LEAST_TO_CACHE = 200  # characters
_SCHEMA_VALUES = ("default", "examples", "example", "enum", "const")
# Below these keywords of a schema, the keys are names that its author chose.
_SCHEMA_NAMES = ("properties", "patternProperties", "dependentSchemas", "$defs", "definitions")
_INT64 = 2**63

# A name that ends with one of these is a credential: api_key, openai_api_key, X-API-Key, dbPassword.
_ENDINGS = (
    r"api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|password|passwd|passphrase|secret|credentials?"
    r"|(?:access|refresh|id|auth|bearer|session|api|secret)[_-]?token"
)
# These are credentials only as the whole name.
_WHOLE = r"token|pwd|jwt|authorization|proxy-authorization|cookie|set-cookie"
_NAME = rf"(?:[A-Za-z0-9_\-]{{0,60}}?(?:{_ENDINGS})|{_WHOLE})"

# Where a name can begin. In JSON or repr text, the letter of an escape ("\\ntoken: x") is no part of it.
_START = r"(?:(?<![A-Za-z0-9_\-])|(?<=\\[ntr]))"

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
    rf"""{_START}(?P<name>{_NAME}\\*["']?(?:(?<=["'])\](?=\s*(?::[ \t]*{_TYPE}[ \t]*)?=))?\s*"""
    rf"""(?::[ \t]*(?P<type>{_TYPE})[ \t]*=(?!=)[ \t]*|(?::?={{1,2}}+|:(?!=))[^\S\n]*(?:(?P<below>\n)\s*|(?!\s))))"""
    r'''(?P<value>(?P<triple>"{3}|'{3})(?:(?!(?P=triple))[\s\S])*+(?:(?P=triple)|\Z)'''
    r'''|[rbfu]{0,2}"(?:[^"\\]|\\[\s\S])*+(?:"|\\?\Z)|[rbfu]{0,2}'(?:[^'\\]|\\[\s\S])*+(?:'|\\?\Z)'''
    r'''|(?P<escaped>\\++["'])(?:(?!(?P=escaped))(?:[^\\]|\\++(?:[^\\]|\Z)))*+(?:(?P=escaped)|\Z)'''
    rf"""|{_object(5)}"""
    # In the next line, a word is no value when a name in it has its own: "if not api_key:\n    api_key = 'x'".
    rf"""|(?(below)(?![\w.(]{{0,60}}?(?<![A-Za-z0-9_\-]){_NAME}[ \t]*[:=][ \t]*[^\s=]))"""
    # A cookie header after a name stays when its value is hidden already: ``_COOKIE_REST`` needs it.
    r"""(?!(?:set-)?cookie[ \t]*:[ \t]*\*{3})(?:(?:Bearer|Basic|Token)\s+[^\s"'\\]+|[^\s,;&)}\]"'\\]+))""",
    re.IGNORECASE,
)
# An argument in the prompt of the review before a run: "login(api_key=) -> 'x' + y  [note]" (reflection/write_args.py).
# The value is any expression on one line, and can be cut inside a string: so all of the line goes. Not after a quote:
# the row is a part of a string then, and the end of the string must stay.
_ARGUMENT = re.compile(
    rf"^([^\"'\r\n]*?(?<![A-Za-z0-9_\-]){_NAME}=\) -> )(?!(?:None|True|False)(?:  \[|$))[^\r\n]+",
    re.IGNORECASE | re.MULTILINE,
)
# A variable in the summary that the model sees (VariablesManager): "## api_key", its facts, and a preview of the value
# that ends before an empty line. A long section is cut in the middle, with a line that says so.
_VARIABLE = re.compile(
    rf"^(## {_NAME}\n)- Type: [^\n]*\n- Items: (?:(?!## |- Value Preview: )[^\n]*\n)*+(?:(?!## )[^\n]*"
    r"(?:\n(?!\n|## )[^\n]*|\n\n\[\.\.\. \d+ chars of [^\n]* omitted \.\.\.\]\n\n[^\n]*)*+)?",
    re.IGNORECASE | re.MULTILINE,
)
# A header in text. A cookie holds several values, so all of the line goes; ``\\n`` ends it too, in JSON text, and
# so does a quote that can end the text there: the rules for names need the next field. Then the rest of the line goes.
_COOKIE = re.compile(
    _START
    + r"((?:set-)?cookie[ \t]*:[ \t]*)(?:(?!\\[rn]|(?<!\\)\\*+[\"'][ \t]*(?:[}\]]|,\s*\\*[\"']|\Z))[^\r\n])+",
    re.IGNORECASE,
)
_COOKIE_REST = re.compile(r"(cookie[ \t]*:[ \t]*\*{3})(?:(?!\\[rn])[^\r\n])+", re.IGNORECASE)
_BEARER = re.compile(
    r"(?:\b|(?<=\\[ntr]))(Bearer\s+)(?=[A-Za-z0-9._~+/=\-]*\d)[A-Za-z0-9._~+/=\-]{8,}", re.IGNORECASE
)
# After a name (``x: Bearer abc``) or as the whole text, any token to the end of the header. "note: bearer of this
# letter" goes on after the word, so it stays.
_BEARER_HEADER = re.compile(
    r"""((?:[:=]\s*\\*["']?|\A)Bearer[ \t]+)[^\s"'\\]+(?=[ \t]*(?:["'\\\r\n]|\Z))""", re.IGNORECASE
)
_URL_LOGIN = re.compile(r"(?<=://)[^/\s:@\"']*:[^/\s@\"']+(?=@)")
# At the end of a text that was cut: the start of a login or a token that the two patterns above need as a whole.
_CUT_SECRET = re.compile(r"(?:(?<=://)[^/\s:@\"']*:[^/\s@\"']*|(?<=\bBearer\s)\s*[^\s\"']*)\Z", re.IGNORECASE)
# Keys that show what they are, also without a name: a fixed start that the provider documents, and a least length.
# Only formats that no ordinary text or ID has; where words joined with "-" could be long enough, with a digit in it
# (GitLab: or a capital letter). AWS: the ID of an access key.
_KEY_FORMATS = (
    r"sk-(?:ant|proj|svcacct|admin|or|lf)-(?=[a-zA-Z_\-]*\d)[\w\-]{32,}",  # Anthropic, OpenAI (three), OpenRouter, Langfuse
    r"sk-[A-Za-z0-9]{32,}",  # OpenAI, older
    r"gsk_[A-Za-z0-9]{32,}",  # Groq
    r"gh[pousr]_\w{36,}(?:\.[\w\-]{20,}){0,2}",  # GitHub; one kind ends with a JWT
    r"github_pat_\w{36,}",  # GitHub
    r"glpat-(?=[a-z_\-]*[A-Z\d])[\w\-]{20,}",  # GitLab
    r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![\w\-])",  # AWS
    r"AIza[\w\-]{35,}",  # Google
    r"(?:xox[a-z]|xapp)-\d[A-Za-z0-9\-]{18,}",  # Slack
    r"[rs]k_(?:live|test)_[A-Za-z0-9]{16,}",  # Stripe
    r"hf_[A-Za-z0-9]{30,}",  # Hugging Face
    r"eyJ[\w\-]{8,}\.[\w\-]{8,}\.[\w\-]{20,}",  # JWT: header, payload and signature
)
# A private key in PEM form. The patterns above can have hidden its first word already: "private_key: *** PRIVATE KEY".
_PEM_START = r"(?:-----BEGIN|\*{3}) (?:[A-Z0-9]{1,20} ){0,3}PRIVATE KEY(?: BLOCK)?-----"
# What follows is made of lines of base64, and only that goes: the marks alone can be a part of ordinary text or code.
_GAP = r"(?:\s|\\++[nrt])*+"  # also a line break in JSON or repr text
_PEM_HEADER = rf"{_GAP}(?:Proc-Type|DEK-Info|Version|Comment):"
_NO_PEM_START = rf"(?:(?!{_PEM_START})[\w,.() \-/:+@]){{1,100}}+"
# Any number of header lines. After the tenth, only up to the next start: if each start read all the lines after it,
# the time would not be linear. Such a start can be inside a header line, so the rest of that line can come first.
_PEM_HEADERS = (
    rf"(?:{_NO_PEM_START})??(?:{_PEM_HEADER}[\w,.() \-/:+@]{{1,100}}+){{0,10}}+"
    rf"(?:{_PEM_HEADER}{_NO_PEM_START})*+"
)
_KNOWN_KEY = re.compile(
    rf"{_START}(?:{'|'.join(_KEY_FORMATS)})"
    rf"|{_PEM_START}{_PEM_HEADERS}(?:{_GAP}[A-Za-z0-9+/=]{{32,}}+)++"
    # The last line can be short, and PGP has a checksum after it. A word with other text after it stays.
    rf"(?:{_GAP}[A-Za-z0-9+/=]{{1,31}}+(?:{_GAP}=[A-Za-z0-9+/]{{4}})?(?={_GAP}(?:-|\*{{3}}|\Z)))?"
    rf"(?:{_GAP}-----END [A-Z0-9 ]{{1,60}}-----)?",
    re.ASCII,
)
# At the end of a text that was cut: the start of such a key.
_CUT_KEY = re.compile(
    rf"(?:{_START}(?:sk-|gsk_|gh[pousr]_|github_pat_|glpat-|AKIA|ASIA|AIza|xox[a-z]-|xapp-|[rs]k_|hf_|eyJ)"
    rf"[\w\-]*(?:\.[\w\-]*){{0,2}}|{_PEM_START}{_PEM_HEADERS}{_GAP}[A-Za-z0-9+/=]{{1,31}})\Z",
    re.ASCII,
)
# What the patterns above leave of an ``Authorization:`` header: they hide its first word, often only the scheme.
# The rest is hidden when it is one word (``ApiKey abc``) or a list of parameters (``Digest a="b", response="c"``).
# A quote after "=" is no opening one when nothing can follow it in a value: "ApiKey abc=" ends the text there.
_PARAMETER = (
    r"""[\w.\-]+=(?:"(?![\s,;)}\]]|\Z)[^"\\\r\n]*(?:"(?!\w)|\Z)"""
    r"""|\\"(?![\s,;)}\]]|\Z)[^"\\\r\n]*(?:\\"(?!\w)|\Z)|[^\s,"'\\]+)"""
)
_AUTHORIZATION_REST = re.compile(
    r"""(authorization\\*["']?[ \t]*:[ \t]*\\*["']?\*{3})(?:"""
    # ``Token token="abc"``: the patterns above hide "token=" too. One parameter without quotes can be a log field.
    rf"""(?:\\?"[\w.~+/=\-]+\\?"(?![\w:=])|[ \t]+(?=[\w.\-]+=(?:\\?"(?![\s,;)}}\]]|\Z)|[^\s,"'\\]+,)){_PARAMETER})"""
    rf"""(?:[ \t]*,[ \t]*(?:\r?\n[ \t]+)?{_PARAMETER})*+"""
    r"""|[ \t]+(?>[^\s"'\\]*[\w=+/~\-])(?=[,;)}\]]*[ \t]*(?:\\*["'](?![\w*])|\\+[rn]|[\r\n]|\Z)))""",
    re.IGNORECASE,
)
_NOT_A_SECRET = re.compile(r"(?:none|null|true|false)", re.IGNORECASE)


def is_credential_name(name: Any) -> bool:
    return isinstance(name, str) and _CREDENTIAL_NAME.fullmatch(name.strip()) is not None


def _hide_value(match: re.Match[str]) -> str:
    value = match["value"]
    if (hint := match["type"]) and not _TYPE_WORDS.issuperset(re.findall(r"\w+", hint)):
        return match[0][: match.start("type") - match.start()] + REDACTED
    if _NOT_A_SECRET.fullmatch(value):
        return match[0]
    # Keep the quotes: the text stays readable as JSON or Python.
    quote = re.match(r"""\\*["']+""", value)
    closed = quote and len(value) >= 2 * len(quote[0]) and value.endswith(quote[0])
    return match["name"] + (f"{quote[0]}{REDACTED}{quote[0]}" if closed else REDACTED)


# CUGA's request for an approval (tool_approval_handler.py, agent_loop.py): a heading, an empty line and the message
# of the policy, where each value of an argument has a backslash before a sign that Markdown reads as formatting. It
# ends at the list of tools or apps, or at the code. Without such an ``end`` it was cut, or it is another text.
_HEADING = r"(?<!#)## (?:✋|\\u270b) "
_APPROVAL = re.compile(
    rf"{_HEADING}(?:(?!\\n|{_HEADING})[^\n])*+(?:\n\n|\\n\\n)[\s\S]*?"
    r"(?=(?P<end>(?:\n\n|\\n\\n)(?:\*\*(?:Tools|Apps) requiring approval:|### Code Preview))"
    rf"|{_HEADING}|\Z)"
)
_SIGNS = r"`*_\[\]<>#|~&\-+=.)"
# A value has each of its own backslashes twice. So an odd number of them before anything else than such a sign is
# text of the policy, and stays (the first group): JSON in it can have a quote there that is a part of a credential.
# In JSON or repr text, the rules for hidden values find the same without this.
_ESCAPED = re.compile(rf"(?<!\\)((?:\\\\)*\\(?![\\{_SIGNS}]))|\\([\\{_SIGNS}])")
_ESCAPED_IN_JSON = re.compile(rf"\\\\(\\\\|[{_SIGNS}])")


def _as_called(approval: re.Match[str]) -> str:
    # In JSON or repr text, the message is in one line, and each of its backslashes is written twice.
    line = approval[0].split("\n", 1)[0]
    if "\\n\\n" in line:
        return _ESCAPED_IN_JSON.sub(r"\1", line) + approval[0][len(line) :]
    return _ESCAPED.sub(r"\1\2", approval[0])


def _without_markdown_escapes(text: str) -> str:
    """The same text, with the values in an approval message as the call has them.

    A backslash that the author of the policy wrote before such a sign goes too: nothing tells it apart.
    """
    if any(not approval["end"] for approval in _APPROVAL.finditer(text)):
        # Maybe another text, where a backslash can keep a quote inside a value: hide what the rules find with it.
        text = redact_text(text)
    return _APPROVAL.sub(_as_called, text)


def redact_text(text: str) -> str:
    # Named values last: they also cover a value that the others changed.
    text = _URL_LOGIN.sub(REDACTED, text)
    text = _COOKIE.sub(rf"\g<1>{REDACTED}", text)
    text = _BEARER.sub(rf"\g<1>{REDACTED}", text)
    text = _BEARER_HEADER.sub(rf"\g<1>{REDACTED}", text)
    if "=) -> " in text:
        text = _ARGUMENT.sub(rf"\g<1>{REDACTED}", text)
    if "\n- Type: " in text:
        text = _VARIABLE.sub(rf"\g<1>{REDACTED}", text)
    return _NAMED_VALUE.sub(_hide_value, text)


def _hide_authorization(text: str) -> str:
    return _AUTHORIZATION_REST.sub(r"\g<1>", text)


def _hide_last(text: str, *, cut: bool = False) -> str:
    # Only at the end: before the other patterns, these could take away a name or a bracket that they need.
    text = _hide_authorization(text)
    if cut:
        text = _CUT_KEY.sub(REDACTED, text)
    # The cookie as the very last: a private key with several lines can begin in the rest of its line.
    return _COOKIE_REST.sub(r"\g<1>", _KNOWN_KEY.sub(REDACTED, text))


class Cleaned(str):
    """A whole text that is clean. Every change, also a cut, makes a plain ``str`` of it."""


class JsonText(Cleaned):
    """A clean value as JSON text. Its texts are cut already: a cut of the whole would make it invalid."""


def json_text(value: Any) -> JsonText:
    """``value`` comes from ``clean``: hiding and cutting must come first, because both work on the texts in it."""
    try:
        return JsonText(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except ValueError:  # JSON has no NaN and no Infinity
        return JsonText(json.dumps(_finite(value), ensure_ascii=False))


def _finite(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return str(value) if isinstance(value, float) and not math.isfinite(value) else value


def _clean_text(text: str) -> Cleaned:
    found = redact_text(text)
    # Once more: a value that is hidden can show that the text after it is a value too (api_key=""abc").
    return Cleaned(_hide_last(found if found == text else redact_text(found)))


class TextCache:
    """The cleaned texts of one agent run. Each model call has the conversation so far, so most texts come again.

    It knows an original text only by its digest.
    """

    def __init__(self) -> None:
        self._found: dict[bytes, Cleaned] = {}
        self._room = 10 * MAX_WORK

    def clean(self, text: str) -> Cleaned:
        if len(text) < _LEAST_TO_CACHE:
            return _clean_text(text)
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        found = self._found.get(digest)
        if found is None:
            found = _clean_text(text)
            if len(found) <= self._room:
                self._room -= len(found)
                self._found[digest] = found
        return found


class _Cleaner:
    """Cleans one value, with a limit for the work in total: see ``MAX_WORK``."""

    def __init__(
        self, max_length: int, *, schemas: bool, again: bool = False, cache: TextCache | None = None
    ) -> None:
        self.cache = cache or TextCache()
        self.max_length = max_length
        self.schemas = schemas
        self.again = again
        self.left = 2 * MAX_WORK if again else MAX_WORK  # what the first time wrote counts too
        self.parents: set[int] = set()

    def text(self, text: str) -> str:
        if type(text) is JsonText and self.again:
            return text
        if type(text) is Cleaned and self.again and len(text) <= self.left:
            self.left -= len(text)
            return truncate(text, self.max_length)
        marker = ""
        if self.again:  # the marker would look like a part of a value that is cut in the middle
            marker = next((m for m in (TOO_LARGE, TRUNCATION_MARKER) if text.endswith(m)), "")
            text = text.removesuffix(marker)
        left, self.left = max(self.left, 0), self.left - len(text)
        # A character that UTF-8 cannot encode (a lone surrogate) would make the exporter drop the whole batch.
        start = text[:left].encode("utf-8", "replace").decode("utf-8")
        if not marker:  # with it, the text was cleaned before: a backslash that is left is part of a value
            start = _without_markdown_escapes(start)
        if not marker and len(text) <= left:
            return truncate(self.cache.clean(start), self.max_length)
        start = redact_text(start)
        if len(text) > left:
            marker = TOO_LARGE
        return truncate(_hide_last(_CUT_SECRET.sub(REDACTED, start), cut=True) + marker, self.max_length)

    def value(self, value: Any, name: Any = None, *, secret: bool = False) -> Any:
        """``secret``: the value is a part of the schema of a credential."""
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
            return (
                self._items(value, name, secret) if isinstance(value, Mapping) else self._list(value, secret)
            )
        finally:
            self.parents.discard(id(value))

    def _list(self, values: Any, secret: bool) -> list[Any]:
        found = []
        for value in values:
            if self.left <= 0:
                found.append(TOO_LARGE)
                break
            found.append(self.value(value, secret=secret))
        return found

    def _items(self, items: Mapping[Any, Any], name: Any, secret: bool) -> dict[str, Any]:
        found = {}
        names = name in _SCHEMA_NAMES
        for key, item in items.items():
            if self.left <= 0:
                found.setdefault(TOO_LARGE, TOO_LARGE)
                break
            if secret and not names and key in _SCHEMA_VALUES:
                continue
            label = self.text(str(key))  # before the value, which can use up the rest
            below = secret
            if is_credential_name(key) and item is not None and not isinstance(item, bool):
                if self.schemas and name == "properties" and isinstance(item, Mapping):
                    # The description of a parameter, not its value. An example or a default could be a real one,
                    # at any depth.
                    below = True
                else:
                    self.left -= _VALUE_WORK
                    found[label] = REDACTED
                    continue
            # A parameter can have the name of a keyword, such as "properties".
            found[label] = self.value(item, None if secret and names else key, secret=below)
        return found


def clean_newest(messages: list[Any], max_length: int = 0, *, cache: TextCache | None = None) -> list[Any]:
    """``clean`` for a conversation: when it is too large, the newest messages stay.

    One message gets at most half of what is left, so a large tool result cannot push out the question before it.
    """
    cleaner = _Cleaner(max_length, schemas=False, cache=cache)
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


def clean(value: Any, max_length: int = 0, *, schemas: bool = False, cache: TextCache | None = None) -> Any:
    """``value`` as plain data for a span attribute: credentials replaced, every text cut to ``max_length``.

    ``schemas``: the value holds JSON schemas, where a parameter named ``password`` is not a password.
    """
    return _Cleaner(max_length, schemas=schemas, cache=cache).value(value)


def clean_again(value: Any, max_length: int = 0, *, schemas: bool = False) -> Any:
    """``clean`` for a value that can be clean already: that one stays as it is.

    A ``Cleaned`` text is not cleaned a second time, and a ``JsonText`` is not cut either. Any other one is: a library can have written it.
    """
    return _Cleaner(max_length, schemas=schemas, again=True).value(value)
