"""Shared state for several hosts. Needs the ``postgres`` extra and a psycopg driver::

pip install "llm-toolcall[postgres]" "psycopg[binary]"
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from .store import SCHEMA, Database, SqlStore
from .types import Clock

try:
    from psycopg import Connection
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        'PostgresStore needs: pip install "llm-toolcall[postgres]" "psycopg[binary]"'
    ) from exc

T = TypeVar("T")


class PostgresStore(SqlStore):
    """PostgreSQL-backed store, safe to share between processes and hosts.

    Time comes from the database, so clock differences between hosts cannot shorten a lease.
    Calls run in threads, which lets one store serve several event loops.

    Args:
        conninfo: A connection string such as ``postgresql://user@host/db``.
        create_tables: Create missing tables on start. Turn it off when the role may not, and run
            ``llm_toolcall.store.SCHEMA`` in your migrations.
        max_connections: Size of the connection pool.
        clock: Replaces the database clock, for tests.
    """

    def __init__(
        self,
        conninfo: str,
        *,
        create_tables: bool = True,
        max_connections: int = 10,
        clock: Clock | None = None,
    ) -> None:
        self._clock = clock
        self._pool: ConnectionPool[Connection[dict[str, Any]]] = ConnectionPool(
            conninfo,
            min_size=1,
            max_size=max_connections,
            timeout=10,
            # Prepared statements break behind a pooler in transaction mode.
            kwargs={"row_factory": dict_row, "prepare_threshold": None},
            open=True,
        )
        try:
            if create_tables:
                with self._pool.connection() as connection:
                    # Two hosts starting together would otherwise race to create a table.
                    _lock(connection, "schema")
                    connection.execute(SCHEMA)
            else:
                self._pool.wait(timeout=10)
        except BaseException:
            self._pool.close()
            raise

    async def _run(self, lock: str, work: Callable[[Database, float], T]) -> T:
        return await asyncio.to_thread(self._transaction, lock, work)

    def _transaction(self, lock: str, work: Callable[[Database, float], T]) -> T:
        with self._pool.connection() as connection:  # commits, or rolls back on an error
            _lock(connection, lock)
            if self._clock is not None:
                now = float(self._clock())
            else:
                row = connection.execute(
                    "SELECT extract(epoch FROM clock_timestamp())::float8 AS now"
                ).fetchone()
                assert row is not None
                now = row["now"]
            return work(_Postgres(connection), now)

    def close(self) -> None:
        self._pool.close()


def _lock(connection: Connection[Any], name: str) -> None:
    # Row locks cannot cover a row that does not exist yet. This is held until the commit.
    connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"llm_toolcall:{name}",)
    )


@dataclass(frozen=True)
class _Postgres:
    connection: Connection[dict[str, Any]]

    def rows(self, sql: str, args: Sequence[Any]) -> list[Any]:
        return self.connection.execute(sql.replace("?", "%s"), args).fetchall()

    def change(self, sql: str, args: Sequence[Any]) -> int:
        return self.connection.execute(sql.replace("?", "%s"), args).rowcount
