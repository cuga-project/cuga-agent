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
