"""Which values CUGA replaces in the content of its own spans."""

from __future__ import annotations

import json
import re

import pytest

from cuga.backend.observability.otel import redaction
from cuga.backend.observability.otel.redaction import (
    MAX_WORK,
    TOO_LARGE,
    clean,
    clean_again,
    clean_newest,
    is_credential_name,
    redact_text,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name",
    ["api_key", "apiKey", "X-API-Key", "OPENAI_API_KEY", "password", "db_password", "client_secret", "token"]
    + ["access_token", "Authorization", "Cookie", "credentials", "aws_secret_access_key", "privateKey"],
)
def test_credential_names(name):
    assert is_credential_name(name)
    assert clean({name: "SECRET", "other": 1}) == {name: "***", "other": 1}


@pytest.mark.parametrize(
    "name",
    [
        "page_token",
        "next_token",
        "keywords",
        "key",
        "max_tokens",
        "token_count",
        "monkey",
        "secretary",
        "author",
    ],
)
def test_names_that_only_look_alike_stay(name):
    assert not is_credential_name(name)
    assert clean({name: "value"}) == {name: "value"}
    assert redact_text(f'{name}="value"') == f'{name}="value"'


@pytest.mark.parametrize(
    "text",
    [
        'login(api_key="SECRET", q=1)',
        "{'api_key': 'SECRET', 'q': 1}",
        json.dumps({"body": json.dumps({"password": "SECRET"})}),
        'api_key: str = "SECRET"',
        'password = """SECRET\nSECRET"""',
        "Authorization: Bearer SECRET",
        '"authorization": "Basic SECRET=="',
        "curl -H 'x: Bearer SECRET12345'",
        "curl -H 'x: Bearer SECRETLETTERS'",
        'curl -H "x: bearer SECRET" https://host',
        "GET /\r\nx: Bearer SECRET \r\nHost: h",
        json.dumps({"body": json.dumps({"x": "Bearer SECRET"})}),
        'x = "Bearer SECRET"',
        "Bearer SECRET",
        "use Bearer SECRET12345 here",
        "postgres://user:SECRET@host/db",
        "https://host/path?page_token=1&access_token=SECRET&q=1",
        "OPENAI_API_KEY=SECRET",
        repr(str({"password": "SECRET", "note": "it's"})),  # as CUGA shows a variable to the model
        '{"password": "SECRET',  # cut by somebody else: the quote has no end
        'password = """SECRET\n"SECRET',
        '{\\"password\\": \\"SECRET',
        "GET /\nCookie: a=1; SECRET=SECRET; b=\"SECRET\"\nHost: h",
        "curl -H 'Set-Cookie: id=1; x=SECRET, y=SECRET'",
        json.dumps({"credentials": {"user": "SECRET", "more": [{"pin": "SECRET}"}, "SECRET"]}, "q": 1}),
        str({"api_key": ["SECRET", "SECRET"]}),
        json.dumps({"body": json.dumps({"credentials": {"pin": "SECRET"}})}),
        '{"credentials": {"user": "x", "pin": "SECRET',
        '{"credentials": ' + '{"a": ' * 20 + '"SECRET"' + "}" * 21,
    ],
)
def test_credentials_in_text(text):
    hidden = redact_text(text)
    assert "SECRET" not in hidden and "***" in hidden, hidden
    assert redact_text(hidden) == hidden  # CUGA's exporter cleans once more


@pytest.mark.parametrize(
    "text",
    [
        "password=None",
        "the bearer certificates",
        "the bearer of this letter",
        "Note: bearer of this letter",
        "https://host:80/a@b",
        "time: 10:30",
        "token_count=3",
        "a@b.c",
    ],
)
def test_other_text_stays(text):
    assert redact_text(text) == text


def test_cleaning_large_values_twice_changes_nothing():
    message = {"role": "user", "parts": [{"type": "text", "content": "password=x " * MAX_WORK}]}
    schema = [{"parameters": {"properties": {"password": {"type": "string"}}}}]
    large = [clean(message), clean_newest([message] * 3), clean({str(i): "pwd=x" for i in range(100_000)})]
    cut = [clean("y" * i + " api_key='SECRET'", 256) for i in range(220, 256)]
    for once in large + [clean("x" * 2 * MAX_WORK), clean(["y" * 300], 256), *cut]:
        assert clean_again(once) == once
    assert clean_again(clean(schema, schemas=True), schemas=True) == schema


def test_what_follows_a_hidden_value_stays():
    text = json.dumps(
        {"credentials": {"a": {"b": "SECRET"}}, "log": "Cookie: a=SECRET; b=SECRET\nHost: h", "q": 1}
    )
    assert redact_text(text) == '{"credentials": ***, "log": "Cookie: ***\\nHost: h", "q": 1}'


def test_long_text_is_redacted_in_linear_time():
    import time

    started = time.perf_counter()
    parts = (
        "a",
        "api_key=",
        'api_key="',
        "x_",
        "://",
        "Bearer a",
        ": Bearer a",
        "password: a",
        "token: a | ",
        "password: a[  ",
        ":  ",
        "token: ",
        "secret",
        "\\",
        "cookie:",
        "cookie: ",
    )
    parts += ('credentials:{', 'credentials:{"a":', "secret:[", "secret:{'")
    for part in parts:
        redact_text(part * 30_000)
        redact_text('password=\\"' + part * 100_000)
        redact_text("credentials={" + part * 100_000)
    assert time.perf_counter() - started < 5


def test_values_become_plain_data():
    from pydantic import BaseModel

    class Model(BaseModel):
        password: str
        number: int

    class Odd:
        def __str__(self):
            return "odd"

    loop = []
    loop.append(loop)
    value = {"m": Model(password="SECRET", number=1), "big": 2**70, "raw": b"abc", 3: (Odd(), None, 1.5)}
    assert clean(value) == {
        "m": {"password": "***", "number": 1},
        "big": str(2**70),
        "raw": "<3 bytes>",
        "3": ["odd", None, 1.5],
    }
    assert "..." in str(clean(loop))
    assert clean({"password": None, "secret": False}) == {"password": None, "secret": False}
    assert clean("\ud800") == "?"  # the exporter cannot encode it


def test_a_parameter_named_password_keeps_its_schema():
    schema = {"password": {"type": "string", "default": "SECRET"}, "q": {"type": "string", "default": "x"}}
    tools = [{"name": "login", "parameters": {"properties": schema, "password": "SECRET"}}]
    properties = {"password": {"type": "string"}, "q": {"type": "string", "default": "x"}}
    expected = [{"name": "login", "parameters": {"properties": properties, "password": "***"}}]
    assert clean(tools, schemas=True) == expected
    assert "SECRET" not in str(clean(tools))


def test_pydantic_fields_that_are_excluded_stay_out():
    from pydantic import BaseModel, Field, SecretStr

    class Model(BaseModel):
        hidden: str = Field("SECRET", exclude=True)
        pin: SecretStr = SecretStr("SECRET")

    assert "SECRET" not in str(clean(Model())) and "hidden" not in clean(Model())


def _tree(children: int) -> dict:
    root = {"name": "root", "children": []}
    for i in range(children):
        root["children"].append({"name": str(i), "parent": root, "siblings": root["children"]})
    return root


@pytest.mark.parametrize(
    "value",
    [
        _tree(3000),
        [{"id": i, "name": "x"} for i in range(1_000_000)],
        {f"key{i}": i for i in range(1_000_000)},
        "password: x " * 2_000_000,
        "x" * 20_000_000,
        ["y " * 400_000] * 10,
    ],
    ids=["links to the parent", "rows", "keys", "text", "one word", "texts"],
)
def test_the_work_for_one_value_has_a_limit(value):
    import time

    started = time.perf_counter()
    cleaned = str(clean(value))
    assert time.perf_counter() - started < 1  # about 0.1 s; CI machines are slower
    assert TOO_LARGE in cleaned or "..." in cleaned
    assert len(cleaned) < 3 * MAX_WORK


def test_a_large_value_keeps_its_start_and_its_name():
    cleaned = clean({"stdout": "TEXT " * 200_000, "code": 0})
    assert cleaned["stdout"].startswith("TEXT TEXT") and cleaned["stdout"].endswith(TOO_LARGE)
    assert len(cleaned["stdout"]) > 0.9 * MAX_WORK and cleaned[TOO_LARGE] == TOO_LARGE
    assert clean({TOO_LARGE: "mine", "text": "x " * MAX_WORK, "more": 1})[TOO_LARGE] == "mine"
    for text in ("QUJD" * 200_000, "\u4e2d\u6587" * 400_000):  # no spaces
        cleaned = clean(text)
        assert cleaned.startswith(text[: MAX_WORK // 2]) and cleaned.endswith(TOO_LARGE)


def test_the_marker_shows_what_is_missing_at_the_exact_limit():
    text = "x" * (MAX_WORK - 20)  # the list and the text count 10 each
    assert clean([text]) == [text]
    assert clean([text, "more"]) == [text, TOO_LARGE]
    assert clean([text + "y"]) == [text + TOO_LARGE]


def _said(messages: list) -> list[str]:
    return [message["parts"][0]["content"] for message in messages]


def test_the_newest_messages_stay():
    def message(text):
        return {"role": "user", "parts": [{"type": "text", "content": text}]}

    short = [message(str(i)) for i in range(50)]
    assert clean_newest(short) == short and clean_newest([]) == []
    said = _said(clean_newest([message(f"{i} " + "x" * 9_000) for i in range(200)]))
    assert said[0] == TOO_LARGE and said[-1].startswith("199 ") and len(said) < 70
    assert [text.split()[0] for text in said[1:]] == [str(i) for i in range(201 - len(said), 200)]
    # A large answer of a tool does not push out the question before it.
    said = _said(
        clean_newest([message("old " * MAX_WORK), message("question"), message("result " * MAX_WORK)])
    )
    assert said[-2] == "question" and said[-1].endswith(TOO_LARGE) and said[0].endswith(TOO_LARGE)


@pytest.mark.parametrize(
    "secret",
    [
        "password='SECRET SECRET'",
        "postgres://user:SECRET@host",
        '{"token":"SECRET","a":1}',
        "Bearer SECRET12345",
        "Cookie: a=1; b=SECRET",
        '{"credentials": {"a": 1, "pin": "SECRET"}}',
        json.dumps({"body": json.dumps({"password": "SECRET"})}),
    ],
)
def test_the_limit_does_not_leave_half_a_credential(monkeypatch, secret):
    monkeypatch.setattr(redaction, "MAX_WORK", 200)
    for before in range(110, 188):
        for text in ("x" * before, "x " * (before // 2)):  # also a text without spaces
            cleaned = clean(text + "," + secret + "tail" * 100)
            assert cleaned.startswith(text) and cleaned.endswith(TOO_LARGE)
            assert not re.search("S(E|$)", cleaned.removesuffix(TOO_LARGE)), cleaned


def test_the_cut_comes_after_the_redaction():
    # Cut first, the end of the quoted value is gone and the rest of it would stay.
    text = 'x api_key="' + "SECRET" * 100 + '"'
    assert clean([text], 256) == ['x api_key="***"']
    assert clean(["y" * 300], 256) == ["y" * 242 + "...[truncated]"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Basic SECRET=\r\nHost: h", "Authorization: ***\r\nHost: h"),
        ("Authorization: SECRET=\r\nHost: h", "Authorization: ***\r\nHost: h"),
        ("Authorization: SECRET==\nHost: h", "Authorization: ***\nHost: h"),
        ("password: SECRET user=bob", "password: *** user=bob"),
        ("password: SECRET\nuser = bob", "password: ***\nuser = bob"),
        ("Authorization: Bearer SECRET api_key=SECRET", "Authorization: *** api_key=***"),
        ("token: SECRET=SECRET, q=1", "token: ***, q=1"),
        # Python: the type stays when it is one.
        ('password: str = "SECRET"', 'password: str = "***"'),
        ('api_key: str | None = "SECRET"', 'api_key: str | None = "***"'),
        ('token: typing.Optional[str]="SECRET"', 'token: typing.Optional[str]="***"'),
        ('password: Password = "SECRET"', "password: ***"),
        ("password: str = None", "password: str = None"),
        ("password: SECRET=None", "password: ***"),
        ("token: SECRET = true", "token: ***"),
        ("api_key: SECRET=null&x=1", "api_key: ***&x=1"),
    ],
)
def test_a_value_that_looks_like_a_type(text, expected):
    assert redact_text(text) == expected
    assert redact_text(expected) == expected


def test_a_text_that_another_library_cut_is_cleaned():
    # It ends like a text that CUGA cut, but it was never cleaned.
    for marker in (TOO_LARGE, "...[truncated]"):
        for size in (0, 300):
            found = clean_again("password=SECRET x " + "y" * 400 + marker, size)
            assert found.startswith("password=*** x ") and found.endswith(
                marker if not size else "...[truncated]"
            )
            assert not size or len(found) <= size
        # As in any other text: a cut login, a character that cannot be exported, and the limit.
        assert clean_again("see https://user:SECRET" + marker) == "see https://***" + marker
        assert clean_again("a\ud800" + marker) == "a?" + marker
        found = clean_again("y" * 3 * MAX_WORK + marker)
        assert len(found) < 2 * MAX_WORK + 50 and found.endswith(TOO_LARGE)
