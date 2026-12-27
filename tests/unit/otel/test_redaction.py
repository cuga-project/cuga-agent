"""Which values CUGA replaces in the content of its own spans."""

from __future__ import annotations

import json

import pytest

from cuga.backend.observability.otel.redaction import clean, is_credential_name, redact_text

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
        "postgres://user:SECRET@host/db",
        "https://host/path?page_token=1&access_token=SECRET&q=1",
        "OPENAI_API_KEY=SECRET",
    ],
)
def test_credentials_in_text(text):
    hidden = redact_text(text)
    assert "SECRET" not in hidden and "***" in hidden, hidden


@pytest.mark.parametrize(
    "text",
    [
        "password=None",
        "the bearer certificates",
        "https://host:80/a@b",
        "time: 10:30",
        "token_count=3",
        "a@b.c",
    ],
)
def test_other_text_stays(text):
    assert redact_text(text) == text


def test_long_text_is_redacted_in_linear_time():
    import time

    started = time.perf_counter()
    for part in ("a", "api_key=", 'api_key="', "x_", "://", "Bearer a", "token: ", "secret"):
        redact_text(part * 30_000)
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


def test_the_cut_comes_after_the_redaction():
    # Cut first, the end of the quoted value is gone and the rest of it would stay.
    text = 'x api_key="' + "SECRET" * 100 + '"'
    assert clean([text], 256) == ['x api_key="***"']
    assert clean(["y" * 300], 256) == ["y" * 242 + "...[truncated]"]
