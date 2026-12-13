"""Connection pool and schema migrations.

The daemon must start, and keep serving what doesn't need the database, while
Postgres is down. So the pool opens without waiting, and migrations run on
first use rather than only at startup.
"""

import asyncio
import logging
from pathlib import Path

import psycopg
from psycopg_pool import AsyncConnectionPool, PoolTimeout

log = logging.getLogger(__name__)

# How long a request waits for a connection before the database counts as down.
CONNECT_TIMEOUT_S = 3
# What a query raises while Postgres is down or restarting: no connection within the
# timeout, or a connection it ended (a restart ends every open connection).
DATABASE_DOWN = (PoolTimeout, psycopg.OperationalError)


class Database:
    def __init__(self, url: str, migrations_dir: Path) -> None:
        self.pool = AsyncConnectionPool(
            url,
            min_size=1,
            max_size=4,
            timeout=CONNECT_TIMEOUT_S,
            kwargs={"autocommit": True, "connect_timeout": CONNECT_TIMEOUT_S},
            # Each connection is checked as it's handed out, so one Postgres ended (a
            # restart) is replaced instead of failing the request that got it.
            check=AsyncConnectionPool.check_connection,
            open=False,
        )
        self._migrations_dir = migrations_dir
        self._migrated = False
        self._migrate_lock = asyncio.Lock()

    async def open(self) -> None:
        await self.pool.open(wait=False)

    async def close(self) -> None:
        await self.pool.close()

    async def ready(self) -> None:
        """Apply pending migrations once. Raises if the database is unreachable."""
        if self._migrated:
            return
        async with self._migrate_lock:
            if not self._migrated:
                await migrate(self.pool, self._migrations_dir)
                self._migrated = True

    async def is_up(self) -> bool:
        try:
            await self.ready()
            async with self.pool.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except DATABASE_DOWN as exc:
            log.warning("database unavailable: %s", exc)
            return False


async def migrate(pool: AsyncConnectionPool, migrations_dir: Path) -> None:
    """Apply each migrations/*.sql not yet recorded, in name order, in one transaction."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cursor = await conn.execute("SELECT name FROM schema_migrations")
        applied = {name for (name,) in await cursor.fetchall()}
        for path in sorted(migrations_dir.glob("*.sql")):
            if path.name in applied:
                continue
            log.info("applying migration %s", path.name)
            await conn.execute(path.read_text())
            await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
