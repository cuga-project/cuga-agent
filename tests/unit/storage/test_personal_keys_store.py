from __future__ import annotations

import sqlite3
import uuid

import pytest

from cuga.backend.storage import facade, personal_keys_store as pks

pytestmark = pytest.mark.unit


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "keys.db"
    monkeypatch.setattr(facade, "_storage_facade", None)
    monkeypatch.setattr(facade, "_storage_mode", lambda: "local")
    monkeypatch.setattr(facade, "_local_db_path", lambda: str(path))
    monkeypatch.setattr(facade, "_postgres_url", lambda: "")
    yield path
    store = facade.get_storage().get_relational_store("config")
    store.close_sync()


def _kid() -> str:
    return str(uuid.uuid4())


async def test_create_list_get_update_delete(db_path):
    kid = _kid()
    await pks.create_key("t1", "alice", kid, "GitHub PAT", "work")
    rows = await pks.list_keys("t1", "alice")
    assert [r["key_id"] for r in rows] == [kid]
    assert set(rows[0]) == {"key_id", "name", "description", "created_at", "updated_at"}
    assert rows[0]["name"] == "GitHub PAT"
    assert rows[0]["description"] == "work"

    got = await pks.get_key("t1", "alice", kid)
    assert got is not None and got["name"] == "GitHub PAT"
    assert await pks.get_key("t1", "alice", _kid()) is None

    assert await pks.update_key("t1", "alice", kid, "Renamed", None) is True
    got = await pks.get_key("t1", "alice", kid)
    assert got["name"] == "Renamed"
    assert got["description"] == "work"  # None means unchanged
    assert await pks.update_key("t1", "alice", kid, None, "new desc") is True
    assert (await pks.get_key("t1", "alice", kid))["description"] == "new desc"
    assert await pks.update_key("t1", "alice", _kid(), "x", None) is False

    assert await pks.delete_key("t1", "alice", kid) is True
    assert await pks.get_key("t1", "alice", kid) is None
    assert await pks.delete_key("t1", "alice", kid) is False


async def test_name_unique_per_owner(db_path):
    await pks.create_key("t1", "alice", _kid(), "same", "")
    with pytest.raises(pks.KeyNameTaken):
        await pks.create_key("t1", "alice", _kid(), "same", "")
    await pks.create_key("t1", "bob", _kid(), "same", "")  # another owner may reuse the name
    await pks.create_key("t2", "alice", _kid(), "same", "")  # another tenant may too
    other = _kid()
    await pks.create_key("t1", "alice", other, "other", "")
    with pytest.raises(pks.KeyNameTaken):
        await pks.update_key("t1", "alice", other, "same", None)


async def test_delete_key_removes_targets(db_path):
    k1, k2 = _kid(), _kid()
    await pks.create_key("t1", "alice", k1, "one", "")
    await pks.create_key("t1", "alice", k2, "two", "")
    await pks.bind_target("t1", "alice", "gw1", "github", k1)
    await pks.bind_target("t1", "alice", "gw1", "gitlab", k1)
    await pks.bind_target("t1", "alice", "gw2", "github", k2)

    assert await pks.delete_key("t1", "alice", k1) is True
    targets = await pks.list_targets("t1", "alice")
    assert targets == [{"gateway_instance_id": "gw2", "server": "github", "key_id": k2}]


async def test_bind_unbind_upsert(db_path):
    k1, k2 = _kid(), _kid()
    await pks.create_key("t1", "alice", k1, "one", "")
    await pks.create_key("t1", "alice", k2, "two", "")
    assert await pks.get_bound_key_id("t1", "alice", "gw1", "github") is None
    await pks.bind_target("t1", "alice", "gw1", "github", k1)
    assert await pks.get_bound_key_id("t1", "alice", "gw1", "github") == k1
    await pks.bind_target("t1", "alice", "gw1", "github", k2)  # upsert replaces
    assert await pks.get_bound_key_id("t1", "alice", "gw1", "github") == k2
    assert len(await pks.list_targets("t1", "alice")) == 1
    assert await pks.unbind_target("t1", "alice", "gw1", "github") is True
    assert await pks.unbind_target("t1", "alice", "gw1", "github") is False
    assert await pks.get_bound_key_id("t1", "alice", "gw1", "github") is None


async def test_owner_isolation(db_path):
    kid = _kid()
    await pks.create_key("t1", "alice", kid, "mine", "")
    await pks.bind_target("t1", "alice", "gw1", "github", kid)

    assert await pks.list_keys("t1", "bob") == []
    assert await pks.get_key("t1", "bob", kid) is None
    assert await pks.list_targets("t1", "bob") == []
    assert await pks.get_bound_key_id("t1", "bob", "gw1", "github") is None
    assert await pks.update_key("t1", "bob", kid, "hacked", None) is False
    assert await pks.delete_key("t1", "bob", kid) is False
    assert await pks.unbind_target("t1", "bob", "gw1", "github") is False
    # tenant isolation
    assert await pks.list_keys("t2", "alice") == []
    # alice's data is intact
    assert (await pks.get_key("t1", "alice", kid))["name"] == "mine"
    assert await pks.get_bound_key_id("t1", "alice", "gw1", "github") == kid


async def test_tables_have_no_instance_id_column(db_path):
    await pks.create_key("t1", "alice", _kid(), "n", "")
    with sqlite3.connect(db_path) as conn:
        for table in ("user_keys", "user_key_targets"):
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            assert cols, table
            assert "instance_id" not in cols
            assert {"tenant_id", "user_sub"} <= set(cols)


async def test_ensure_schema_on_existing_db(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE old_table (id TEXT PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO old_table VALUES ('a', 'kept')")
    store = facade.get_storage().get_relational_store("config")
    await pks.ensure_schema(store)
    await pks.ensure_schema(store)  # safe to run again

    with sqlite3.connect(db_path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"old_table", "user_keys", "user_key_targets"} <= names
        assert conn.execute("SELECT id, note FROM old_table").fetchall() == [("a", "kept")]
