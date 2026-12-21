"""The DB encryption key and the Vault token, read through ``settings.secrets``.

``secrets.db_encryption_key`` (shipped ``env://CUGA_SECRET_KEY``) is the one source of CUGA's Fernet
key: the DB secrets store, the encrypted IdP cookie, the secrets seed and the events OAuth store all
read it here, so they always use the same key. ``secrets.vault_token`` (shipped ``env://VAULT_TOKEN``)
is the Vault token for ``vault_auth_method = "token"``.

Values are never logged.
"""

from __future__ import annotations

import os
from typing import Any

from loguru import logger


_settings_error_logged = False
# Resolved vault:// and aws:// keys, by reference: each resolution builds a backend and logs in.
# secrets.mode is still checked on every call; failures are not cached, so the next call tries again.
_resolved_references: dict[str, str] = {}


def _secrets_settings() -> Any:
    global _settings_error_logged
    try:
        from cuga.config import settings

        return getattr(settings, "secrets", None)
    except Exception as e:
        if not _settings_error_logged:
            _settings_error_logged = True
            logger.warning(
                "Could not read settings.secrets ({}); the key and token are unset", type(e).__name__
            )
        return None


def _setting(key: str) -> str | None:
    """The setting's value; an ``env://NAME`` value the load did not resolve is read from env."""
    sec = _secrets_settings()
    value = getattr(sec, key, None) if sec is not None else None
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    from cuga.config_refs import env_reference_name

    name = env_reference_name(text)
    if name:
        return (os.environ.get(name) or "").strip() or None
    return text


def _resolve_key_reference(value: str) -> str | None:
    """Resolve a ``vault://`` or ``aws://`` key reference with the backends ``secrets.mode`` allows.

    The backends are called directly, not through ``resolve_secret``: its DB backend needs this key.
    """
    from cuga.backend.secrets.secret_resolver import parse_ref

    scheme, path = parse_ref(value)
    sec = _secrets_settings()
    mode = getattr(sec, "mode", "env") if sec is not None else "env"
    if scheme == "db":
        logger.warning("secrets.db_encryption_key cannot be a db:// reference: the DB store needs the key")
        return None
    if scheme == "env":
        from cuga.config_refs import env_reference_name

        if env_reference_name(value) is None:
            logger.warning(
                "secrets.db_encryption_key is not a valid env:// reference: "
                "write env://NAME with an env var name (letters, digits and underscores)"
            )
        else:
            # The load resolves the setting's env:// reference and _setting follows one more,
            # so this value is a third env:// reference, which is not followed.
            logger.warning(
                "secrets.db_encryption_key: after following its env vars (CUGA_SECRET_KEY by default) "
                "the value is still an env:// reference; put the key itself in the env var"
            )
        return None
    allowed = {"vault": mode in ("local", "vault"), "aws": mode == "local"}
    if not allowed.get(scheme, False):
        logger.warning(
            "secrets.db_encryption_key is a {}:// reference, which secrets.mode = {!r} does not resolve",
            scheme,
            mode,
        )
        return None
    cached = _resolved_references.get(value)
    if cached is not None:
        return cached
    try:
        if scheme == "vault":
            from cuga.backend.secrets.backends.vault_backend import VaultBackend

            backend = VaultBackend()
        else:
            from cuga.backend.secrets.backends.aws_backend import AwsBackend

            backend = AwsBackend()
        if not backend.available():
            return None
        resolved = backend.get(path)
    except Exception as e:
        logger.warning("secrets.db_encryption_key: the {} backend failed ({})", scheme, type(e).__name__)
        return None
    key = (resolved or "").strip() or None
    if key is not None:
        _resolved_references[value] = key
    return key


def db_encryption_key() -> str | None:
    """CUGA's Fernet key from ``secrets.db_encryption_key``; None when it is unset.

    A ``vault://`` or ``aws://`` value is resolved; the key itself is not validated here.
    """
    value = _setting("db_encryption_key")
    if value is None or "://" not in value:
        return value  # a Fernet key is url-safe base64 and never contains "://"
    return _resolve_key_reference(value)


def vault_token() -> str | None:
    """The Vault token from ``secrets.vault_token``; None when it is unset."""
    return _setting("vault_token")
