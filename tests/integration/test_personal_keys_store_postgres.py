"""Personal key store on the production PostgreSQL store (`ProdRelationalStore`)."""

import asyncio
import os
import uuid

import pytest

pytestmark = pytest.mark.e2e

_ENV = "CUGA_TEST_PERSONAL_KEYS_POSTGRES_DSN"


@pytest.fixture
async def pg(monkeypatch):
    import asyncpg
    from cuga.backend.storage import personal_keys_store
    from cuga.backend.storage.relational.prod import ProdRelationalStore

    dsn = os.environ.get(_ENV)
    if not dsn:
        pytest.skip(f"Set {_ENV} to a disposable database")
    schema = "personal_keys_" + uuid.uuid4().hex
    admin = await asyncpg.connect(dsn)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    store = ProdRelationalStore(dsn, "config")
    # The store keeps one pool per event loop; register this loop's pool so the tables go to `schema`.
    store._pools[asyncio.get_running_loop()] = await asyncpg.create_pool(
        dsn, server_settings={"search_path": schema}
    )
    monkeypatch.setattr(personal_keys_store, "_get_store", lambda: store)
    try:
        yield store, schema, "tenant-" + uuid.uuid4().hex, admin
    finally:
        await store.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def _kid() -> str:
    return str(uuid.uuid4())


async def test_ensure_schema_is_idempotent_and_has_no_instance_id(pg):
    from cuga.backend.storage import personal_keys_store as pks

    store, schema, _tenant, admin = pg
    await pks.ensure_schema(store)
    await pks.ensure_schema(store)
    for table in ("user_keys", "user_key_targets"):
        cols = await admin.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = $1 AND table_name = $2",
            schema,
            table,
        )
        names = {r["column_name"] for r in cols}
        assert names, table
        assert "instance_id" not in names
        assert {"tenant_id", "user_sub"} <= names


async def test_create_list_get_update_delete(pg):
    from cuga.backend.storage import personal_keys_store as pks

    store, _schema, tenant, _admin = pg
    assert type(store).__name__ == "ProdRelationalStore"
    kid = _kid()
    await pks.create_key(tenant, "alice", kid, "GitHub PAT", "work")
    rows = await pks.list_keys(tenant, "alice")
    assert [r["key_id"] for r in rows] == [kid]
    assert set(rows[0]) == {"key_id", "name", "description", "created_at", "updated_at"}
    got = await pks.get_key(tenant, "alice", kid)
    assert got is not None and got["name"] == "GitHub PAT" and got["description"] == "work"
    assert await pks.get_key(tenant, "alice", _kid()) is None

    assert await pks.update_key(tenant, "alice", kid, "Renamed", None) is True
    got = await pks.get_key(tenant, "alice", kid)
    assert got["name"] == "Renamed" and got["description"] == "work"
    assert await pks.update_key(tenant, "alice", kid, None, "new desc") is True
    assert (await pks.get_key(tenant, "alice", kid))["description"] == "new desc"
    assert await pks.update_key(tenant, "alice", _kid(), "x", None) is False

    assert await pks.delete_key(tenant, "alice", kid) is True
    assert await pks.get_key(tenant, "alice", kid) is None
    assert await pks.delete_key(tenant, "alice", kid) is False


async def test_name_unique_per_owner(pg):
    from cuga.backend.storage import personal_keys_store as pks

    _store, _schema, tenant, _admin = pg
    await pks.create_key(tenant, "alice", _kid(), "same", "")
    with pytest.raises(pks.KeyNameTaken):
        await pks.create_key(tenant, "alice", _kid(), "same", "")
    await pks.create_key(tenant, "bob", _kid(), "same", "")
    other = _kid()
    await pks.create_key(tenant, "alice", other, "other", "")
    with pytest.raises(pks.KeyNameTaken):
        await pks.update_key(tenant, "alice", other, "same", None)
    assert (await pks.get_key(tenant, "alice", other))["name"] == "other"


async def test_name_unique_is_enforced_by_the_database(pg):
    """A direct duplicate insert (a race that passes the pre-check) maps to KeyNameTaken."""
    from cuga.backend.storage import personal_keys_store as pks

    _store, _schema, tenant, _admin = pg
    await pks.create_key(tenant, "alice", _kid(), "same", "")

    async def never_in_use(*_args, **_kwargs):
        return False

    original = pks._name_in_use
    pks._name_in_use = never_in_use
    try:
        with pytest.raises(pks.KeyNameTaken):
            await pks.create_key(tenant, "alice", _kid(), "same", "")
    finally:
        pks._name_in_use = original


async def test_bind_target_upsert_and_unbind(pg):
    from cuga.backend.storage import personal_keys_store as pks

    _store, _schema, tenant, _admin = pg
    k1, k2 = _kid(), _kid()
    await pks.create_key(tenant, "alice", k1, "one", "")
    await pks.create_key(tenant, "alice", k2, "two", "")
    assert await pks.get_bound_key_id(tenant, "alice", "gw1", "github") is None
    await pks.bind_target(tenant, "alice", "gw1", "github", k1)
    await pks.bind_target(tenant, "alice", "gw1", "github", k2)
    assert await pks.get_bound_key_id(tenant, "alice", "gw1", "github") == k2
    assert await pks.list_targets(tenant, "alice") == [
        {"gateway_instance_id": "gw1", "server": "github", "key_id": k2}
    ]
    assert await pks.unbind_target(tenant, "alice", "gw1", "github") is True
    assert await pks.unbind_target(tenant, "alice", "gw1", "github") is False


async def test_unbind_with_key_id_keeps_another_keys_binding(pg):
    from cuga.backend.storage import personal_keys_store as pks

    _store, _schema, tenant, _admin = pg
    k1, k2 = _kid(), _kid()
    await pks.create_key(tenant, "alice", k1, "one", "")
    await pks.create_key(tenant, "alice", k2, "two", "")
    await pks.bind_target(tenant, "alice", "gw1", "github", k2)
    assert await pks.unbind_target(tenant, "alice", "gw1", "github", key_id=k1) is False
    assert await pks.get_bound_key_id(tenant, "alice", "gw1", "github") == k2
    assert await pks.unbind_target(tenant, "alice", "gw1", "github", key_id=k2) is True
    assert await pks.get_bound_key_id(tenant, "alice", "gw1", "github") is None


async def test_parallel_first_ensure_schema(pg):
    """Parallel first requests all succeed (CREATE TABLE IF NOT EXISTS can race on pg_type)."""
    import asyncio

    from cuga.backend.storage import personal_keys_store as pks

    store, schema, _tenant, admin = pg
    await asyncio.gather(*(pks.ensure_schema(store) for _ in range(4)))
    tables = await admin.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = $1", schema
    )
    assert {r["table_name"] for r in tables} == {"user_keys", "user_key_targets"}


async def test_delete_key_removes_targets(pg):
    from cuga.backend.storage import personal_keys_store as pks

    _store, _schema, tenant, _admin = pg
    k1, k2 = _kid(), _kid()
    await pks.create_key(tenant, "alice", k1, "one", "")
    await pks.create_key(tenant, "alice", k2, "two", "")
    await pks.bind_target(tenant, "alice", "gw1", "github", k1)
    await pks.bind_target(tenant, "alice", "gw1", "gitlab", k1)
    await pks.bind_target(tenant, "alice", "gw2", "github", k2)
    assert await pks.delete_key(tenant, "alice", k1) is True
    assert await pks.list_targets(tenant, "alice") == [
        {"gateway_instance_id": "gw2", "server": "github", "key_id": k2}
    ]


async def test_owner_and_tenant_isolation(pg):
    from cuga.backend.storage import personal_keys_store as pks

    _store, _schema, tenant, _admin = pg
    kid = _kid()
    await pks.create_key(tenant, "alice", kid, "mine", "")
    await pks.bind_target(tenant, "alice", "gw1", "github", kid)
    assert await pks.list_keys(tenant, "bob") == []
    assert await pks.get_key(tenant, "bob", kid) is None
    assert await pks.list_targets(tenant, "bob") == []
    assert await pks.get_bound_key_id(tenant, "bob", "gw1", "github") is None
    assert await pks.update_key(tenant, "bob", kid, "hacked", None) is False
    assert await pks.delete_key(tenant, "bob", kid) is False
    assert await pks.unbind_target(tenant, "bob", "gw1", "github") is False
    assert await pks.list_keys(tenant + "-other", "alice") == []
    assert (await pks.get_key(tenant, "alice", kid))["name"] == "mine"
    assert await pks.get_bound_key_id(tenant, "alice", "gw1", "github") == kid
