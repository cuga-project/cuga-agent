"""Personal API keys: values live in Vault, one entry per key, under the user's own path.

Path: ``<tenant_base>/users/<user_segment>/keys/<key_id>``. The user segment is a hash of the
owner id, and ``key_id`` must be a UUID, so no part of the path comes from the client.
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from typing import Any

from loguru import logger

_lock = threading.Lock()
_client: Any = None
_cache: dict[tuple[str, str], tuple[float, str]] = {}


def _sec() -> Any:
    from cuga.config import settings

    return getattr(settings, "secrets", None)


def _get(name: str, default: Any = None) -> Any:
    value = getattr(_sec(), name, default)
    return default if value is None else value


def enabled() -> bool:
    """True when the feature flag is on and secrets run in Vault mode."""
    mode = str(_get("mode", "") or "").strip().lower()
    return bool(_get("personal_keys_enabled", False)) and mode == "vault"


def owner_id(user: Any) -> str | None:
    """Stable id of the key owner, from the configured token claim. None when missing or empty."""
    if user is None:
        return None
    claim = str(_get("personal_keys_owner_claim", "sub") or "sub").strip() or "sub"
    if claim == "sub":
        value = getattr(user, "sub", None)
    else:
        value = (getattr(user, "raw_claims", None) or {}).get(claim)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def user_segment(owner_id: str) -> str:
    """``u_`` plus 32 hex characters of SHA-256 of the owner id; the raw id never appears in a path."""
    return "u_" + hashlib.sha256(owner_id.encode("utf-8")).hexdigest()[:32]


def tenant_base() -> str | None:
    """Override setting, else ``vault_secret_path`` without its last segment; None if under 2 segments."""
    override = str(_get("personal_keys_vault_base", "") or "").strip().strip("/")
    if override:
        return override
    raw = str(_get("vault_secret_path", "") or "").strip().strip("/")
    mount = str(_get("vault_mount", "") or "").strip().strip("/")
    if mount and raw.startswith(mount + "/"):
        raw = raw[len(mount) + 1 :]
    parts = [p for p in raw.split("/") if p]
    if len(parts) < 2:
        return None
    return "/".join(parts[:-1])


def vault_key_path(owner_id: str, key_id: str) -> str:
    """Vault path (without mount) of one key. Raises ValueError for a non-UUID key id or no base."""
    try:
        valid = str(uuid.UUID(key_id)) == key_id
    except (ValueError, AttributeError, TypeError):
        valid = False
    if not valid:
        raise ValueError("key_id must be a canonical UUID")
    if not owner_id:
        raise ValueError("owner_id is required")
    base = tenant_base()
    if base is None:
        raise ValueError("personal keys Vault base is not configured")
    return f"{base}/users/{user_segment(owner_id)}/keys/{key_id}"


def _new_client() -> Any:
    from cuga.backend.secrets.backends.vault_backend import _get_client

    return _get_client()


def _get_cached_client(*, rebuild: bool = False) -> Any:
    global _client
    with _lock:
        if _client is None or rebuild:
            _client = _new_client()
        if _client is None:
            raise RuntimeError("Vault client is not available")
        return _client


def _mount() -> str:
    return str(_get("vault_mount", "secret") or "secret").strip() or "secret"


def _with_client(op: Any) -> Any:
    """Run ``op(client)``; on Forbidden (expired login) rebuild the client and retry once."""
    import hvac

    client = _get_cached_client()
    try:
        return op(client)
    except hvac.exceptions.Forbidden:
        logger.debug("Vault returned Forbidden for a personal key call; logging in again")
        client = _get_cached_client(rebuild=True)
        return op(client)


def _cache_seconds() -> float:
    try:
        return max(0.0, float(_get("personal_keys_cache_seconds", 60)))
    except (TypeError, ValueError):
        return 60.0


class PersonalKeyVault:
    """Reads, writes and deletes personal key values in Vault. Values are never logged."""

    def write(self, owner_id: str, key_id: str, value: str) -> None:
        path = vault_key_path(owner_id, key_id)
        _with_client(
            lambda c: c.secrets.kv.v2.create_or_update_secret(
                path=path, secret={"value": value}, mount_point=_mount()
            )
        )
        _cache.pop((owner_id, key_id), None)

    def read(self, owner_id: str, key_id: str) -> str | None:
        path = vault_key_path(owner_id, key_id)
        cache_key = (owner_id, key_id)
        hit = _cache.get(cache_key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        import hvac

        try:
            resp = _with_client(
                lambda c: c.secrets.kv.v2.read_secret_version(
                    path=path, mount_point=_mount(), raise_on_deleted_version=True
                )
            )
        except hvac.exceptions.InvalidPath:
            _cache.pop(cache_key, None)
            return None
        value = ((resp or {}).get("data") or {}).get("data", {}).get("value")
        if not isinstance(value, str):
            return None
        ttl = _cache_seconds()
        if ttl > 0:
            _cache[cache_key] = (time.monotonic() + ttl, value)
        return value

    def delete(self, owner_id: str, key_id: str) -> None:
        path = vault_key_path(owner_id, key_id)
        _cache.pop((owner_id, key_id), None)
        _with_client(
            lambda c: c.secrets.kv.v2.delete_metadata_and_all_versions(path=path, mount_point=_mount())
        )
