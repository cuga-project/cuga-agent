"""secrets.mode = env | local | vault, and the encryption key and Vault token read through settings."""

from __future__ import annotations

import asyncio

import pytest
from cryptography.fernet import Fernet

import cuga.config as config
from cuga.backend.events import oauth
from cuga.backend.llm.models import llm_override_for_config
from cuga.backend.secrets import keys, secret_resolver
from cuga.backend.secrets.backends import vault_backend
from cuga.backend.secrets.backends.db_backend import DbBackend, EnvOverrideBackend
from cuga.backend.secrets.backends.env_backend import EnvBackend
from cuga.backend.secrets.backends.vault_backend import VaultBackend
from cuga.backend.server import secrets_routes
from cuga.backend.server.auth import gateway_tokens
from cuga.backend.storage import secrets_store

pytestmark = pytest.mark.unit


@pytest.fixture
def secrets(monkeypatch):
    """Set ``settings.secrets`` keys for one test."""

    def put(**values):
        for key, value in values.items():
            monkeypatch.setattr(config.settings.secrets, key, value)

    return put


def _backend_types(monkeypatch, *, vault: bool) -> list[type]:
    monkeypatch.setattr(VaultBackend, "available", lambda self: vault)
    return [type(b) for b in secret_resolver._active_backends()]


# --- truth table (DEVPLAN 4.3): force_env=true is mode env; force_env=false keeps local/vault ---


@pytest.mark.parametrize(
    ("mode", "vault", "expected"),
    [
        ("env", True, [EnvBackend]),  # env vars only, even with Vault and the DB store reachable
        ("local", False, [EnvOverrideBackend, DbBackend, EnvBackend]),
        ("local", True, [VaultBackend, EnvOverrideBackend, DbBackend, EnvBackend]),
        ("vault", True, [VaultBackend, EnvBackend]),
        ("vault", False, [EnvBackend]),
    ],
)
def test_resolver_backends_follow_the_mode(monkeypatch, secrets, mode, vault, expected):
    secrets(mode=mode, db_encryption_key=Fernet.generate_key().decode())
    monkeypatch.setattr("cuga.backend.secrets.backends.aws_backend.AwsBackend.available", lambda self: False)
    assert _backend_types(monkeypatch, vault=vault) == expected


@pytest.mark.parametrize(
    ("mode", "override"), [("env", None), ("local", {"model": "m"}), ("vault", {"model": "m"})]
)
def test_run_llm_override_is_off_only_in_env_mode(secrets, mode, override):
    secrets(mode=mode)
    assert llm_override_for_config({"model": "m"}) == override


@pytest.mark.parametrize("mode", ["env", "local", "vault"])
def test_secrets_config_still_reports_force_env(secrets, mode):
    secrets(mode=mode)
    assert asyncio.run(secrets_routes.get_secrets_config()) == {"mode": mode, "force_env": mode == "env"}


@pytest.mark.parametrize(("mode", "env_listed"), [("env", True), ("local", True), ("vault", False)])
def test_listing_secrets_shows_env_items_outside_vault_mode(monkeypatch, secrets, mode, env_listed):
    secrets(mode=mode)
    monkeypatch.setattr(VaultBackend, "available", lambda self: False)
    monkeypatch.setattr(
        "cuga.backend.secrets.seed._build_seed_map", lambda: {"MY_TEST_API_KEY": "my-test-api-key"}
    )
    monkeypatch.setenv("MY_TEST_API_KEY", "value")

    async def no_db_items(agent_id=None):
        return []

    monkeypatch.setattr(secrets_store, "list_secrets", no_db_items)
    body = asyncio.run(secrets_routes.list_secrets(agent_id=None, current_user=None))
    assert body["force_env"] is (mode == "env") and body["mode"] == mode
    assert [s["id"] for s in body["secrets"]] == (["my-test-api-key"] if env_listed else [])


# --- one encryption key for the store, the IdP cookie, the seed and the events OAuth store ---


def test_every_reader_uses_the_configured_key(cfg):
    other, default = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    cfg.load('[secrets]\ndb_encryption_key = "env://OTHER_KEY"\n', OTHER_KEY=other, CUGA_SECRET_KEY=default)
    token = Fernet(other.encode()).encrypt(b"x")
    assert secrets_store._fernet().decrypt(token) == b"x"
    assert gateway_tokens._fernet().decrypt(token) == b"x"
    assert oauth._fernet().decrypt(token) == b"x"
    cookie = gateway_tokens.encode_idp_cookie("idp", "session")
    assert Fernet(other.encode()).decrypt(cookie.encode())
    store = oauth.OAuthAppStore(":memory:")
    store.set("t1", "box", "cid", "client-secret")
    at_rest = store._db.execute("SELECT client_secret FROM oauth_app").fetchone()[0]
    assert Fernet(other.encode()).decrypt(at_rest.removeprefix("fernet:").encode()) == b"client-secret"


def test_seed_runs_with_the_configured_key_only(cfg):
    seeded: list[str] = []

    async def get_secret(slug):
        return None

    async def set_secret(slug, value, **_meta):
        seeded.append(slug)

    cfg.mp.setattr(secrets_store, "get_secret", get_secret)
    cfg.mp.setattr(secrets_store, "set_secret", set_secret)
    cfg.mp.setattr(
        "cuga.backend.secrets.seed._build_seed_map", lambda: {"MY_TEST_API_KEY": "my-test-api-key"}
    )
    from cuga.backend.secrets.seed import seed_secrets_from_env

    cfg.load('[secrets]\ndb_encryption_key = "env://OTHER_KEY"\n', MY_TEST_API_KEY="v", CUGA_SECRET_KEY="")
    asyncio.run(seed_secrets_from_env())
    assert seeded == []  # OTHER_KEY is unset: no key, even though CUGA_SECRET_KEY could be
    cfg.load(OTHER_KEY=Fernet.generate_key().decode())
    asyncio.run(seed_secrets_from_env())
    assert seeded == ["my-test-api-key"]


def test_missing_key_keeps_each_readers_failure_mode(secrets):
    secrets(db_encryption_key=None)
    assert secrets_store._fernet() is None
    assert asyncio.run(secrets_store.get_secret("anything")) is None
    with pytest.raises(RuntimeError, match="db_encryption_key"):
        asyncio.run(secrets_store.set_secret("anything", "v"))
    assert not gateway_tokens.user_tokens_available()
    assert oauth._fernet() is None
    secrets(db_encryption_key="not-a-fernet-key")
    assert secrets_store._fernet() is None and oauth._fernet() is None


@pytest.mark.parametrize(
    ("mode", "ref", "resolved"),
    [
        ("local", "vault://cuga/key#value", True),
        ("vault", "vault://cuga/key#value", True),
        ("env", "vault://cuga/key#value", False),  # env mode never asks Vault
        ("local", "db://cuga-key", False),  # the DB store cannot hold its own key
    ],
)
def test_a_key_reference_is_resolved_by_the_allowed_backend(monkeypatch, secrets, mode, ref, resolved):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(VaultBackend, "available", lambda self: True)
    monkeypatch.setattr(
        VaultBackend, "get", lambda self, path, **_: key if path == "cuga/key#value" else None
    )
    secrets(mode=mode, db_encryption_key=ref)
    assert keys.db_encryption_key() == (key if resolved else None)
    assert (secrets_store._fernet() is not None) is resolved


def test_an_unresolved_env_default_is_read_from_env(monkeypatch, secrets):
    secrets(db_encryption_key="env://MY_TEST_KEY", vault_token="env://MY_TEST_TOKEN")
    monkeypatch.setenv("MY_TEST_KEY", " k ")
    monkeypatch.setenv("MY_TEST_TOKEN", "t")
    assert (keys.db_encryption_key(), keys.vault_token()) == ("k", "t")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("setting", "env", "expected_text"),
    [
        # After _setting follows the env var, the value is still env://: say so, not "secrets.mode".
        ("env://MY_TEST_KEY", {"MY_TEST_KEY": "env://OTHER_KEY", "OTHER_KEY": "k"}, "still an env://"),
        ("env://not a name", {}, "not a valid env:// reference"),
    ],
)
def test_an_env_reference_key_warns_what_is_wrong(monkeypatch, secrets, setting, env, expected_text):
    warnings: list[str] = []
    monkeypatch.setattr(keys.logger, "warning", lambda message, *args: warnings.append(message.format(*args)))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    secrets(mode="local", db_encryption_key=setting)
    assert keys.db_encryption_key() is None
    assert len(warnings) == 1
    assert expected_text in warnings[0]
    assert "secrets.mode" not in warnings[0]
    assert "OTHER_KEY" not in warnings[0]


@pytest.mark.unit
def test_a_real_load_follows_two_env_references_for_the_key(cfg, logged):
    """The load resolves env://CUGA_SECRET_KEY; db_encryption_key() follows one more env:// level."""
    cfg.load(CUGA_SECRET_KEY="env://T15_KEY_A", T15_KEY_A="abc")
    assert config.settings.secrets.db_encryption_key == "env://T15_KEY_A"
    assert keys.db_encryption_key() == "abc"
    # A third level is not followed: the key is unset and the warning says why.
    cfg.load(CUGA_SECRET_KEY="env://T15_KEY_A", T15_KEY_A="env://T15_KEY_B", T15_KEY_B="abc")
    assert config.settings.secrets.db_encryption_key == "env://T15_KEY_A"
    assert keys.db_encryption_key() is None
    warned = [m for m in logged if "secrets.db_encryption_key" in m]
    assert [m for m in warned if "still an env:// reference" in m]
    assert not [m for m in warned if "secrets.mode" in m or "abc" in m]


# --- Vault token ---


def test_vault_token_auth_uses_the_vault_token_setting(cfg, monkeypatch):
    seen: list[str | None] = []

    class Client:
        def __init__(self, url, token=None, verify=True):
            seen.append(token)

        def is_authenticated(self):
            return True

    monkeypatch.setattr("hvac.Client", Client)
    local = '[secrets]\nvault_addr = "http://vault.test:8200"\nvault_auth_method = "token"\n'
    cfg.load(
        local + 'vault_token = "env://MY_VAULT_TOKEN"\n', MY_VAULT_TOKEN="from-setting", VAULT_TOKEN="ignored"
    )
    assert vault_backend._get_client() is not None and seen == ["from-setting"]
    cfg.mp.delenv("MY_VAULT_TOKEN")
    cfg.load()
    assert vault_backend._get_client() is None and seen == ["from-setting"]  # no token: no client
