"""Personal API keys: values live in Vault, one entry per key, under the user's own path.

Path: ``<tenant_base>/users/<user_segment>/keys/<key_id>``. The user segment is a hash of the
owner id, and ``key_id`` must be a UUID, so no part of the path comes from the client.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import uuid
from contextvars import ContextVar, Token
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

_lock = threading.Lock()
_client: Any = None
_cache: dict[tuple[str, str], tuple[float, str]] = {}
# Bumped by every write and delete of a key, so a read that started before cannot cache an old value.
_generation: dict[tuple[str, str], int] = {}

# Key owner of the signed-in user of this agent run (agent process, task-local). ``/stream``
# sets it; ``resolve_for_call`` reads it when the registry asks for a personal key.
CURRENT_OWNER: ContextVar[str | None] = ContextVar("cuga_personal_key_owner", default=None)


def set_current_owner(owner: str | None) -> Token:
    """Make the key owner available to tool calls of this run (task-local)."""
    return CURRENT_OWNER.set(owner)


def _sec() -> Any:
    from cuga.config import settings

    return getattr(settings, "secrets", None)


def _get(name: str, default: Any = None) -> Any:
    value = getattr(_sec(), name, default)
    return default if value is None else value


_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})


def _flag(value: Any) -> bool:
    """True for ``True`` or the text "true", "1", "yes" or "on" (any case); False for anything else.

    An environment variable can reach the settings as text such as "False", and ``bool("False")``
    is True, so text is compared, not converted.
    """
    if isinstance(value, bool):
        return value
    return isinstance(value, (str, int)) and str(value).strip().lower() in _TRUE_VALUES


def enabled() -> bool:
    """True when the feature flag is on and secrets run in Vault mode on a KV v2 mount.

    Keys are written, read and deleted with the KV v2 API, so a KV v1 mount turns the feature off.
    """
    mode = str(_get("mode", "") or "").strip().lower()
    kv_version = str(_get("vault_kv_version", "") or "").strip()
    return _flag(_get("personal_keys_enabled", False)) and mode == "vault" and kv_version != "1"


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


def _forget(cache_key: tuple[str, str]) -> None:
    """Drop the cached value and stop reads that are still running from caching theirs."""
    with _lock:
        _generation[cache_key] = _generation.get(cache_key, 0) + 1
        _cache.pop(cache_key, None)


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
        _forget((owner_id, key_id))

    def read(self, owner_id: str, key_id: str) -> str | None:
        path = vault_key_path(owner_id, key_id)
        cache_key = (owner_id, key_id)
        hit = _cache.get(cache_key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        with _lock:
            generation = _generation.get(cache_key, 0)
        import hvac

        try:
            resp = _with_client(
                lambda c: c.secrets.kv.v2.read_secret_version(
                    path=path, mount_point=_mount(), raise_on_deleted_version=True
                )
            )
        except hvac.exceptions.InvalidPath:
            return None
        value = ((resp or {}).get("data") or {}).get("data", {}).get("value")
        if not isinstance(value, str):
            return None
        ttl = _cache_seconds()
        if ttl > 0:
            with _lock:
                if _generation.get(cache_key, 0) == generation:
                    _cache[cache_key] = (time.monotonic() + ttl, value)
        return value

    def delete(self, owner_id: str, key_id: str) -> None:
        path = vault_key_path(owner_id, key_id)
        _forget((owner_id, key_id))
        import hvac

        try:
            _with_client(
                lambda c: c.secrets.kv.v2.delete_metadata_and_all_versions(path=path, mount_point=_mount())
            )
        except hvac.exceptions.InvalidPath:
            pass  # already gone: a retry after a partial delete must succeed


async def resolve_for_call(gateway_instance_id: str, server: str) -> str | None:
    """The current user's key value for one server of a gateway instance, or None.

    None when the feature is off, the run has no key owner, the owner bound no key to the
    server, or the key has no value in Vault. Logs the key id and the target, never the value.
    """
    if not enabled():
        return None
    owner = CURRENT_OWNER.get()
    if not owner:
        return None
    from cuga.backend.storage import personal_keys_store as store
    from cuga.config import get_tenant_id

    key_id = await store.get_bound_key_id(get_tenant_id(), owner, gateway_instance_id, server)
    if not key_id:
        return None
    value = await asyncio.to_thread(PersonalKeyVault().read, owner, key_id)
    if not value:
        logger.warning(
            "Personal key {} bound to gateway instance {} server {} has no value in Vault",
            key_id,
            gateway_instance_id,
            server,
        )
        return None
    logger.info("Personal key {} used for gateway instance {} server {}", key_id, gateway_instance_id, server)
    return value


# Limits of the self-service API.
MAX_VALUE_BYTES = 8192
MAX_DESCRIPTION_CHARS = 256
# Match with ``re.fullmatch``: with ``re.match`` the ``$`` also accepts a trailing newline.
NAME_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"

# Never accepted from a client of the proxy: only the agent process sets them, after its own lookup.
# ``personal_key_absent`` and ``personal_key_sandbox`` are kept: the Docker/E2B sandbox sends them.
# They never add a key; they only select the shared key or the "key required" result and its text.
CLIENT_HEADERS_TO_DROP = frozenset({"x-upstream-authorization"})
CLIENT_BODY_FIELDS_TO_DROP = ("personal_key", "personal_key_target")


def strip_client_personal_key(headers: dict[str, str], body: bytes) -> tuple[dict[str, str], bytes]:
    """Drop the upstream key header and personal key body fields from a request to forward.

    Used by the ``/functions/call`` proxy so a client cannot choose the key that is sent upstream.
    The body is changed only when it is a JSON object that has one of the fields; then the stale
    ``content-length`` header is dropped too.
    """
    import json

    clean = {k: v for k, v in headers.items() if k.strip().lower() not in CLIENT_HEADERS_TO_DROP}
    try:
        data = json.loads(body) if body else None
    except (ValueError, UnicodeDecodeError):
        return clean, body
    if not isinstance(data, dict) or not any(f in data for f in CLIENT_BODY_FIELDS_TO_DROP):
        return clean, body
    for field in CLIENT_BODY_FIELDS_TO_DROP:
        data.pop(field, None)
    clean = {k: v for k, v in clean.items() if k.lower() != "content-length"}
    return clean, json.dumps(data).encode("utf-8")


def _add_targets(found: dict[tuple[str, str], dict[str, Any]], agent_id: str, config: Any) -> None:
    """Add the servers of one agent config whose credential is a personal key to ``found``."""
    from cuga.backend.tools_env.registry import mcp_gateway

    wanted = (mcp_gateway.CREDENTIAL_PERSONAL, mcp_gateway.CREDENTIAL_PERSONAL_OR_SHARED)
    for tool in (config or {}).get("tools") or []:
        gateway = tool.get("gateway") if isinstance(tool, dict) else None
        if not isinstance(gateway, dict):
            continue
        servers = [s for s in mcp_gateway.gateway_servers(gateway) if s["credential"] in wanted]
        if not servers:
            continue
        try:
            instance = mcp_gateway.parse_instance_url(str(gateway.get("instance_url") or ""))
        except ValueError:
            continue
        host = urlsplit(instance.base_url).hostname or ""
        for entry in servers:
            item = found.setdefault(
                (instance.instance_id, entry["name"]),
                {
                    "gateway_instance_id": instance.instance_id,
                    "gateway_host": host,
                    "server": entry["name"],
                    "credential": entry["credential"],
                    "agents": [],
                },
            )
            if agent_id not in item["agents"]:
                item["agents"].append(agent_id)


async def available_targets(*, include_drafts: bool = False) -> list[dict[str, Any]]:
    """Servers that need a personal key in the agents of this CUGA instance.

    Reads each agent's published config, and with ``include_drafts`` also its draft (for callers
    with manage access, so they can bind a key before they publish). One entry per
    ``(gateway_instance_id, server)`` whose credential is ``personal`` or ``personal_or_shared``,
    with the ids of the agents that use it. Entries whose instance URL is invalid or not allowed
    are skipped (the registry skips them too).
    """
    from cuga.backend.server import config_store

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for agent in await config_store.list_agents_with_configs():
        agent_id = agent["agent_id"]
        config, _version = await config_store.load_config(None, agent_id)
        _add_targets(found, agent_id, config)
        if include_drafts:
            _add_targets(found, agent_id, await config_store.load_draft(agent_id))
    return [found[k] for k in sorted(found)]
