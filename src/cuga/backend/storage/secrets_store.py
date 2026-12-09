import asyncio
import json
import os
import re
import threading
from datetime import datetime
from typing import Any

from cryptography.fernet import Fernet
from loguru import logger

from cuga.backend.storage import get_storage
from cuga.config import get_service_instance_id, get_tenant_id


# How long a sync caller waits for a lookup that runs on the server's event loop.
SYNC_LOOKUP_TIMEOUT_S = 5.0

# The event loop the server runs on. The server's lifespan sets it. The config store is used on this
# loop (the SQLite store's lock, the Postgres store's pool), so a sync lookup from a worker thread
# (for example a model build in ``asyncio.to_thread``) runs here instead of on a new loop in that thread.
_server_loop: asyncio.AbstractEventLoop | None = None


def set_server_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Record the server's event loop. Call it at startup, on that loop."""
    global _server_loop
    _server_loop = loop


def clear_server_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Forget the server's event loop at shutdown. Does nothing if another loop was recorded since."""
    global _server_loop
    if _server_loop is loop:
        _server_loop = None


def _get_store():
    return get_storage().get_relational_store("config")


def _tenant_id() -> str:
    return get_tenant_id()


def _instance_id() -> str:
    return get_service_instance_id()


def _parse_tags(val: Any) -> dict[str, Any] | None:
    if val is None:
        return None
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return None
    return None


def _fernet():
    from cuga.config import settings

    sec = getattr(settings, "secrets", None)
    key_env = getattr(sec, "db_encryption_key_env", "CUGA_SECRET_KEY") if sec else "CUGA_SECRET_KEY"
    key_b64 = os.environ.get(key_env)
    if not key_b64:
        return None
    try:
        return Fernet(key_b64.encode() if isinstance(key_b64, str) else key_b64)
    except Exception:
        return None


def _is_prod(store) -> bool:
    return type(store).__name__ == "ProdRelationalStore"


def _placeholders_sqlite(sql: str) -> str:
    return sql


def _placeholders_pg(sql: str) -> str:
    i = [0]

    def repl(_):
        i[0] += 1
        return f"${i[0]}"

    return re.sub(r"\?", repl, sql)


async def ensure_schema(store) -> None:
    is_prod = _is_prod(store)
    blob_type = "BYTEA" if is_prod else "BLOB"
    json_type = "JSONB" if is_prod else "TEXT"
    await store.execute(
        f"""
        CREATE TABLE IF NOT EXISTS secrets (
            tenant_id TEXT NOT NULL DEFAULT '',
            instance_id TEXT NOT NULL DEFAULT '',
            agent_id TEXT NOT NULL DEFAULT '*',
            version TEXT NOT NULL DEFAULT '*',
            id TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            encrypted_value {blob_type} NOT NULL,
            description TEXT,
            tags {json_type},
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, instance_id, agent_id, version, id)
        )
        """
    )
    await store.commit()


async def get_secret(
    secret_id: str,
    *,
    tenant_id: str | None = None,
    instance_id: str | None = None,
    agent_id: str | None = None,
    version: str = "*",
) -> str | None:
    tenant_id = tenant_id or _tenant_id()
    instance_id = instance_id or _instance_id()
    agent_id = agent_id or "*"
    fernet = _fernet()
    if not fernet:
        logger.warning("CUGA_SECRET_KEY not set; cannot decrypt DB secrets")
        return None
    store = _get_store()
    try:
        await ensure_schema(store)
        ph = _placeholders_pg if _is_prod(store) else _placeholders_sqlite
        row = await store.fetchone(
            ph(
                "SELECT encrypted_value FROM secrets "
                "WHERE tenant_id = ? AND instance_id = ? AND agent_id = ? AND version = ? AND id = ?"
            ),
            (tenant_id, instance_id, agent_id, version, secret_id),
        )
        if not row:
            if agent_id != "*":
                row = await store.fetchone(
                    ph(
                        "SELECT encrypted_value FROM secrets "
                        "WHERE tenant_id = ? AND instance_id = ? AND agent_id = '*' AND version = ? AND id = ?"
                    ),
                    (tenant_id, instance_id, version, secret_id),
                )
            if not row:
                return None
        enc = row.get("encrypted_value") if isinstance(row, dict) else row[0]
        if enc is None:
            return None
        dec = fernet.decrypt(enc)
        return dec.decode("utf-8")
    except Exception as e:
        logger.debug("get_secret failed: {}", e)
        return None


def _get_secret_on_loop(
    loop: asyncio.AbstractEventLoop,
    secret_id: str,
    *,
    tenant_id: str | None,
    instance_id: str | None,
    agent_id: str | None,
    version: str,
) -> str | None:
    """Run the lookup on *loop*, which runs in another thread, and wait for it at most
    ``SYNC_LOOKUP_TIMEOUT_S``."""
    future = asyncio.run_coroutine_threadsafe(
        get_secret(
            secret_id, tenant_id=tenant_id, instance_id=instance_id, agent_id=agent_id, version=version
        ),
        loop,
    )
    try:
        return future.result(timeout=SYNC_LOOKUP_TIMEOUT_S)
    except TimeoutError:
        future.cancel()
        raise TimeoutError(f"get_secret_sync timed out after {SYNC_LOOKUP_TIMEOUT_S:g}s") from None


def get_secret_sync(
    secret_id: str,
    *,
    tenant_id: str | None = None,
    instance_id: str | None = None,
    agent_id: str | None = None,
    version: str = "*",
) -> str | None:
    """Read a secret from sync code.

    - On a thread that runs an event loop, the lookup runs on a side thread with its own loop, and
      the caller waits at most 5 s (it cannot wait for work on its own loop).
    - On a thread with no event loop while the server runs (a worker thread), the lookup runs on the
      server's loop, and the caller waits at most ``SYNC_LOOKUP_TIMEOUT_S``. A lookup on a new loop
      would wait forever if a request on the server's loop held the SQLite store's lock.
    - With no server loop (scripts, the CLI, tests), the lookup runs on a new loop in this thread.
    """

    async def get_then_close_pools() -> str | None:
        try:
            return await get_secret(
                secret_id, tenant_id=tenant_id, instance_id=instance_id, agent_id=agent_id, version=version
            )
        finally:
            # The read gets a loop of its own; close the pools it opened on it. A failed close must
            # not replace the value that was read: resolve_secret would skip the key saved in the UI.
            try:
                await get_storage().close_loop_pools()
            except Exception as exc:
                logger.warning("closing the storage pools after a secret read failed: {}", exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        server_loop = _server_loop
        if server_loop is not None and server_loop.is_running():
            # No loop runs in this thread, so the server's loop runs in another one: waiting is safe.
            return _get_secret_on_loop(
                server_loop,
                secret_id,
                tenant_id=tenant_id,
                instance_id=instance_id,
                agent_id=agent_id,
                version=version,
            )
        return asyncio.run(get_then_close_pools())
    result: list[Any] = [None]
    error: list[BaseException | None] = [None]
    done = threading.Event()

    def run():
        try:
            result[0] = asyncio.run(get_then_close_pools())
        except BaseException as exc:
            # Hand the error to the caller, so a failed read does not look like a timeout.
            error[0] = exc
        finally:
            done.set()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    finished = done.wait(timeout=5.0)
    if not finished:
        raise TimeoutError("get_secret_sync timed out after 5s")
    if error[0] is not None:
        raise error[0]
    return result[0]


async def set_secret(
    secret_id: str,
    value: str,
    *,
    tenant_id: str | None = None,
    instance_id: str | None = None,
    agent_id: str | None = None,
    version: str | None = None,
    created_by: str = "",
    description: str | None = None,
    tags: dict[str, Any] | None = None,
) -> None:
    tenant_id = tenant_id or _tenant_id()
    instance_id = instance_id or _instance_id()
    agent_id = agent_id or "*"
    version = version or "*"
    store = _get_store()
    fernet = _fernet()
    if not fernet:
        raise RuntimeError("CUGA_SECRET_KEY must be set to use the DB secrets backend")
    encrypted = fernet.encrypt(value.encode("utf-8"))
    now = datetime.utcnow().isoformat()
    tags_json = json.dumps(tags) if tags else None
    await ensure_schema(store)
    is_prod = _is_prod(store)
    ph = _placeholders_pg if is_prod else _placeholders_sqlite
    await store.execute(
        ph(
            """
            INSERT INTO secrets (tenant_id, instance_id, agent_id, version, id, created_by, encrypted_value, description, tags, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, instance_id, agent_id, version, id)
            DO UPDATE SET encrypted_value = excluded.encrypted_value, description = excluded.description, tags = excluded.tags, updated_at = excluded.updated_at
            """
        ),
        (
            tenant_id,
            instance_id,
            agent_id,
            version,
            secret_id,
            created_by,
            encrypted,
            description or "",
            tags_json,
            now,
            now,
        ),
    )
    await store.commit()


async def list_secrets(
    *,
    tenant_id: str | None = None,
    instance_id: str | None = None,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    tenant_id = tenant_id or _tenant_id()
    instance_id = instance_id or _instance_id()
    store = _get_store()
    await ensure_schema(store)
    ph = _placeholders_pg if _is_prod(store) else _placeholders_sqlite
    if agent_id is not None:
        rows = await store.fetchall(
            ph(
                "SELECT id, agent_id, version, created_by, description, tags, created_at, updated_at FROM secrets "
                "WHERE tenant_id = ? AND instance_id = ? AND (agent_id = ? OR agent_id = '*')"
            ),
            (tenant_id, instance_id, agent_id),
        )
    else:
        rows = await store.fetchall(
            ph(
                "SELECT id, agent_id, version, created_by, description, tags, created_at, updated_at FROM secrets "
                "WHERE tenant_id = ? AND instance_id = ?"
            ),
            (tenant_id, instance_id),
        )
    return [
        {
            "id": r["id"] if isinstance(r, dict) else r[0],
            "agent_id": r["agent_id"] if isinstance(r, dict) else r[1],
            "version": r["version"] if isinstance(r, dict) else r[2],
            "created_by": r["created_by"] if isinstance(r, dict) else r[3],
            "description": r["description"] if isinstance(r, dict) else r[4],
            "tags": _parse_tags(r["tags"] if isinstance(r, dict) else r[5]),
            "created_at": r["created_at"] if isinstance(r, dict) else r[6],
            "updated_at": r["updated_at"] if isinstance(r, dict) else r[7],
        }
        for r in rows
    ]


async def delete_secret(
    secret_id: str,
    *,
    tenant_id: str | None = None,
    instance_id: str | None = None,
    agent_id: str | None = None,
    version: str | None = None,
) -> bool:
    tenant_id = tenant_id or _tenant_id()
    instance_id = instance_id or _instance_id()
    agent_id = agent_id or "*"
    version = version or "*"
    store = _get_store()
    await ensure_schema(store)
    ph = _placeholders_pg if _is_prod(store) else _placeholders_sqlite
    await store.execute(
        ph(
            "DELETE FROM secrets WHERE tenant_id = ? AND instance_id = ? AND agent_id = ? AND version = ? AND id = ?"
        ),
        (tenant_id, instance_id, agent_id, version, secret_id),
    )
    await store.commit()
    return getattr(store, "_last_rowcount", 0) > 0


async def get_secret_metadata(
    secret_id: str,
    *,
    tenant_id: str | None = None,
    instance_id: str | None = None,
    agent_id: str | None = None,
    version: str | None = None,
) -> dict[str, Any] | None:
    tenant_id = tenant_id or _tenant_id()
    instance_id = instance_id or _instance_id()
    agent_id = agent_id or "*"
    version = version or "*"
    store = _get_store()
    await ensure_schema(store)
    ph = _placeholders_pg if _is_prod(store) else _placeholders_sqlite
    row = await store.fetchone(
        ph(
            "SELECT id, agent_id, version, created_by, description, tags, created_at, updated_at FROM secrets "
            "WHERE tenant_id = ? AND instance_id = ? AND agent_id = ? AND version = ? AND id = ?"
        ),
        (tenant_id, instance_id, agent_id, version, secret_id),
    )
    if not row:
        return None
    r = row
    return {
        "id": r["id"] if isinstance(r, dict) else r[0],
        "agent_id": r["agent_id"] if isinstance(r, dict) else r[1],
        "version": r["version"] if isinstance(r, dict) else r[2],
        "created_by": r["created_by"] if isinstance(r, dict) else r[3],
        "description": r["description"] if isinstance(r, dict) else r[4],
        "tags": _parse_tags(r["tags"] if isinstance(r, dict) else r[5]),
        "created_at": r["created_at"] if isinstance(r, dict) else r[6],
        "updated_at": r["updated_at"] if isinstance(r, dict) else r[7],
    }
