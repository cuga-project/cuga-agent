"""Which values CUGA replaces in the content of its own spans."""

from __future__ import annotations

import json
import re

import pytest

from cuga.backend.cuga_graph.nodes.cuga_lite.reflection.write_args import describe_write_arguments
from cuga.backend.cuga_graph.state.agent_state import VariablesManager
from cuga.backend.cuga_graph.utils.context_management_utils import truncate_variables_summary
from cuga.backend.observability.otel import redaction
from cuga.backend.observability.otel.redaction import (
    MAX_WORK,
    TOO_LARGE,
    Cleaned,
    TextCache,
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
        "h['api_key'] = 'SECRET'",
        'h["a"]["Authorization"] = f"Token {x} SECRET"',
        """h['x-api-key']: str = '''SECRET\nSECRET'''""",
        json.dumps({"code": "h[\"password\"] = \"SECRET\""}),
        *(
            text
            for line in (
                "token: SECRET",
                "Cookie: a=SECRET",
                "Set-Cookie: SECRET",
                "jwt=SECRET",
                "pwd=SECRET",
            )
            for raw in (f"a\n{line}\nb", f"a\t{line}", f"a\r\n{line}\r\nb")
            for text in (json.dumps(raw), repr(raw), json.dumps(json.dumps(raw)))
        ),
        json.dumps("a\nAuthorization: Basic SECRET"),
        json.dumps("a\nBearer SECRET12345"),
        # The word after the first name is no value: it holds a name with a value of its own.
        "if not cfg['api_key']:\n    api_key = 'SECRET'",
        "if not h['token']:\n    token = \"SECRET\"\n",
        "for k in ['password']:\n    password = 'SECRET'",
        "if name in ['user', 'password']:\n    password = 'SECRET'\n    login(password=password)",
        "if not h['api_key']:\n    login(api_key='SECRET')",
        "if not api_key:\n    login(api_key='SECRET')",
        "if not token:\n    token = 'SECRET'",
        "if not token:\n    self.auth_token = 'SECRET'",
        "if not api_key:\n    api_key = 'SECRET'",
        json.dumps({"code": "if not api_key:\n    api_key = 'SECRET'"}),
        "credentials:\n  api_key: SECRET\n",
        "credentials:\n  user: bob\n  password: SECRET\n",
        "secret:\n  token: SECRET",
        "password:\ntoken: SECRET",
        "api_key=\ntoken=SECRET\n",
        "api_key:\n  SECRET\n",
        "api_key:\n  aSECRETb:cSECRETd=(SECRETe\n",
        'password="see login(api_key=) -> x"\ntoken="SECRET"',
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
        'Cookie: a="SECRET"; b=SECRET',
        'password: Cookie:\n"api_key": "SECRET"',
        "credentials: cookie:\n  api_key=\n  SECRET",
        json.dumps({"r": 'GET\nCookie: a="SECRET"; b=SECRET\nHost: x'}),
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


def _in_json(value):
    return json.dumps({"body": json.dumps(value)})


def _as_text(value):
    return value["request"]


WRITERS = [_as_text, json.dumps, repr, _in_json]


@pytest.mark.parametrize("name", ["Authorization", "proxy-authorization"])
@pytest.mark.parametrize(
    ("value", "writers"),
    [
        *(
            (f"{scheme} SECRET", WRITERS)
            for scheme in ("ApiKey", "Api-Key ", "Key", "NTLM", "MyScheme", "Basic")
        ),
        ("AWS id:SECRET1==", WRITERS),
        ("AWS4-HMAC-SHA256 Credential=SECRET/s3, SignedHeaders=host;date, Signature=SECRET", WRITERS),
        # Parameters in double quotes: not in JSON inside JSON.
        ('Digest username="bob", realm="a, b", uri="/x", nc=1, response="SECRET"', WRITERS[:3]),
        ('Digest username="o\'brien", response="SECRET"', WRITERS[:2]),  # repr writes a backslash
        ('OAuth oauth_token="SECRET", oauth_signature="SECRET"', WRITERS[:3]),
        ('Token token="SECRET", email="a@b"', WRITERS[:3]),
        ('Bearer token="SECRET"', WRITERS[:3]),
        ('Digest username="bob",\n    realm="r",\r\n    response="SECRET"', WRITERS[:1]),
    ],
)
def test_the_whole_value_of_an_authorization_header(name, value, writers):
    for write in writers:
        for end in ("", "\nHost: h", "\r\nHost: h"):
            hidden = clean(write({"request": f"GET /\n{name}: {value}{end}", "q": 1}))
            assert hidden == write({"request": f"GET /\n{name}: ***{end}", "q": 1})
            assert str(clean(str(hidden))) == hidden


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("curl -H 'Authorization: ApiKey SECRET' https://h", "curl -H 'Authorization: ***' https://h"),
        ("[Authorization: ApiKey SECRET]", "[Authorization: ***]"),
        ('Authorization: Digest a="b", response="SECRET" -> 401', "Authorization: *** -> 401"),
        ('Authorization: Digest a="b", response="SECRET', "Authorization: ***"),  # cut
        # The other patterns need these names and brackets, so the rest of the header is hidden after them.
        ("Authorization: ApiKey token: SECRET", "Authorization: *** token: ***"),
        ('Authorization: ApiKey [password="SECRET"', 'Authorization: *** [password="***"'),
        ('Authorization: Digest a=\\"password="SECRET"', 'Authorization: *** a=\\"password="***"'),
        ("Authorization: ApiKey x=\nBearer SECRET", "Authorization: ***\nBearer ***"),
        ('Authorization: ApiKey credentials={\n  "key": "SECRET"\n}', "Authorization: *** credentials=***"),
        ('Authorization: ApiKey secret=[\n  "SECRET"\n]', "Authorization: *** secret=***"),
        ('Authorization: ApiKey secret:{\n "a": "SECRET"}', "Authorization: *** secret:***"),
        ('Authorization: Digest a="b", password={"k": "SECRET"}', "Authorization: ***"),
        ('Authorization: OAuth realm="x", credentials={\n "k": "SECRET"}', "Authorization: ***"),
        (
            'Authorization: AWS4-HMAC-SHA256 token = """\nSECRET\n"""',
            'Authorization: *** token = """***"""',
        ),
        ("Authorization: Digest password=\"', 'SECRET'", "Authorization: *** password=***"),
        # Prose and logs: only the first word goes, and one that ends the line.
        ("Authorization: ApiKey is sent in a header", "Authorization: *** is sent in a header"),
        ("authorization: OAuth 2.0 is required", "authorization: *** 2.0 is required"),
        ("Authorization: ApiKey required\nnext", "Authorization: ***\nnext"),
        ("authorization: digest user=bob status=200", "authorization: *** user=bob status=200"),
        ("| Authorization: ApiKey | string |", "| Authorization: *** | string |"),
        ("def f(authorization: Header, q=1): ...", "def f(authorization: ***, q=1): ..."),
    ],
)
def test_the_text_after_an_authorization_header(text, expected):
    assert clean(text) == expected


@pytest.mark.parametrize("key", ["SECRET1=", "SECRET1==", "id:SECRET1="])
def test_the_text_after_a_key_that_ends_with_an_equals_sign(key):
    # The quote after it ends the text. It does not open the value of a parameter.
    header, hidden = f"Authorization: ApiKey {key}", "Authorization: ***"
    for value in (
        lambda h: {"h": h},
        lambda h: {"h": h, "x": 1},
        lambda h: [h, 5],
        lambda h: {"a": {"h": h}, "n": [1]},
    ):
        for write in (json.dumps, repr, _in_json, lambda v: json.dumps(v, indent=1)):
            assert clean(write(value(header))) == write(value(hidden))
    for line in (
        'curl -H "{}" https://h/path',
        "curl -H '{}' https://h",
        'curl -H "{}" "https://h" -v',
        'f("{}"); g("x")',
    ):
        assert clean(line.format(header)) == line.format(hidden)


def test_a_header_that_the_limit_cuts(monkeypatch):
    text = "Authorization: ApiKey SECRETabc and more"
    monkeypatch.setattr(redaction, "MAX_WORK", redaction._VALUE_WORK + text.index(" and"))
    assert clean(text) == "Authorization: ***" + TOO_LARGE


def test_the_rule_for_the_header_only_hides_more(monkeypatch):
    import random

    pieces = [
        "Authorization: ",
        "ApiKey ",
        "Digest ",
        "Token ",
        'a="@"',
        "a=@",
        'a=\\"@\\"',
        "password=",
        "token: ",
    ]
    pieces += [
        "credentials={",
        "secret=[",
        "}",
        "]",
        '"',
        "'",
        '\\"',
        '"""',
        ", ",
        ",\n  ",
        "\n",
        "\\n",
        " ",
        "@",
        "Bearer @",
    ]
    chosen = random.Random(4711)
    for _ in range(20_000):
        text = "Authorization: " + "".join(chosen.choices(pieces, k=chosen.randint(1, 12)))
        for i in range(text.count("@")):
            text = text.replace("@", f"SECRET{i:02}", 1)
        if not (shown := set(re.findall(r"SECRET\d\d", clean(text)))):
            continue  # nothing can be more hidden
        with monkeypatch.context() as patch:
            patch.setattr(redaction, "_AUTHORIZATION_REST", re.compile("()(?!)"))  # without the rule
            before = clean(text)
        assert shown <= set(re.findall(r"SECRET\d\d", before)), text


@pytest.mark.parametrize("write", [json.dumps, repr, _in_json])
@pytest.mark.parametrize("header", ["Cookie: a=1", 'Cookie: a="1"; b=2', "Set-Cookie: a=1; Path=/"])
def test_a_credential_in_the_field_after_a_cookie(write, header):
    key = "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----\n"
    for value in (
        {"request": f"GET /\r\n{header}", "private_key": key},
        [{"content": f"curl\n{header}"}, {"password": "x\nSECRET"}],
    ):
        hidden = redact_text(write(value))
        assert "SECRET" not in hidden and "a=" not in hidden, hidden


@pytest.mark.parametrize("name", ["Cookie", "Set-Cookie", "password: Cookie"])
@pytest.mark.parametrize(
    "cookie",
    [
        'prefs={"theme":"dark"}; sid=SECRET',
        'prefs={"a":"b","c":"d"}; sid=SECRET',
        'sid=1; prefs={"a":"b","t":"SECRET"}',
        'prefs=["a", "SECRET"]; sid=SECRET; Path=/',
        "prefs={'a': 'b', 'c': 'd'}; sid=SECRET",
        'prefs="{\\"a\\":\\"b\\",\\"c\\":1}"; sid=SECRET',
    ],
)
def test_a_cookie_that_holds_json(monkeypatch, name, cookie):
    assert clean(f"GET /\n{name}: {cookie}\nHost: h") == f"GET /\n{name}: ***\nHost: h"
    key = "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----\n"
    long_key = key.replace("SECRET", "SECRET" + "a" * 40)
    for write in (json.dumps, repr, _in_json):
        for end in ("", "\r\nHost: h"):
            for more in (
                {"after": 1},
                {"private_key": key},
                {"credentials": {"pin": key}},
                {"text": long_key},
            ):
                hidden = clean(write({"request": f"{name}: {cookie}{end}", **more}))
                assert "SECRET" not in hidden and "***" in hidden, hidden
                assert clean(str(hidden)) == hidden
    monkeypatch.setattr(redaction, "MAX_WORK", 2_000)
    cut = clean(f"{name}: {cookie}" + " x" * redaction.MAX_WORK)
    assert cut.endswith(TOO_LARGE) and "SECRET" not in cut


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
        "h['name'] = 'Bob'",
        "cache[token] = value",
        "## Token\nWhat a token is.",
        "ntoken: 5, rpwd=x",
        r"open C:\new\token.txt or C:\temp\ntokens\a.txt",
        "## Password\n- Type: string\n- Length: 8\n\nSet it on the page.",
        "for k in ['password']:\n    print(k)",
        "if not h['token']:\n    go()",
    ],
)
def test_other_text_stays(text):
    assert redact_text(text) == text


LONG = "SECRET" * 100


@pytest.mark.parametrize(
    "code",
    [
        "login(api_key='SECRET')",
        "key = 'SECRET'\nlogin(api_key=key, dbPassword=key)",
        "client.auth.login(api_key='SEC' + 'RET')",
        "login(password=\"it's SECRET\")",
        "login(password='a \"SECRET\" and it\\'s SECRET')",
        "login(password=f'{user} SECRET')",
        "login(password='{} SECRET'.format(user))",
        "login(password=f'{user}\\n SECRET')",
        "login(password=str(user, 'SECRET'))",
        "login(password=user or ('x', 'SECRET'))",
        "login(credentials={'user': 'SECRET', 'pin': ['SECRET']})",
        "login(token=[c for c in ('SECRET', user)])",
        "login(body={'user': 'u', 'password': 'SECRET'})",
        "login(body={'a': [{'b': {'api_key': 'SECRET'}}]})",
        "extra = {'api_key': 'SECRET'}\nlogin(**extra)",
        "login(**{'api_key': 'SECRET'})",
        "login({'api_key': 'SECRET'})",
        "login(Login(api_key='SECRET'))",
        "login((api_key := 'SECRET'))",
        f"login(api_key='{LONG}')",
        f"login(api_key=user + '{LONG}')",
        # The first value is cut inside a string: its quote must not pair with the one of the next value.
        f"login(body={{'user': user, 'password': '{LONG}'}}); login(api_key='SECRET')",
        "def helper(user):\n    login(api_key='SECRET')\nhelper('u')",
    ],
)
def test_credentials_in_the_arguments_that_the_review_sees(code):
    rows = describe_write_arguments(code)
    assert "SECRET" in rows and "=) -> " in rows, rows
    hidden = clean(rows)
    assert "SECRET" not in hidden and "SEC'" not in hidden and "***" in hidden, hidden
    assert str(clean(str(hidden))) == hidden


def test_the_other_arguments_that_the_review_sees_stay():
    code = "post(name='Bob', page_token='p', api_key='SECRET', secret=None, text='x')\nsend(to='Al')"
    assert clean(describe_write_arguments(code)) == (
        "post(name=) -> 'Bob'\npost(page_token=) -> 'p'\npost(api_key=) -> ***\npost(secret=) -> None\n"
        "post(text=) -> 'x'\nsend(to=) -> 'Al'"
    )
    for text in ("f(name=) -> 'Bob'", "def f(token) -> 'str'", "def f(token=None) -> str: ..."):
        assert redact_text(text) == text


class Lines:
    def __repr__(self):
        return "SECRET\nSECRET"


@pytest.mark.parametrize("length", [5000, 100])
@pytest.mark.parametrize("room", [100_000, 1200, 300])
@pytest.mark.parametrize(
    "value",
    ["SECRET", LONG * 4, "a\n\nSECRET", ["SECRET"] * 9, {"user": "SECRET" * 99, "b": ["SECRET"]}, Lines()],
    ids=["text", "long", "lines", "list", "dict", "object"],
)
def test_a_variable_with_the_name_of_a_credential(value, length, room):
    variables = VariablesManager()
    variables.add_variable(value, name="api_key", description="First line\n\nof two")
    variables.variables["api_key"].value = value  # add_variable makes a text of an object
    variables.add_variable("Bob", name="user")
    variables.add_variable("SECRET", name="token")
    summary = variables.get_variables_summary(max_length=length)
    prompt = f"**Variables**: {truncate_variables_summary(summary, room)}\n\n**Proposed code**:\nx = 1"
    hidden = clean(prompt)
    assert "SECRET" in prompt and "SECRET" not in hidden and "## api_key\n***" in hidden, hidden
    assert str(clean(str(hidden))) == hidden
    if room == 100_000:
        assert "- Value Preview: 'Bob'\n\n## token\n***\n" in hidden and hidden.endswith("x = 1"), hidden


def test_cleaning_large_values_twice_changes_nothing():
    message = {"role": "user", "parts": [{"type": "text", "content": "password=x " * MAX_WORK}]}
    schema = [{"parameters": {"properties": {"password": {"type": "string"}}}}]
    large = [clean(message), clean_newest([message] * 3), clean({str(i): "pwd=x" for i in range(100_000)})]
    cut = [clean("y" * i + " api_key='SECRET'", 256) for i in range(220, 256)]
    for once in large + [clean("x" * 2 * MAX_WORK), clean(["y" * 300], 256), *cut]:
        assert clean_again(once) == once
    assert clean_again(clean(schema, schemas=True), schemas=True) == schema


# Invented, and put together here: a scanner for secrets must not report this file.
_KEY = "SECRETab12" * 9
KNOWN_KEYS = {
    "Anthropic": "sk-" + "ant-api03-" + _KEY,
    "OpenAI": "sk-" + "proj-" + _KEY,
    "OpenAI, older": "sk-" + _KEY[:48],
    "OpenRouter": "sk-" + "or-v1-" + _KEY[:64],
    "Langfuse": "sk-" + "lf-" + "SECRETab-1234-1234-1234-SECRETab1234",
    "Groq": "gs" + "k_" + _KEY[:52],
    "GitHub": "gh" + "p_" + _KEY[:36],
    "GitHub with a JWT": "gh" + "s_123456_" + "ey" + "J" + ".".join([_KEY[:40]] * 3),
    "GitHub, fine-grained": "github" + "_pat_" + _KEY[:22] + "_" + _KEY[:59],
    "GitLab": "glp" + "at-" + _KEY[:20],
    "GitLab, no digit": "glp" + "at-abSECRETcdefghijklmn",
    "AWS": "AK" + "IA" + "SECRET2345SECRET",
    "AWS, temporary": "AS" + "IA" + "SECRET2345SECRET",
    "Google": "AI" + "za" + _KEY[:35],
    "Slack": "xo" + "xb-1234567890-" + _KEY[:24],
    "Slack, application": "xa" + "pp-1-" + _KEY[:40],
    "Stripe": "sk" + "_live_" + _KEY[:24],
    "Stripe, restricted": "rk" + "_live_" + _KEY[:24],
    "Hugging Face": "h" + "f_" + _KEY[:34],
    "JWT": "ey" + "J" + ".".join([_KEY[:20], _KEY[:40], _KEY[:43]]),
}
PRIVATE_KEYS = {
    kind: f"-----BEGIN {kind}PRIVATE"
    + f" KEY-----\n{(_KEY[:64] + chr(10)) * 3}SECRETab1=\n-----END {kind}PRIVATE"
    + " KEY-----"
    for kind in ("", "RSA ", "OPENSSH ", "ENCRYPTED ")
}


@pytest.mark.parametrize(
    "key", [*KNOWN_KEYS.values(), *PRIVATE_KEYS.values()], ids=[*KNOWN_KEYS, *PRIVATE_KEYS]
)
def test_a_key_with_a_known_format_needs_no_name(key):
    for text in (
        "{}",
        'login("{}", "Bob")',
        "The key is {}.",
        "{}, and {}",
        "https://host/a?k={}&page=2",
        '("api_key", "{}")',
        "line\n{}\nnext",
        "`{}`",
        "export X={}\nls",
    ):
        for write in (str, json.dumps, repr, _in_json):
            assert clean(write(text.format(key, key))) == write(text.format("***", "***")), text
    assert "SECRET" not in clean(f"private_key: {key}\nuser: bob")  # its first word is hidden before
    assert clean({"items": [key]}) == {"items": ["***"]}


@pytest.mark.parametrize(
    "key", [*KNOWN_KEYS.values(), *PRIVATE_KEYS.values()], ids=[*KNOWN_KEYS, *PRIVATE_KEYS]
)
def test_the_limit_does_not_show_the_start_of_a_known_key(monkeypatch, key):
    monkeypatch.setattr(redaction, "MAX_WORK", 600)
    start = min(key.index("SECRET"), 40) + 6
    for shown in range(start, len(key) + 3):
        cleaned = clean("x " * ((589 - shown) // 2) + key + "tail" * 200)
        assert cleaned.endswith(TOO_LARGE) and "SECRET" not in cleaned, (shown, cleaned[-150:])


def test_a_known_key_that_the_limit_cuts_in_a_header(monkeypatch):
    # The rule for the header sees the text before the cut key goes. Else "SECRET1|***" is no word that it knows.
    text = "Authorization: Key SECRET1|" + KNOWN_KEYS["GitHub"]
    monkeypatch.setattr(redaction, "MAX_WORK", redaction._VALUE_WORK + len(text) - 20)
    assert clean(text) == "Authorization: ***" + TOO_LARGE


@pytest.mark.parametrize(
    "text",
    [
        "the task-force, a disk-usage and sk-learn",
        "<div class='sk-toggleable__content sk-parallel-item'>",
        "sk-...",
        "Set it to " + "gh" + "p_your_token",
        "xoxb-your-slack-bot-token-here",
        "hf_hub_download and hf_transfer_is_enabled_by_default_here",
        "AKIA is a prefix, AKIAB12 too",
        "eyJhbGciOiJIUzI1NiJ9 without the other parts",
        "commit 3f786850e387550fdab836ed7e6dc881de23001b",
        "task-3f786850e387550fdab836ed7e6dc881",
        "id 550e8400-e29b-41d4-a716-446655440000",
        "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----",
        "sk-" + "admin-dashboard-user-management-panel-settings",
        "sk-" + "or-czech-translation-of-the-whole-document",
        "glp" + "at-your-personal-access-token-here",
    ],
)
def test_text_that_only_looks_like_a_known_key_stays(text):
    assert clean(text) == text


BEGIN, END = "-----BEGIN PRIVATE" + " KEY-----", "-----END PRIVATE" + " KEY-----"


@pytest.mark.parametrize("write", [str, json.dumps, repr, _in_json])
@pytest.mark.parametrize(
    "text",
    [
        f'if text.startswith("{BEGIN}"):\n    parse(text)\nassert text.endswith("{END}")\n',
        f"Put {BEGIN} first, then go on. The last line is {END}.",
        f"| {BEGIN} | start |\n| x | y |\n{END}",
        f"{BEGIN}\nThe key goes here\n{END}",
    ],
)
def test_text_between_the_marks_of_a_private_key_stays(write, text):
    assert clean(write(text)) == write(text)


def test_the_marks_of_a_private_key_in_two_fields():
    value = {"start": BEGIN, "rows": [{"id": 1, "text": "useful"}], "check": {"end": END}}
    assert json.loads(clean(json.dumps(value))) == value


def test_the_limit_after_the_first_mark_of_a_private_key(monkeypatch):
    monkeypatch.setattr(redaction, "MAX_WORK", 600)
    text = f'START = "{BEGIN}"\n' + "def f(): pass\n" * 100
    assert clean(text) == text[: 600 - redaction._VALUE_WORK] + TOO_LARGE


def test_the_parts_of_a_private_key():
    line, headers = _KEY[:64], "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,0A1B\n\n"
    for key in (
        f"{BEGIN}\n{line}\n{line}\n{END}",
        f"{BEGIN}\r\n{headers}{line}\r\nSECRETab1==\r\n{END}",
        f"{BEGIN}\n  {line}\n  SECRETab1\n  {END}",
        f"{BEGIN} {line} {END}",
        f"{BEGIN.replace(' KEY', ' KEY BLOCK')}\nVersion: GnuPG v2\n\n{line}\nSECRETab1\n=aB3d\n"
        + END.replace(" KEY", " KEY BLOCK"),
        f"{BEGIN}\nVersion: GnuPG v2.0.22 (GNU/Linux)\nComment: GPGTools - https://gpgtools.org\n\n{line}\n{END}",
        f"{BEGIN}\n{line}\n{line}",  # without its end
    ):
        for write in (str, json.dumps, repr, _in_json):
            assert clean(write(f"a {key}, b")) == write("a ***, b"), key
            assert clean(write(f"{key}\n[cut] next")) == write("***\n[cut] next"), key


@pytest.mark.parametrize("count", [1, 10, 11, 1000])
def test_a_private_key_with_many_header_lines(count):
    end = f"\n\n{_KEY[:64]}\nSECRETab1==\n{END}"
    for line in ("Comment: x\n", "Proc-Type: 4,ENCRYPTED\n", f"Comment: {BEGIN}\n", f"Comment: {BEGIN} x\n"):
        for write in (str, json.dumps, repr):
            text = write(f"{BEGIN}\n{line * count}{end}, b")
            for cleaned in (clean(text), redaction._hide_last(text, cut=True)):
                assert "SECRET" not in cleaned and _KEY[:64] not in cleaned, (line, cleaned[-200:])
    text = f"{BEGIN}\n{'Comment: x' + chr(10)}" * count + "SECRETab1"  # cut in its first line
    assert "SECRET" not in redaction._hide_last(text, cut=True)


def test_the_known_formats_only_hide_more(monkeypatch):
    import random

    pieces = [
        "Authorization: ",
        "ApiKey ",
        'Digest a="@"',
        "password=",
        "token: ",
        "credentials={",
        "secret=[",
    ]
    pieces += [
        "}",
        "]",
        '"',
        "'",
        '\\"',
        ", ",
        "\n",
        "\\n",
        " ",
        "@",
        "@",
        "@",
        "Bearer @",
        "https://u:@@h",
        "Cookie: ",
    ]
    keys = [key.replace("SECRET", "@", 1) for key in (*KNOWN_KEYS.values(), PRIVATE_KEYS[""])]
    keys = [key.replace("SECRET", "abcdef") for key in keys]
    chosen = random.Random(4711)
    for _ in range(10_000):
        text = "".join(chosen.choices(pieces + keys, k=chosen.randint(1, 10)))
        for i in range(text.count("@")):
            text = text.replace("@", f"SECRET{i:02}", 1)
        limit = chosen.choice([redaction.MAX_WORK, redaction._VALUE_WORK + chosen.randint(1, len(text))])
        with monkeypatch.context() as patch:
            patch.setattr(redaction, "MAX_WORK", limit)
            if not (shown := set(re.findall(r"SECRET\d\d", clean(text)))):
                continue  # nothing can be more hidden
            for rule in ("_KNOWN_KEY", "_CUT_KEY"):
                patch.setattr(redaction, rule, re.compile("(?!)"))
            before = clean(text)
        assert shown <= set(re.findall(r"SECRET\d\d", before)), (text, limit)


def test_what_follows_a_hidden_value_stays():
    text = json.dumps(
        {"credentials": {"a": {"b": "SECRET"}}, "log": "Cookie: a=SECRET; b=SECRET\nHost: h", "q": 1}
    )
    assert redact_text(text) == '{"credentials": ***, "log": "Cookie: ***\\nHost: h", "q": 1}'


def test_long_text_is_redacted_in_linear_time():
    from time import process_time

    def seconds(text: str) -> float:
        started = process_time()
        redaction._clean_text(text)
        redaction._hide_last(text, cut=True)
        return process_time() - started

    def is_linear(start: str, part: str, tries: list[list[float]]) -> bool:
        tries.append([seconds(start + part * count) for count in (1_000, 4_000)])
        short, long = map(min, zip(*tries))
        return long < 9 * short + 0.02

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
        "api_key=) -> ",
        "api_key=) -> \n",
        "api_key=) -> '\n",
        "api_key=) -> '''",
        "=) -> ",
        "\n## api_key\n- Type: ",
        "\n## api_key\n- Type: x\n- Value Preview: ",
        "\n- Type: ",
        "h['api_key'] ",
        "api_key:\n" + "a" * 60,
        "cookie: '",
        "cookie:\\",
        'cookie: a="b", ',
        "cookie: ***",
        "cookie: ***\\n",
        "Authorization: ",
        "Authorization: ApiKey x",
        "Authorization: ApiKey token: ",
        'Authorization: Digest a="b", ',
        'a="b", ',
        'a=\\"b\\", ',
        " ",
    )
    parts += (
        "sk-",
        "eyJ",
        "eyJaaaaaaaa.",
        "eyJaaaaaaaa-",
        "-----BEGIN PRIVATE" + " KEY-----\n",
        "*** PRIVATE KEY-----a",
        "Version:-----BEGIN PRIVATE" + " KEY-----\n",
        "Version:-----BEGIN PRIVATE" + " KEY-----\\n",
        "Version:-----BEGIN PRIVATE" + " KEY-----",
        "Proc-Type: 4-----BEGIN PRIVATE" + " KEY-----\n",
        "Version: 1\n",
        "-----BEGIN PRIVATE" + " KEY-----\n" + "a" * 32 + "\n",
        "-",
    )
    parts += ('credentials:{', 'credentials:{"a":', "secret:[", "secret:{'")
    # Four times the text takes about 4 times as long, 16 times when the work is quadratic.
    for part in parts:
        for start in (
            "",
            'password=\\"',
            "credentials={",
            "Authorization: ApiKey ",
            "Authorization: Digest ",
            'Authorization: Digest a=\\"',
        ):
            # Once is enough when it is fast. A slow one is measured again: the machine can be busy.
            tries = []
            assert any(is_linear(start, part, tries) for _ in range(3)), (start, part)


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


def test_the_schema_of_a_credential_shows_no_value_at_any_depth():
    def tools(**value):
        leaf = {"type": "string", **value}
        credentials = {
            "type": "object",
            # Parameters can have the names of keywords. These are no values.
            "properties": {"default": leaf, "properties": leaf, "password": leaf, "pin": {"items": leaf}},
        }
        properties = {
            "password": {"description": "d", "anyOf": [leaf, {"type": "null"}], **value},
            "api_key": {"allOf": [{"anyOf": [leaf]}]},
            "credentials": credentials,
            "q": {"anyOf": [{"type": "string", "default": "x", "enum": ["x"]}]},
        }
        return [{"name": "login", "parameters": {"properties": properties}}]

    for word in ("default", "example", "const"):
        cleaned = clean(tools(**{word: "SECRET"}), schemas=True)
        assert cleaned == tools() == clean_again(cleaned, schemas=True)
    for word in ("examples", "enum"):
        assert clean(tools(**{word: ["SECRET"]}), schemas=True) == tools()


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
    from time import process_time

    for _ in range(3):  # again only when it was slow: the machine can be busy
        started = process_time()
        cleaned = str(clean(value))
        if (seconds := process_time() - started) < 1:
            break
    assert seconds < 1  # about 0.1 s; CI machines are slower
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


def _without_cache(value, max_length=0):
    """What the exporter sent before texts were kept: everything cleaned at the record, and again at the export."""
    plain = json.loads(json.dumps(clean(value, max_length)))
    return clean_again(plain, max_length)


@pytest.fixture
def cleaned_characters(monkeypatch):
    count, original = [0], redaction.redact_text

    def counted(text):
        count[0] += len(text)
        return original(text)

    monkeypatch.setattr(redaction, "redact_text", counted)
    return count


FILL = "The order 4711 waits at the harbour. " * 8


@pytest.mark.parametrize(
    "text",
    [
        "api_key='SECRET'",
        'api_key=""SECRET"',  # hidden only when it is cleaned twice
        "token: ''SECRET'",
        "https://user:SECRET@host/",
        "Cookie: a=SECRET; b=SECRET",
        "Authorization: Bearer SECRET",
        '{"password": "SECRET',  # cut before its end
        "a\ud800 pwd=SECRET",
    ],
)
@pytest.mark.parametrize("max_length", [0, 300])
def test_a_kept_text_is_as_clean_as_any_other(text, max_length):
    cache = TextCache()
    for place in (text, FILL + text, text + " " + FILL, FILL + text + "\n" + FILL):
        for _ in range(3):
            once = clean([{"content": place}], max_length, cache=cache)
            sent = clean_again(once, max_length)
            assert sent == _without_cache([{"content": place}], max_length)
            assert "SECRET" not in json.dumps([once, sent]), place


def test_random_texts_are_the_same_with_and_without_the_cache():
    import random

    pieces = [
        "api_key=",
        "password: ",
        "'SECRET'",
        '"SECRET"',
        "SECRET9",
        " ",
        "\n",
        '{"token": ',
        "}",
        "[",
        "]",
    ]
    pieces += [
        "Bearer ",
        "https://u:SECRET@h/",
        "https://u:",
        "Cookie: a=",
        "note ",
        '\\"',
        "'",
        '"',
        "=",
        FILL,
    ]
    chosen, cache = random.Random(4711), TextCache()
    for _ in range(5_000):
        text = "".join(chosen.choices(pieces, k=chosen.randint(1, 9)))
        assert clean_again(clean(text, cache=cache)) == _without_cache(text), text


def test_only_a_whole_text_that_is_clean_is_not_cleaned_again():
    long = FILL + "api_key='SECRET'"
    assert type(clean(long)) is Cleaned
    # A credential on both sides of a cut: the rest of the text is not known, so it is cleaned as a cut one.
    cut = clean("x" * (MAX_WORK - 30) + " https://user:SECRETSECRETSECRET@host")
    assert type(cut) is str and "SECRET" not in cut and cut.endswith(TOO_LARGE)
    assert type(clean(long, 256)) is str
    # Whatever is done with a clean text makes another text of it.
    once = clean(long)
    changed = [
        once + " pwd=SECRET",
        once[:-3] + "SECRET",
        once.replace("***", "SECRET"),
        f"{once} pwd=SECRET",
    ]
    changed += ["pwd=SECRET ".join([once, once]), str(once).strip() + " pwd=SECRET"]
    for text in changed:
        assert type(text) is str and "SECRET" not in clean_again(text), text
    # The next message can end a credential that this one starts: each is a text of its own, with or without the cache.
    halves = [{"content": FILL + "see https://user:SEC"}, {"content": "RET@host " + FILL}]
    cache = TextCache()
    for _ in range(2):
        assert clean_again(clean_newest(halves, cache=cache)) == _without_cache(halves)


def test_a_kept_text_uses_the_limit_as_any_other():
    messages = [{"content": f"{i} " + "x" * (MAX_WORK // 4)} for i in range(6)]
    cache = TextCache()
    first = clean_newest(messages, cache=cache)
    assert clean_newest(messages, cache=cache) == first == clean_newest(messages)
    assert TOO_LARGE in json.dumps(first)


def test_a_growing_conversation_is_cleaned_in_linear_time(cleaned_characters):
    def cleaned(calls):
        cleaned_characters[0] = 0
        cache, messages = TextCache(), []
        for i in range(calls):
            messages.append({"role": "user", "content": f"{i} " + "word " * 1_000})
            clean_again(clean_newest(messages, cache=cache))
        return cleaned_characters[0]

    # The names and the few short texts of a message come again; the long texts do not.
    assert cleaned(40) < 1.5 * 40 * 5_000 and cleaned(80) < 2.5 * cleaned(40)


def test_what_is_kept_has_a_limit():
    cache = TextCache()
    cache._room = 1_000
    for i in range(10):
        text = f"{i} api_key='SECRET' " + "x" * 400
        assert cache.clean(text) == redact_text(text)
    assert sum(map(len, cache._found.values())) <= 1_000 and "SECRET" not in str(cache._found)
