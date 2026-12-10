"""Self-service API for personal API keys.

Every route takes the owner from the validated token, never from the request. Key values go to
Vault only; they are never returned, logged, or put in an error message. Request bodies are
parsed here and not by FastAPI models because the default 422 response of FastAPI echoes the
rejected input, which would return a value.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from loguru import logger

from cuga.backend.secrets import personal_keys
from cuga.backend.server.auth import require_chat_access
from cuga.backend.server.auth.dependencies import has_manage_access
from cuga.backend.server.auth.models import UserInfo
from cuga.backend.storage import personal_keys_store as store
from cuga.config import get_tenant_id

router = APIRouter(
    prefix="/api/me",
    tags=["personal-keys"],
    dependencies=[Depends(require_chat_access)],
)

_NAME_RE = re.compile(personal_keys.NAME_PATTERN)
_MAX_SERVER_CHARS = 256

_NOT_JSON = "The request body must be sent as JSON (Content-Type: application/json)"
_VAULT_WRITE_FAILED = "The key could not be saved in Vault. Try again later."
_CREATE_PARTIAL = "The key could not be saved. It may still appear in your list; delete it and try again."
_UPDATE_VALUE_FAILED = (
    "The name and description were saved, but the new value could not be saved in Vault. "
    "The key keeps its old value. Try again later."
)
_VAULT_DELETE_FAILED = "The key could not be deleted from Vault. Nothing was changed. Try again later."
_ROWS_DELETE_FAILED = "The key value was deleted, but the key could not be removed from your list. Try again."


def _vault() -> Any:
    return personal_keys.PersonalKeyVault()


async def _owner(user: Optional[UserInfo] = Depends(require_chat_access)) -> str:
    """The key owner of this request. 404 when the feature is off, 401 without a signed-in user."""
    if not personal_keys.enabled():
        raise HTTPException(status_code=404, detail="Not found")
    owner = personal_keys.owner_id(user)
    if owner is None:
        raise HTTPException(status_code=401, detail="Sign in to manage personal keys")
    return owner


def _unprocessable(message: str) -> HTTPException:
    return HTTPException(status_code=422, detail=message)


def _require_json_content_type(request: Request) -> None:
    """415 unless the Content-Type is application/json, optionally with a charset.

    A same-site HTML form can send a text/plain or form body without a CORS preflight; it must
    not be able to create a key or a binding.
    """
    media_type, *params = [
        part.strip().lower() for part in (request.headers.get("content-type") or "").split(";")
    ]
    if media_type != "application/json" or any(p and not p.startswith("charset=") for p in params):
        raise HTTPException(status_code=415, detail=_NOT_JSON)


async def _json_object(request: Request) -> dict[str, Any]:
    _require_json_content_type(request)
    try:
        data = await request.json()
    except Exception:
        raise _unprocessable("The request body must be a JSON object") from None
    if not isinstance(data, dict):
        raise _unprocessable("The request body must be a JSON object")
    return data


def _name(raw: Any) -> str:
    if not isinstance(raw, str) or not _NAME_RE.fullmatch(raw):
        raise _unprocessable("name must be 1 to 64 characters: letters, digits, '.', '_' or '-'")
    return raw


def _description(raw: Any) -> str:
    if not isinstance(raw, str) or len(raw) > personal_keys.MAX_DESCRIPTION_CHARS:
        raise _unprocessable(
            f"description must be text of at most {personal_keys.MAX_DESCRIPTION_CHARS} characters"
        )
    return raw


def _value(raw: Any) -> str:
    """The key value without surrounding whitespace. The message never contains the input."""
    if not isinstance(raw, str):
        raise _unprocessable("value must be text")
    value = raw.strip()
    if not value:
        raise _unprocessable("value must not be empty")
    if len(value.encode("utf-8")) > personal_keys.MAX_VALUE_BYTES:
        raise _unprocessable(f"value is longer than {personal_keys.MAX_VALUE_BYTES} bytes")
    from cuga.backend.tools_env.registry.mcp_gateway import valid_header_value

    # The value is sent in an HTTP header; other characters would fail at call time.
    if valid_header_value(value) is None:
        raise _unprocessable(
            "value must contain only printable ASCII characters (no line breaks or control characters)"
        )
    return value


def _target(raw: Any) -> tuple[str, str]:
    from cuga.backend.tools_env.registry.mcp_gateway import valid_instance_id

    if not isinstance(raw, dict):
        raise _unprocessable("A target needs gateway_instance_id and server")
    instance_id, server = raw.get("gateway_instance_id"), raw.get("server")
    if not isinstance(instance_id, str) or not valid_instance_id(instance_id):
        raise _unprocessable("gateway_instance_id is not valid")
    if (
        not isinstance(server, str)
        or not server.strip()
        or len(server) > _MAX_SERVER_CHARS
        or any(ord(c) < 32 for c in server)
    ):
        raise _unprocessable("server is not valid")
    return instance_id, server


def _uuid_or_404(key_id: str) -> str:
    if not _is_uuid(key_id):
        raise HTTPException(status_code=404, detail="Key not found")
    return key_id


def _item(key: dict[str, Any], targets: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": key["key_id"],
        "name": key["name"],
        "description": key["description"],
        "created_at": key["created_at"],
        "updated_at": key["updated_at"],
        "targets": [
            {"gateway_instance_id": t["gateway_instance_id"], "server": t["server"]}
            for t in targets
            if t["key_id"] == key["key_id"]
        ],
    }


async def _item_for(tenant: str, owner: str, key_id: str) -> dict[str, Any]:
    key = await store.get_key(tenant, owner, key_id)
    if key is None:
        raise HTTPException(status_code=404, detail="Key not found")
    return _item(key, await store.list_targets(tenant, owner))


async def _vault_write(owner: str, key_id: str, value: str) -> None:
    try:
        await asyncio.to_thread(_vault().write, owner, key_id, value)
    except Exception as e:
        # Log the exception type only: library messages are not guaranteed to be free of input.
        logger.error("Personal key {}: Vault write failed ({})", key_id, type(e).__name__)
        raise HTTPException(status_code=503, detail=_VAULT_WRITE_FAILED) from None


async def _vault_cleanup(owner: str, key_id: str) -> None:
    try:
        await asyncio.to_thread(_vault().delete, owner, key_id)
    except Exception as e:
        logger.error("Personal key {}: Vault cleanup failed ({})", key_id, type(e).__name__)


@router.get("/keys")
async def list_my_keys(owner: str = Depends(_owner)) -> list[dict[str, Any]]:
    tenant = get_tenant_id()
    targets = await store.list_targets(tenant, owner)
    return [_item(k, targets) for k in await store.list_keys(tenant, owner)]


@router.post("/keys", status_code=201)
async def create_my_key(request: Request, owner: str = Depends(_owner)) -> dict[str, Any]:
    data = await _json_object(request)
    name = _name(data.get("name"))
    value = _value(data.get("value"))
    description = _description(data.get("description", ""))
    raw_targets = data.get("targets", [])
    if not isinstance(raw_targets, list):
        raise _unprocessable("targets must be a list")
    targets = [_target(t) for t in raw_targets]

    tenant = get_tenant_id()
    if any(k["name"] == name for k in await store.list_keys(tenant, owner)):
        raise HTTPException(status_code=409, detail="You already have a key with this name")

    key_id = str(uuid.uuid4())
    await _vault_write(owner, key_id, value)  # Vault first: a row never points to a missing value
    try:
        await store.create_key(tenant, owner, key_id, name, description)
        for instance_id, server in targets:
            await store.bind_target(tenant, owner, instance_id, server, key_id)
    except store.KeyNameTaken:
        await _vault_cleanup(owner, key_id)
        raise HTTPException(status_code=409, detail="You already have a key with this name") from None
    except Exception as e:
        logger.error("Personal key {}: saving the key failed ({})", key_id, type(e).__name__)
        try:
            await store.delete_key(tenant, owner, key_id)
        except Exception:
            # Keep the Vault value: the row may still be listed, and then it must still work.
            logger.error("Personal key {}: removing the partial key failed", key_id)
            raise HTTPException(status_code=500, detail=_CREATE_PARTIAL) from None
        await _vault_cleanup(owner, key_id)
        raise HTTPException(status_code=500, detail="The key could not be saved") from None
    logger.info("Personal key {} created", key_id)
    return await _item_for(tenant, owner, key_id)


@router.put("/keys/{key_id}")
async def update_my_key(key_id: str, request: Request, owner: str = Depends(_owner)) -> dict[str, Any]:
    _uuid_or_404(key_id)
    data = await _json_object(request)
    name = _name(data["name"]) if "name" in data else None
    description = _description(data["description"]) if "description" in data else None
    value = _value(data["value"]) if "value" in data else None
    if name is None and description is None and value is None:
        raise _unprocessable("Send at least one of name, description or value")

    tenant = get_tenant_id()
    current = await store.get_key(tenant, owner, key_id)
    if current is None:
        raise HTTPException(status_code=404, detail="Key not found")
    if name is not None and any(
        k["name"] == name and k["key_id"] != key_id for k in await store.list_keys(tenant, owner)
    ):
        raise HTTPException(status_code=409, detail="You already have a key with this name")

    # The row first: a name conflict or a deleted key must leave the Vault value unchanged.
    try:
        updated = await store.update_key(tenant, owner, key_id, name, description)
    except store.KeyNameTaken:
        raise HTTPException(status_code=409, detail="You already have a key with this name") from None
    if not updated:
        raise HTTPException(status_code=404, detail="Key not found")
    if value is not None:
        try:
            await _vault_write(owner, key_id, value)
        except HTTPException:
            if name is None and description is None:
                raise
            raise HTTPException(status_code=503, detail=_UPDATE_VALUE_FAILED) from None
    logger.info("Personal key {} updated", key_id)
    return await _item_for(tenant, owner, key_id)


@router.delete("/keys/{key_id}", status_code=204)
async def delete_my_key(key_id: str, owner: str = Depends(_owner)) -> Response:
    _uuid_or_404(key_id)
    tenant = get_tenant_id()
    if await store.get_key(tenant, owner, key_id) is None:
        raise HTTPException(status_code=404, detail="Key not found")
    # Vault first: if it fails nothing else changes and a retry works. If the rows fail
    # afterwards, a retry still works because deleting a missing Vault path succeeds.
    try:
        await asyncio.to_thread(_vault().delete, owner, key_id)
    except Exception as e:
        logger.error("Personal key {}: Vault delete failed ({})", key_id, type(e).__name__)
        raise HTTPException(status_code=503, detail=_VAULT_DELETE_FAILED) from None
    try:
        await store.delete_key(tenant, owner, key_id)
    except Exception as e:
        logger.error("Personal key {}: deleting the rows failed ({})", key_id, type(e).__name__)
        raise HTTPException(status_code=503, detail=_ROWS_DELETE_FAILED) from None
    logger.info("Personal key {} deleted", key_id)
    return Response(status_code=204)


@router.get("/key-targets")
async def list_key_targets(
    owner: str = Depends(_owner), user: Optional[UserInfo] = Depends(require_chat_access)
) -> list[dict[str, Any]]:
    tenant = get_tenant_id()
    bound = {
        (t["gateway_instance_id"], t["server"]): t["key_id"] for t in await store.list_targets(tenant, owner)
    }
    # Users who can manage agents also see the targets of draft configs, so they can bind a key
    # before they publish. Chat-only users see the targets of published configs only.
    targets = await personal_keys.available_targets(include_drafts=has_manage_access(user))
    return [{**t, "key_id": bound.get((t["gateway_instance_id"], t["server"]))} for t in targets]


@router.put("/key-targets", status_code=204)
async def bind_key_target(request: Request, owner: str = Depends(_owner)) -> Response:
    data = await _json_object(request)
    instance_id, server = _target(data)
    key_id = data.get("key_id")
    if not isinstance(key_id, str):
        raise _unprocessable("key_id is required")
    tenant = get_tenant_id()
    # bind_target does not check ownership, so check it here.
    if not _is_uuid(key_id) or await store.get_key(tenant, owner, key_id) is None:
        raise HTTPException(status_code=404, detail="Key not found")
    await store.bind_target(tenant, owner, instance_id, server, key_id)
    logger.info("Personal key {} bound to {}/{}", key_id, instance_id, server)
    return Response(status_code=204)


@router.delete("/key-targets", status_code=204)
async def unbind_key_target(request: Request, owner: str = Depends(_owner)) -> Response:
    """Unbind a target. With ``key_id``, only while the target is still bound to that key: a target
    that was rebound to another key in the meantime stays bound (204 either way)."""
    data = await _json_object(request)
    instance_id, server = _target(data)
    key_id = data.get("key_id")
    if key_id is not None and not isinstance(key_id, str):
        raise _unprocessable("key_id must be text")
    if await store.unbind_target(get_tenant_id(), owner, instance_id, server, key_id=key_id):
        logger.info("Personal key target {}/{} unbound", instance_id, server)
    return Response(status_code=204)


def _is_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False
