"""``ProdRelationalStore.execute`` when another replica creates the same table at the same moment.

Postgres lets two sessions pass ``CREATE TABLE IF NOT EXISTS`` together; the second then fails
with a unique violation in the catalog, "relation already exists" or "type already exists". The live race is in
``tests/integration/test_storage_concurrent_schema_setup.py``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from cuga.backend.storage.relational.prod import ProdRelationalStore

asyncpg = pytest.importorskip("asyncpg")

pytestmark = pytest.mark.unit

_CATALOG_RACE = asyncpg.exceptions.UniqueViolationError(
    'duplicate key value violates unique constraint "pg_type_typname_nsp_index"'
)


class _Conn:
    def __init__(self, errors: list[BaseException]):
        self.errors = errors
        self.calls: list[str] = []

    async def execute(self, sql, *params):
        self.calls.append(sql)
        if self.errors:
            raise self.errors.pop(0)
        return "CREATE TABLE"


class _Pool:
    def __init__(self, conn: _Conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def _store(*errors: BaseException) -> tuple[ProdRelationalStore, _Conn]:
    conn = _Conn(list(errors))
    store = ProdRelationalStore("postgresql://h/db", "config")
    store._pool = _Pool(conn)
    return store, conn


@pytest.mark.parametrize(
    "sql, error",
    [
        ("\n  CREATE TABLE IF NOT EXISTS agent_configs (id TEXT)", _CATALOG_RACE),
        ("create unique index if not exists idx_a ON t(a)", _CATALOG_RACE),
        ("CREATE INDEX IF NOT EXISTS idx_a ON t(a)", asyncpg.exceptions.DuplicateTableError("exists")),
        (
            "CREATE TABLE IF NOT EXISTS agent_configs (id TEXT)",
            asyncpg.exceptions.DuplicateObjectError('type "agent_configs" already exists'),
        ),
    ],
    ids=["table", "unique-index", "index-duplicate-table", "table-duplicate-type"],
)
async def test_create_if_not_exists_runs_again_after_a_concurrent_create(sql, error):
    store, conn = _store(error)

    await store.execute(sql)

    assert conn.calls == [sql, sql]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO agent_configs (id) VALUES (?)",
        "CREATE TABLE agent_configs (id TEXT)",
    ],
    ids=["insert", "create-without-if-not-exists"],
)
async def test_other_unique_violations_still_raise(sql):
    store, conn = _store(_CATALOG_RACE)

    with pytest.raises(asyncpg.exceptions.UniqueViolationError):
        await store.execute(sql, ("x",) if "?" in sql else ())

    assert len(conn.calls) == 1


async def test_a_second_failure_is_not_swallowed():
    sql = "CREATE TABLE IF NOT EXISTS agent_configs (id TEXT)"
    store, conn = _store(_CATALOG_RACE, _CATALOG_RACE)

    with pytest.raises(asyncpg.exceptions.UniqueViolationError):
        await store.execute(sql)

    assert conn.calls == [sql, sql]
