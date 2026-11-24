import re
from typing import Any, List, Optional

from cuga.backend.storage.loop_lock import PerLoopLock

try:
    import asyncpg
except ImportError:
    asyncpg = None


def _placeholders(sql: str) -> str:
    i = [0]

    def repl(_: Any) -> str:
        i[0] += 1
        return f"${i[0]}"

    return re.sub(r"\?", repl, sql)


# Two sessions that create the same table or index at once both pass the IF NOT EXISTS check;
# the second then fails with a unique violation in the catalog, "relation already exists" or,
# when the winner commits between the relation and row-type checks, "type already exists".
_CREATE_IF_NOT_EXISTS = re.compile(r"\s*CREATE\s+(UNIQUE\s+)?(TABLE|INDEX)\s+IF\s+NOT\s+EXISTS\b", re.I)


class ProdRelationalStore:
    def __init__(self, postgres_url: str, db_name: str):
        self._postgres_url = postgres_url
        self._db_name = db_name
        self._pool: Any = None
        self._pool_lock = PerLoopLock()

    async def _get_pool(self):
        if self._pool is None:
            # Concurrent first requests would each create a pool (up to 4 connections each)
            # and leak all but the last one.
            async with self._pool_lock.get():
                if self._pool is None:
                    if asyncpg is None:
                        raise ImportError(
                            "asyncpg required for storage.mode=prod. Install with: uv add asyncpg"
                        )
                    self._pool = await asyncpg.create_pool(
                        self._postgres_url,
                        min_size=1,
                        max_size=4,
                        command_timeout=60,
                    )
        return self._pool

    async def execute(self, sql: str, params: tuple = ()) -> None:
        sql = _placeholders(sql)
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            try:
                result = await conn.execute(sql, *params)
            except (
                asyncpg.exceptions.UniqueViolationError,
                asyncpg.exceptions.DuplicateTableError,
                asyncpg.exceptions.DuplicateObjectError,
            ):
                if not _CREATE_IF_NOT_EXISTS.match(sql):
                    raise
                # The other session's create has committed by now (the loser saw its catalog rows
                # or waited for them), so IF NOT EXISTS skips on the second run.
                result = await conn.execute(sql, *params)
            if result:
                parts = result.split()
                try:
                    self._last_rowcount = int(parts[-1])
                except (ValueError, IndexError):
                    self._last_rowcount = -1
            else:
                self._last_rowcount = -1

    async def execute_batch(self, statements: list[tuple[str, tuple]]) -> None:
        """Run all statements on one connection and one PostgreSQL transaction."""
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                for sql, params in statements:
                    await conn.execute(_placeholders(sql), *params)

    async def fetchall(self, sql: str, params: tuple = ()) -> List[Any]:
        sql = _placeholders(sql)
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
            return [dict(r) for r in rows]

    async def fetchone(self, sql: str, params: tuple = ()) -> Optional[Any]:
        sql = _placeholders(sql)
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(sql, *params)
            return dict(row) if row else None

    async def commit(self) -> None:
        pass

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
