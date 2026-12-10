"""Metadata and target bindings for personal API keys. Key values are never stored here (Vault only).

Both tables have no ``instance_id`` column on purpose: ``service_instance_cleanup`` deletes rows of
tables that have one, and a user's keys must outlive a service instance.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from cuga.backend.storage import get_storage


class KeyNameTaken(Exception):
    """The owner already has a key with this name."""


def _get_store():
    return get_storage().get_relational_store("config")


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


def _ph(store):
    return _placeholders_pg if _is_prod(store) else _placeholders_sqlite


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_unique_violation(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "unique" in name or "integrity" in name


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS user_keys (
        tenant_id TEXT NOT NULL DEFAULT '',
        user_sub TEXT NOT NULL,
        key_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, user_sub, key_id),
        UNIQUE (tenant_id, user_sub, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_key_targets (
        tenant_id TEXT NOT NULL DEFAULT '',
        user_sub TEXT NOT NULL,
        gateway_instance_id TEXT NOT NULL,
        server TEXT NOT NULL,
        key_id TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, user_sub, gateway_instance_id, server)
    )
    """,
)


async def ensure_schema(store) -> None:
    """Create both tables when they are missing. Existing tables and rows are not changed.

    On PostgreSQL, parallel first requests can run the same ``CREATE TABLE IF NOT EXISTS`` at the
    same time; the slower ones then fail with a unique violation on ``pg_type`` although the table
    now exists. So a statement that fails runs once more (it does nothing when the table exists);
    a second error is raised.
    """
    for sql in _SCHEMA_STATEMENTS:
        try:
            await store.execute(sql)
        except Exception as e:
            logger.warning(
                "Personal key tables: a CREATE TABLE failed ({}); trying once more", type(e).__name__
            )
            await store.execute(sql)
    await store.commit()


# The store whose tables are known to exist, so each call does not run the CREATE statements again.
# No lock: ensure_schema is safe to run twice, so two first calls at once are harmless.
_schema_ready_for: Any = None


async def _ready():
    global _schema_ready_for
    store = _get_store()
    if _schema_ready_for is not store:
        await ensure_schema(store)
        _schema_ready_for = store
    return store, _ph(store)


def _key_row(r: Any) -> dict[str, Any]:
    return {
        "key_id": r["key_id"] if isinstance(r, dict) else r[0],
        "name": r["name"] if isinstance(r, dict) else r[1],
        "description": r["description"] if isinstance(r, dict) else r[2],
        "created_at": r["created_at"] if isinstance(r, dict) else r[3],
        "updated_at": r["updated_at"] if isinstance(r, dict) else r[4],
    }


_KEY_COLUMNS = "key_id, name, description, created_at, updated_at"


async def list_keys(tenant_id: str, owner: str) -> list[dict[str, Any]]:
    store, ph = await _ready()
    rows = await store.fetchall(
        ph(
            f"SELECT {_KEY_COLUMNS} FROM user_keys WHERE tenant_id = ? AND user_sub = ? ORDER BY created_at, key_id"
        ),
        (tenant_id, owner),
    )
    return [_key_row(r) for r in rows]


async def get_key(tenant_id: str, owner: str, key_id: str) -> dict[str, Any] | None:
    store, ph = await _ready()
    row = await store.fetchone(
        ph(f"SELECT {_KEY_COLUMNS} FROM user_keys WHERE tenant_id = ? AND user_sub = ? AND key_id = ?"),
        (tenant_id, owner, key_id),
    )
    return _key_row(row) if row else None


async def _name_in_use(store, ph, tenant_id: str, owner: str, name: str, except_key_id: str = "") -> bool:
    row = await store.fetchone(
        ph("SELECT key_id FROM user_keys WHERE tenant_id = ? AND user_sub = ? AND name = ? AND key_id <> ?"),
        (tenant_id, owner, name, except_key_id),
    )
    return row is not None


async def create_key(tenant_id: str, owner: str, key_id: str, name: str, description: str) -> None:
    store, ph = await _ready()
    if await _name_in_use(store, ph, tenant_id, owner, name):
        raise KeyNameTaken(name)
    now = _now()
    try:
        await store.execute(
            ph(
                "INSERT INTO user_keys (tenant_id, user_sub, key_id, name, description, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)"
            ),
            (tenant_id, owner, key_id, name, description or "", now, now),
        )
        await store.commit()
    except Exception as e:
        if _is_unique_violation(e):
            raise KeyNameTaken(name) from e
        raise


async def update_key(
    tenant_id: str, owner: str, key_id: str, name: str | None, description: str | None
) -> bool:
    """Update the given fields (None leaves a field unchanged). False if the key does not exist."""
    store, ph = await _ready()
    if await get_key(tenant_id, owner, key_id) is None:
        return False
    sets: list[str] = []
    params: list[Any] = []
    if name is not None:
        if await _name_in_use(store, ph, tenant_id, owner, name, except_key_id=key_id):
            raise KeyNameTaken(name)
        sets.append("name = ?")
        params.append(name)
    if description is not None:
        sets.append("description = ?")
        params.append(description)
    sets.append("updated_at = ?")
    params.append(_now())
    try:
        await store.execute(
            ph(f"UPDATE user_keys SET {', '.join(sets)} WHERE tenant_id = ? AND user_sub = ? AND key_id = ?"),
            (*params, tenant_id, owner, key_id),
        )
        await store.commit()
    except Exception as e:
        if _is_unique_violation(e):
            raise KeyNameTaken(name or "") from e
        raise
    return True


async def delete_key(tenant_id: str, owner: str, key_id: str) -> bool:
    """Delete a key and its targets in one transaction. False if the key does not exist."""
    store, ph = await _ready()
    if await get_key(tenant_id, owner, key_id) is None:
        return False
    await store.execute_batch(
        [
            (
                ph("DELETE FROM user_key_targets WHERE tenant_id = ? AND user_sub = ? AND key_id = ?"),
                (tenant_id, owner, key_id),
            ),
            (
                ph("DELETE FROM user_keys WHERE tenant_id = ? AND user_sub = ? AND key_id = ?"),
                (tenant_id, owner, key_id),
            ),
        ]
    )
    return True


async def list_targets(tenant_id: str, owner: str) -> list[dict[str, Any]]:
    store, ph = await _ready()
    rows = await store.fetchall(
        ph(
            "SELECT gateway_instance_id, server, key_id FROM user_key_targets "
            "WHERE tenant_id = ? AND user_sub = ? ORDER BY gateway_instance_id, server"
        ),
        (tenant_id, owner),
    )
    return [
        {
            "gateway_instance_id": r["gateway_instance_id"] if isinstance(r, dict) else r[0],
            "server": r["server"] if isinstance(r, dict) else r[1],
            "key_id": r["key_id"] if isinstance(r, dict) else r[2],
        }
        for r in rows
    ]


async def bind_target(tenant_id: str, owner: str, gateway_instance_id: str, server: str, key_id: str) -> None:
    store, ph = await _ready()
    await store.execute(
        ph(
            "INSERT INTO user_key_targets (tenant_id, user_sub, gateway_instance_id, server, key_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (tenant_id, user_sub, gateway_instance_id, server) "
            "DO UPDATE SET key_id = excluded.key_id, updated_at = excluded.updated_at"
        ),
        (tenant_id, owner, gateway_instance_id, server, key_id, _now()),
    )
    await store.commit()


async def unbind_target(
    tenant_id: str, owner: str, gateway_instance_id: str, server: str, key_id: str | None = None
) -> bool:
    """Remove the owner's binding of a target. With ``key_id``, only while the target is bound to
    that key (a target rebound to another key stays bound). False when nothing was removed."""
    store, ph = await _ready()
    bound = await get_bound_key_id(tenant_id, owner, gateway_instance_id, server)
    if bound is None or (key_id is not None and bound != key_id):
        return False
    sql = (
        "DELETE FROM user_key_targets "
        "WHERE tenant_id = ? AND user_sub = ? AND gateway_instance_id = ? AND server = ?"
    )
    params: tuple[str, ...] = (tenant_id, owner, gateway_instance_id, server)
    if key_id is not None:
        # Also in the statement: the target can be rebound between the read above and this delete.
        sql += " AND key_id = ?"
        params = (*params, key_id)
    await store.execute(ph(sql), params)
    await store.commit()
    return True


async def get_bound_key_id(tenant_id: str, owner: str, gateway_instance_id: str, server: str) -> str | None:
    store, ph = await _ready()
    row = await store.fetchone(
        ph(
            "SELECT key_id FROM user_key_targets "
            "WHERE tenant_id = ? AND user_sub = ? AND gateway_instance_id = ? AND server = ?"
        ),
        (tenant_id, owner, gateway_instance_id, server),
    )
    if not row:
        return None
    return row["key_id"] if isinstance(row, dict) else row[0]
