"""secrets.mode chooses where secrets are read from."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

import cuga.config as config
from cuga.backend.secrets import secret_resolver
from cuga.backend.secrets.backends.db_backend import DbBackend, EnvOverrideBackend
from cuga.backend.secrets.backends.env_backend import EnvBackend
from cuga.backend.secrets.backends.vault_backend import VaultBackend


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("env", [EnvBackend]),  # env vars only, even with Vault reachable
        ("local", [VaultBackend, EnvOverrideBackend, DbBackend, EnvBackend]),
    ],
)
def test_resolver_backends_follow_the_mode(monkeypatch, mode, expected):
    monkeypatch.setattr(config.settings.secrets, "mode", mode)
    monkeypatch.setattr(config.settings.secrets, "db_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(VaultBackend, "available", lambda self: True)
    monkeypatch.setattr("cuga.backend.secrets.backends.aws_backend.AwsBackend.available", lambda self: False)
    assert [type(b) for b in secret_resolver._active_backends()] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("key", "value", "mode", "env", "expected", "warns"),
    [
        ("db_encryption_key", "env://R1_KEY", "env", {"R1_KEY": "fernet"}, "fernet", False),
        ("db_encryption_key", "db://name", "local", {}, None, True),
        (
            "db_encryption_key",
            "env://R1_A",
            "env",
            {"R1_A": "env://R1_B"},
            None,
            True,
        ),  # still env:// after 2 hops
        (
            "db_encryption_key",
            "vault://cuga/key",
            "env",
            {},
            None,
            True,
        ),  # env mode does not resolve vault://
        ("db_encryption_key", "vault://cuga/key", "vault", {}, "from-vault", False),
        ("vault_token", "the-token", "env", {}, "the-token", False),
    ],
)
def test_keys_read_the_secrets_settings(monkeypatch, key, value, mode, env, expected, warns):
    from loguru import logger

    from cuga.backend.secrets import keys

    for name, env_value in env.items():
        monkeypatch.setenv(name, env_value)
    monkeypatch.setattr(config.settings.secrets, "mode", mode)
    monkeypatch.setattr(config.settings.secrets, key, value)
    monkeypatch.setattr(keys, "_resolved_references", {})
    vault_calls = []
    monkeypatch.setattr(VaultBackend, "__init__", lambda self: None)
    monkeypatch.setattr(VaultBackend, "available", lambda self: True)
    monkeypatch.setattr(VaultBackend, "get", lambda self, path: vault_calls.append(path) or "from-vault")
    warnings = []
    sink = logger.add(lambda m: warnings.append(m), level="WARNING")
    try:
        result = keys.vault_token() if key == "vault_token" else keys.db_encryption_key()
        if expected == "from-vault":
            assert keys.db_encryption_key() == expected  # the second call is served from the cache
    finally:
        logger.remove(sink)
    assert result == expected
    assert bool(warnings) == warns
    assert vault_calls == (["cuga/key"] if expected == "from-vault" else [])


class _UnreadableSettings:
    @property
    def secrets(self):
        raise RuntimeError("settings failed to load")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failure", "expected_vault_calls", "expected_warnings"),
    [
        # The backend failure is not cached: the second call tries Vault again.
        ("backend_raises", ["cuga/key", "cuga/key"], ["the vault backend failed (RuntimeError)"] * 2),
        # settings.secrets cannot be read: the key is unset, and the warning is logged once.
        ("settings_unreadable", [], ["Could not read settings.secrets (RuntimeError)"]),
    ],
)
def test_keys_failures_leave_the_key_unset(monkeypatch, failure, expected_vault_calls, expected_warnings):
    from loguru import logger

    from cuga.backend.secrets import keys

    monkeypatch.setattr(config.settings.secrets, "mode", "vault")
    monkeypatch.setattr(config.settings.secrets, "db_encryption_key", "vault://cuga/key")
    monkeypatch.setattr(keys, "_resolved_references", {})
    monkeypatch.setattr(keys, "_settings_error_logged", False)
    vault_calls = []

    def failing_get(self, path):
        vault_calls.append(path)
        raise RuntimeError("vault is down")

    monkeypatch.setattr(VaultBackend, "__init__", lambda self: None)
    monkeypatch.setattr(VaultBackend, "available", lambda self: True)
    monkeypatch.setattr(VaultBackend, "get", failing_get)
    if failure == "settings_unreadable":
        monkeypatch.setattr(config, "settings", _UnreadableSettings())
    warnings = []
    sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
    try:
        results = [keys.db_encryption_key(), keys.db_encryption_key()]
    finally:
        logger.remove(sink)
    assert results == [None, None]
    assert vault_calls == expected_vault_calls
    assert len(warnings) == len(expected_warnings)
    for message, expected in zip(warnings, expected_warnings):
        assert expected in message


@pytest.mark.unit
def test_non_env_secrets_mode_is_logged_once_per_mode(monkeypatch):
    from loguru import logger

    monkeypatch.setattr(config, "_logged_secrets_mode", [])
    messages = []
    sink = logger.add(lambda m: messages.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    try:
        for mode in ("vault", "vault", "env", "local"):
            config._log_secrets_mode({"secrets": {"mode": mode, "vault_token": "s3cr3t-token"}})
    finally:
        logger.remove(sink)
    assert [level for level, _ in messages] == ["INFO", "INFO"]
    assert "secrets.mode = 'vault'" in messages[0][1]
    assert "secrets.mode = 'local'" in messages[1][1]
    assert not any("s3cr3t-token" in text for _, text in messages)
