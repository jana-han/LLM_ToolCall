"""Durable state: idempotency records, approvals and usage windows.

``SqliteStore`` suits one host. For several hosts, implement the ``Store`` protocol on your shared
database; each method must be atomic.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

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


_SCHEMA = """
CREATE TABLE IF NOT EXISTS writes (
  key TEXT PRIMARY KEY, state TEXT NOT NULL, token TEXT NOT NULL,
  lease_until REAL NOT NULL, result TEXT);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, binding TEXT NOT NULL, tenant TEXT NOT NULL, status TEXT NOT NULL,
  expires_at REAL NOT NULL, approver TEXT NOT NULL, note TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS approvals_binding ON approvals (binding);
CREATE TABLE IF NOT EXISTS usage (
  id TEXT PRIMARY KEY, key TEXT NOT NULL, amount TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS usage_key ON usage (key);
"""


class SqliteStore:
    """SQLite-backed store. The default ``":memory:"`` is lost when the process ends."""

    def __init__(self, path: str = ":memory:", *, clock: Clock = default_clock) -> None:
        if path != ":memory:":
            # The file holds call arguments and results, so create it private to this user.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def close(self) -> None:
        self._db.close()

    def __del__(self) -> None:
        if db := getattr(self, "_db", None):  # absent if opening the file failed
            db.close()

    async def claim(self, key: str, lease_s: float) -> Claim:
        now, token = self._clock(), new_id("lease")
        with self._tx() as db:
            row = db.execute("SELECT * FROM writes WHERE key=?", (key,)).fetchone()
            if row and row["state"] == "succeeded":
                return Claim("succeeded", result=json.loads(row["result"]))
            if row and row["state"] == "in_progress" and row["lease_until"] > now:
                return Claim("in_progress")
            db.execute(
                "INSERT OR REPLACE INTO writes VALUES (?, 'in_progress', ?, ?, NULL)",
                (key, token, now + lease_s),
            )
            return Claim("unknown" if row else "acquired", token)

    async def complete(self, key: str, token: str, result: Any) -> None:
        self._settle(key, token, "succeeded", json.dumps(result))

    async def mark_unknown(self, key: str, token: str) -> None:
        self._settle(key, token, "unknown", None)

    def _settle(self, key: str, token: str, state: str, result: str | None) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE writes SET state=?, result=? WHERE key=? AND token=? "
                "AND state='in_progress'",
                (state, result, key, token),
            )

    async def release(self, key: str, token: str) -> None:
        with self._tx() as db:
            db.execute(
                "DELETE FROM writes WHERE key=? AND token=? AND state='in_progress'", (key, token)
            )

    async def resolve(self, key: str, applied: bool, result: Any) -> bool:
        now = self._clock()
        with self._tx() as db:
            row = db.execute("SELECT * FROM writes WHERE key=?", (key,)).fetchone()
            stuck = row and (
                row["state"] == "unknown"
                or (row["state"] == "in_progress" and row["lease_until"] <= now)
            )
            if stuck and applied:
                db.execute(
                    "UPDATE writes SET state='succeeded', result=? WHERE key=?",
                    (json.dumps(result), key),
                )
            elif stuck:
                db.execute("DELETE FROM writes WHERE key=?", (key,))
            return bool(stuck)

    async def request_approval(self, approval: Approval) -> Approval:
        with self._tx() as db:
            if live := self._live(db, approval.binding):
                return live
            body = {k: v for k, v in approval.__dict__.items() if k not in _COLUMNS}
            db.execute(
                "INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?)",
                (
                    approval.id,
                    approval.binding,
                    approval.tenant,
                    approval.status,
                    approval.expires_at,
                    approval.approver,
                    approval.note,
                    json.dumps(body),
                ),
            )
            return approval

    def _live(self, db: sqlite3.Connection, binding: str) -> Approval | None:
        row = db.execute(
            "SELECT * FROM approvals WHERE binding=? AND status!='consumed' AND expires_at>?",
            (binding, self._clock()),
        ).fetchone()
        return _approval(row) if row else None

    async def find_approval(self, binding: str) -> Approval | None:
        with self._tx() as db:
            return self._live(db, binding)

    async def get_approval(self, approval_id: str) -> Approval | None:
        with self._tx() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return _approval(row) if row else None

    async def pending_approvals(self, tenant: str) -> list[Approval]:
        with self._tx() as db:
            rows = db.execute(
                "SELECT * FROM approvals WHERE tenant=? AND status='pending' AND expires_at>? "
                "ORDER BY rowid",
                (tenant, self._clock()),
            ).fetchall()
        return [_approval(r) for r in rows]

    async def decide_approval(
        self, approval_id: str, approved: bool, approver: str, note: str
    ) -> bool:
        with self._tx() as db:
            cur = db.execute(
                "UPDATE approvals SET status=?, approver=?, note=? "
                "WHERE id=? AND status='pending' AND expires_at>?",
                ("approved" if approved else "denied", approver, note, approval_id, self._clock()),
            )
            return cur.rowcount == 1

    async def consume_approval(self, approval_id: str, binding: str) -> bool:
        with self._tx() as db:
            cur = db.execute(
                "UPDATE approvals SET status='consumed' "
                "WHERE id=? AND binding=? AND status='approved' AND expires_at>?",
                (approval_id, binding, self._clock()),
            )
            return cur.rowcount == 1

    async def reserve(
        self, key: str, amount: Decimal, limit: Decimal, window_s: float
    ) -> str | None:
        now = self._clock()
        with self._tx() as db:
            db.execute("DELETE FROM usage WHERE expires_at<=?", (now,))
            rows = db.execute("SELECT amount FROM usage WHERE key=?", (key,)).fetchall()
            if sum((Decimal(r["amount"]) for r in rows), amount) > limit:
                return None
            reservation = new_id("use")
            db.execute(
                "INSERT INTO usage VALUES (?,?,?,?)",
                (reservation, key, str(amount), now + window_s),
            )
            return reservation

    async def unreserve(self, reservation: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM usage WHERE id=?", (reservation,))


_COLUMNS = frozenset({"id", "binding", "tenant", "status", "expires_at", "approver", "note"})


def _approval(row: sqlite3.Row) -> Approval:
    columns = {name: row[name] for name in _COLUMNS}
    return Approval(**json.loads(row["body"]), **columns)
