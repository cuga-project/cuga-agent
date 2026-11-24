"""Several replicas create the schema of one fresh Postgres database at the same time.

``CREATE TABLE IF NOT EXISTS`` is not safe against a concurrent create of the same name: the
loser fails with a unique violation on ``pg_type_typname_nsp_index``. Two ``cuga start manager``
pods on a new database crashed this way. Each replica here has its own connection pool; only the
database is shared. Runs against the Postgres of the ``pgvector-integration`` job
(``CUGA_KNOWLEDGE_PGVECTOR_CONNECTION_STRING``), whose user may create databases, and skips when
it is unset. Local run::

    export CUGA_KNOWLEDGE_PGVECTOR_CONNECTION_STRING=\\
        postgresql://cuga:cuga@localhost:5432/cuga_test  # pragma: allowlist secret
    uv run pytest tests/integration/test_storage_concurrent_schema_setup.py -m pgvector -v
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cuga.backend.server import config_store, sandbox_store
from cuga.backend.server.conversation_history import ConversationHistoryDB
from cuga.backend.server.thread_lease import ThreadLease
from cuga.backend.storage import secrets_store
from cuga.backend.storage.checkpoint import create_checkpointer
from cuga.backend.storage.relational.prod import ProdRelationalStore

asyncpg = pytest.importorskip("asyncpg")

pytestmark = pytest.mark.pgvector

REPLICAS = 8


@pytest.fixture
async def fresh_db_url():
    dsn = os.environ.get("CUGA_KNOWLEDGE_PGVECTOR_CONNECTION_STRING")
    if not dsn:
        pytest.skip("CUGA_KNOWLEDGE_PGVECTOR_CONNECTION_STRING not set")
    name = f"cuga_schema_race_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(dsn)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        try:
            yield urlsplit(dsn)._replace(path=f"/{name}").geturl()
        finally:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.close()


async def _conversation_schema(store: ProdRelationalStore) -> None:
    db = ConversationHistoryDB()
    db._get_store = lambda: store
    await db.initialize_schema()
    lease = ThreadLease()
    lease._get_store = lambda: store
    await lease.initialize_schema()


SETUPS = {
    "config": config_store._ensure_schema,
    "sandbox": sandbox_store._ensure_schema,
    "secrets": secrets_store.ensure_schema,
    "conversation": _conversation_schema,
}


def _raised(results: list) -> list[str]:
    return [f"{type(r).__name__}: {r}" for r in results if isinstance(r, BaseException)]


@pytest.mark.parametrize("setup", sorted(SETUPS))
async def test_replicas_create_relational_schema_at_once(fresh_db_url, setup):
    stores = [ProdRelationalStore(fresh_db_url, setup) for _ in range(REPLICAS)]
    try:
        # Open every pool first so the schema statements, not the connects, run together.
        await asyncio.gather(*(s.fetchone("SELECT 1") for s in stores))
        results = await asyncio.gather(*(SETUPS[setup](s) for s in stores), return_exceptions=True)
        assert _raised(results) == []
    finally:
        await asyncio.gather(*(s.close() for s in stores))


async def test_replicas_create_knowledge_metadata_schema_at_once(fresh_db_url):
    from cuga.backend.knowledge.metadata.postgres_store import PostgresKnowledgeMetadata

    stores = [PostgresKnowledgeMetadata(fresh_db_url) for _ in range(REPLICAS)]
    try:
        await asyncio.gather(*(s.fetchone("SELECT 1") for s in stores))
        results = await asyncio.gather(*(s.ensure_ready() for s in stores), return_exceptions=True)
        assert _raised(results) == []
    finally:
        await asyncio.gather(*(s.close() for s in stores))


async def test_replicas_set_up_the_checkpointer_at_once(fresh_db_url):
    storage = SimpleNamespace(
        checkpointer="durable",
        mode="prod",
        postgres_url=fresh_db_url,
        checkpoint_pool_min_size=1,
        checkpoint_pool_max_size=2,
    )
    results = await asyncio.gather(
        *(create_checkpointer(storage) for _ in range(REPLICAS)), return_exceptions=True
    )
    try:
        assert _raised(results) == []
    finally:
        await asyncio.gather(*(r.aclose() for r in results if not isinstance(r, BaseException)))
