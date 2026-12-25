"""Durable state: idempotency records, approvals and usage windows.

``SqliteStore`` suits one host. For several, use ``PostgresStore`` from ``llm_toolcall.postgres``,
or implement the ``Store`` protocol on another shared database; each method must be atomic.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol, TypeVar

from .types import Clock, default_clock, new_id

ClaimState = Literal["acquired", "in_progress", "succeeded", "unknown"]
ApprovalStatus = Literal["pending", "approved", "denied", "consumed"]


@dataclass(frozen=True)
class Claim:
    """``acquired`` and ``unknown`` both give the caller the lease, identified by ``token``."""

    state: ClaimState
    token: str = ""
    result: Any = None


@dataclass(frozen=True)
class Approval:
    """A request for a person to approve one exact call."""

    id: str
    binding: str
    tool: str
    arguments: dict[str, Any]
    principal: str
    tenant: str
    agent: str
    task_id: str
    call_id: str
    reason: str
    preview: Any
    created_at: float
    expires_at: float
    status: ApprovalStatus = "pending"
    approver: str = ""
    note: str = ""


class Store(Protocol):
    async def claim(self, key: str, lease_s: float) -> Claim:
        """Start a write. An expired lease counts as ``unknown``, never as free."""

    async def complete(self, key: str, token: str, result: Any) -> None: ...
    async def release(self, key: str, token: str) -> None:
        """Forget the claim: the write definitely was not applied."""

    async def mark_unknown(self, key: str, token: str) -> None: ...
    async def resolve(self, key: str, applied: bool, result: Any) -> bool:
        """Settle an unknown outcome by hand. False if the key is not in that state."""

    async def request_approval(self, approval: Approval) -> Approval:
        """Insert, or return the live (unexpired, unconsumed) request with the same binding."""

    async def find_approval(self, binding: str) -> Approval | None: ...
    async def get_approval(self, approval_id: str) -> Approval | None: ...
    async def pending_approvals(self, tenant: str) -> list[Approval]: ...
    async def decide_approval(
        self, approval_id: str, approved: bool, approver: str, note: str
    ) -> bool: ...
    async def consume_approval(self, approval_id: str, binding: str) -> bool:
        """Use an approval once. False unless it is approved, unexpired and bound to this call."""

    async def reserve(
        self, key: str, amount: Decimal, limit: Decimal, window_s: float
    ) -> str | None:
        """Add usage if it fits in the window, returning an id for ``unreserve``."""

    async def unreserve(self, reservation: str) -> None: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_toolcall_writes (
  key TEXT PRIMARY KEY, state TEXT NOT NULL, token TEXT NOT NULL,
  lease_until DOUBLE PRECISION NOT NULL, result TEXT);
CREATE TABLE IF NOT EXISTS llm_toolcall_approvals (
  id TEXT PRIMARY KEY, binding TEXT NOT NULL, tenant TEXT NOT NULL, status TEXT NOT NULL,
  created_at DOUBLE PRECISION NOT NULL, expires_at DOUBLE PRECISION NOT NULL,
  approver TEXT NOT NULL, note TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS llm_toolcall_approvals_binding ON llm_toolcall_approvals (binding);
CREATE INDEX IF NOT EXISTS llm_toolcall_approvals_tenant ON llm_toolcall_approvals (tenant, status);
CREATE TABLE IF NOT EXISTS llm_toolcall_usage (
  id TEXT PRIMARY KEY, key TEXT NOT NULL, amount TEXT NOT NULL,
  expires_at DOUBLE PRECISION NOT NULL);
CREATE INDEX IF NOT EXISTS llm_toolcall_usage_key ON llm_toolcall_usage (key);
"""

T = TypeVar("T")


class Database(Protocol):
    """One open transaction. SQL uses ``?`` placeholders; rows are mappings."""

    def rows(self, sql: str, args: Sequence[Any]) -> list[Any]: ...
    def change(self, sql: str, args: Sequence[Any]) -> int:
        """Run a statement and return how many rows it touched."""


class SqlStore:
    """The store's logic, shared by every SQL database.

    A subclass supplies :meth:`_run`: call ``work(database, now)`` in one transaction, so that no
    other transaction with the same ``lock`` runs at the same time, and roll back if it raises.
    """

    async def _run(self, lock: str, work: Callable[[Database, float], T]) -> T:
        raise NotImplementedError

    async def claim(self, key: str, lease_s: float) -> Claim:
        token = new_id("lease")

        def work(db: Database, now: float) -> Claim:
            row = _first(db.rows("SELECT * FROM llm_toolcall_writes WHERE key=?", (key,)))
            if row and row["state"] == "succeeded":
                return Claim("succeeded", result=json.loads(row["result"]))
            if row and row["state"] == "in_progress" and row["lease_until"] > now:
                return Claim("in_progress")
            db.change("DELETE FROM llm_toolcall_writes WHERE key=?", (key,))
            db.change(
                "INSERT INTO llm_toolcall_writes (key, state, token, lease_until) "
                "VALUES (?, 'in_progress', ?, ?)",
                (key, token, now + lease_s),
            )
            return Claim("unknown" if row else "acquired", token)

        return await self._run(key, work)

    async def complete(self, key: str, token: str, result: Any) -> None:
        await self._settle(key, token, "succeeded", json.dumps(result))

    async def mark_unknown(self, key: str, token: str) -> None:
        await self._settle(key, token, "unknown", None)

    async def _settle(self, key: str, token: str, state: str, result: str | None) -> None:
        sql = (
            "UPDATE llm_toolcall_writes SET state=?, result=? "
            "WHERE key=? AND token=? AND state='in_progress'"
        )
        await self._run(key, lambda db, now: db.change(sql, (state, result, key, token)))

    async def release(self, key: str, token: str) -> None:
        sql = "DELETE FROM llm_toolcall_writes WHERE key=? AND token=? AND state='in_progress'"
        await self._run(key, lambda db, now: db.change(sql, (key, token)))

    async def resolve(self, key: str, applied: bool, result: Any) -> bool:
        def work(db: Database, now: float) -> bool:
            row = _first(db.rows("SELECT * FROM llm_toolcall_writes WHERE key=?", (key,)))
            stuck = row and (
                row["state"] == "unknown"
                or (row["state"] == "in_progress" and row["lease_until"] <= now)
            )
            if stuck and applied:
                db.change(
                    "UPDATE llm_toolcall_writes SET state='succeeded', result=? WHERE key=?",
                    (json.dumps(result), key),
                )
            elif stuck:
                db.change("DELETE FROM llm_toolcall_writes WHERE key=?", (key,))
            return bool(stuck)

        return await self._run(key, work)

    async def request_approval(self, approval: Approval) -> Approval:
        def work(db: Database, now: float) -> Approval:
            if live := _live(db, now, approval.binding):
                return live
            body = {k: v for k, v in approval.__dict__.items() if k not in _COLUMNS}
            values = [getattr(approval, name) for name in _COLUMNS]
            db.change(
                f"INSERT INTO llm_toolcall_approvals ({', '.join(_COLUMNS)}, body) "  # noqa: S608
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, json.dumps(body)),
            )
            return approval

        return await self._run(approval.binding, work)

    async def find_approval(self, binding: str) -> Approval | None:
        return await self._run(binding, lambda db, now: _live(db, now, binding))

    async def get_approval(self, approval_id: str) -> Approval | None:
        sql = "SELECT * FROM llm_toolcall_approvals WHERE id=?"
        row = await self._run(approval_id, lambda db, now: _first(db.rows(sql, (approval_id,))))
        return _approval(row) if row else None

    async def pending_approvals(self, tenant: str) -> list[Approval]:
        sql = (
            "SELECT * FROM llm_toolcall_approvals "
            "WHERE tenant=? AND status='pending' AND expires_at>? ORDER BY created_at, id"
        )
        rows = await self._run(tenant, lambda db, now: db.rows(sql, (tenant, now)))
        return [_approval(r) for r in rows]

    async def decide_approval(
        self, approval_id: str, approved: bool, approver: str, note: str
    ) -> bool:
        status = "approved" if approved else "denied"
        sql = (
            "UPDATE llm_toolcall_approvals SET status=?, approver=?, note=? "
            "WHERE id=? AND status='pending' AND expires_at>?"
        )
        args = (status, approver, note, approval_id)
        return await self._run(approval_id, lambda db, now: db.change(sql, (*args, now)) == 1)

    async def consume_approval(self, approval_id: str, binding: str) -> bool:
        sql = (
            "UPDATE llm_toolcall_approvals SET status='consumed' "
            "WHERE id=? AND binding=? AND status='approved' AND expires_at>?"
        )
        args = (approval_id, binding)
        return await self._run(approval_id, lambda db, now: db.change(sql, (*args, now)) == 1)

    async def reserve(
        self, key: str, amount: Decimal, limit: Decimal, window_s: float
    ) -> str | None:
        def work(db: Database, now: float) -> str | None:
            db.change("DELETE FROM llm_toolcall_usage WHERE key=? AND expires_at<=?", (key, now))
            rows = db.rows("SELECT amount FROM llm_toolcall_usage WHERE key=?", (key,))
            if sum((Decimal(r["amount"]) for r in rows), amount) > limit:
                return None
            reservation = new_id("use")
            db.change(
                "INSERT INTO llm_toolcall_usage (id, key, amount, expires_at) VALUES (?, ?, ?, ?)",
                (reservation, key, format(amount, "f"), now + window_s),
            )
            return reservation

        return await self._run(key, work)

    async def unreserve(self, reservation: str) -> None:
        sql = "DELETE FROM llm_toolcall_usage WHERE id=?"
        await self._run(reservation, lambda db, now: db.change(sql, (reservation,)))


_COLUMNS = (
    "id",
    "binding",
    "tenant",
    "status",
    "created_at",
    "expires_at",
    "approver",
    "note",
)


def _first(rows: list[Any]) -> Any:
    return rows[0] if rows else None


def _live(db: Database, now: float, binding: str) -> Approval | None:
    row = _first(
        db.rows(
            "SELECT * FROM llm_toolcall_approvals "
            "WHERE binding=? AND status!='consumed' AND expires_at>?",
            (binding, now),
        )
    )
    return _approval(row) if row else None


def _approval(row: Any) -> Approval:
    return Approval(**json.loads(row["body"]), **{name: row[name] for name in _COLUMNS})


class SqliteStore(SqlStore):
    """SQLite-backed store for one host. The default ``":memory:"`` ends with the process."""

    def __init__(self, path: str = ":memory:", *, clock: Clock = default_clock) -> None:
        if path != ":memory:":
            # The file holds call arguments and results, so create it private to this user.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.in_memory = path == ":memory:"
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        _upgrade(self._db)

    async def _run(self, lock: str, work: Callable[[Database, float], T]) -> T:
        # SQLite has one writer, so the immediate transaction already covers every ``lock``.
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                result = work(_Sqlite(self._db), self._clock())
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            return result

    def close(self) -> None:
        self._db.close()

    def __del__(self) -> None:
        if db := getattr(self, "_db", None):  # absent if opening the file failed
            db.close()


@dataclass(frozen=True)
class _Sqlite:
    db: sqlite3.Connection

    def rows(self, sql: str, args: Sequence[Any]) -> list[Any]:
        return self.db.execute(sql, args).fetchall()

    def change(self, sql: str, args: Sequence[Any]) -> int:
        return self.db.execute(sql, args).rowcount


def _upgrade(db: sqlite3.Connection) -> None:
    """Move the state of a 0.1.0 file, whose tables had no prefix. Losing it could repeat writes."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if any(
            column["name"] == "lease_until" for column in db.execute("PRAGMA table_info(writes)")
        ):
            db.execute(
                "INSERT INTO llm_toolcall_writes (key, state, token, lease_until, result) "
                "SELECT key, state, token, lease_until, result FROM writes"
            )
            db.execute(
                "INSERT INTO llm_toolcall_usage (id, key, amount, expires_at) "
                "SELECT id, key, amount, expires_at FROM usage"
            )
            for row in db.execute("SELECT * FROM approvals").fetchall():
                body = json.loads(row["body"])
                values = {**dict(row), "created_at": body.pop("created_at")}
                db.execute(
                    f"INSERT INTO llm_toolcall_approvals ({', '.join(_COLUMNS)}, body) "  # noqa: S608
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*(values[name] for name in _COLUMNS), json.dumps(body)),
                )
            for table in ("writes", "usage", "approvals"):
                db.execute(f"DROP TABLE {table}")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")
