import type { Approval, Claim, Store } from "./store.ts";
import { fromUnits, type Json, newId, toUnits } from "./types.ts";

/** The same tables as the Python package, so one approval screen can serve both. */
export const SCHEMA = `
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
`;

export type Param = string | number | null;
export interface Query {
  sql: string;
  args: Param[];
}
export interface Answer {
  rows: any[];
  count: number;
}
/** A transaction body. It yields queries, so synchronous and async drivers can both run it. */
export type Work<T> = Generator<Query, T, Answer>;

const q = (sql: string, ...args: Param[]): Query => ({ sql, args });

/**
 * The store's logic, shared by every SQL database. Times in the database are in seconds.
 *
 * A subclass supplies `run`: run the work in one transaction, so that no other transaction with the
 * same `lock` runs at the same time, and roll back if it throws. `now` is in seconds.
 */
export abstract class SqlStore implements Store {
  protected abstract run<T>(lock: string, work: (now: number) => Work<T>): Promise<T>;

  claim(key: string, leaseMs: number): Promise<Claim> {
    return this.run(key, function* (now): Work<Claim> {
      const [row] = (yield q("SELECT * FROM llm_toolcall_writes WHERE key=?", key)).rows;
      if (row?.state === "succeeded") return { state: "succeeded", result: JSON.parse(row.result) };
      if (row?.state === "in_progress" && row.lease_until > now) return { state: "in_progress" };
      const token = newId("lease");
      yield q("DELETE FROM llm_toolcall_writes WHERE key=?", key);
      yield q(
        "INSERT INTO llm_toolcall_writes (key, state, token, lease_until) " +
          "VALUES (?, 'in_progress', ?, ?)",
        key,
        token,
        now + leaseMs / 1000,
      );
      return { state: row ? "unknown" : "acquired", token };
    });
  }

  async complete(key: string, token: string, result: Json): Promise<void> {
    await this.#settle(key, token, "succeeded", JSON.stringify(result));
  }

  async markUnknown(key: string, token: string): Promise<void> {
    await this.#settle(key, token, "unknown", null);
  }

  #settle(key: string, token: string, state: string, result: string | null): Promise<number> {
    return this.#change(
      key,
      "UPDATE llm_toolcall_writes SET state=?, result=? " +
        "WHERE key=? AND token=? AND state='in_progress'",
      state,
      result,
      key,
      token,
    );
  }

  async release(key: string, token: string): Promise<void> {
    await this.#change(
      key,
      "DELETE FROM llm_toolcall_writes WHERE key=? AND token=? AND state='in_progress'",
      key,
      token,
    );
  }

  resolve(key: string, applied: boolean, result: Json): Promise<boolean> {
    return this.run(key, function* (now): Work<boolean> {
      const [row] = (yield q("SELECT * FROM llm_toolcall_writes WHERE key=?", key)).rows;
      const stuck =
        row?.state === "unknown" || (row?.state === "in_progress" && row.lease_until <= now);
      if (!stuck) return false;
      yield applied
        ? q(
            "UPDATE llm_toolcall_writes SET state='succeeded', result=? WHERE key=?",
            JSON.stringify(result),
            key,
          )
        : q("DELETE FROM llm_toolcall_writes WHERE key=?", key);
      return true;
    });
  }

  requestApproval(a: Approval): Promise<Approval> {
    return this.run(a.binding, function* (now): Work<Approval> {
      const existing = yield* live(now, a.binding);
      if (existing) return existing;
      const body = {
        tool: a.tool,
        arguments: a.arguments,
        principal: a.principal,
        agent: a.agent,
        task_id: a.taskId,
        call_id: a.callId,
        reason: a.reason,
        preview: a.preview,
      };
      yield q(
        "INSERT INTO llm_toolcall_approvals (id, binding, tenant, status, created_at, " +
          "expires_at, approver, note, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        a.id,
        a.binding,
        a.tenant,
        a.status,
        a.createdAt / 1000,
        a.expiresAt / 1000,
        a.approver,
        a.note,
        JSON.stringify(body),
      );
      return a;
    });
  }

  findApproval(binding: string): Promise<Approval | undefined> {
    return this.run(binding, (now) => live(now, binding));
  }

  getApproval(id: string): Promise<Approval | undefined> {
    return this.run(id, function* (): Work<Approval | undefined> {
      const [row] = (yield q("SELECT * FROM llm_toolcall_approvals WHERE id=?", id)).rows;
      return row && approval(row);
    });
  }

  pendingApprovals(tenant: string): Promise<Approval[]> {
    return this.run(tenant, function* (now): Work<Approval[]> {
      const { rows } = yield q(
        "SELECT * FROM llm_toolcall_approvals " +
          "WHERE tenant=? AND status='pending' AND expires_at>? ORDER BY created_at, id",
        tenant,
        now,
      );
      return rows.map(approval);
    });
  }

  decideApproval(id: string, ok: boolean, approver: string, note: string): Promise<boolean> {
    return this.run(id, function* (now): Work<boolean> {
      const { count } = yield q(
        "UPDATE llm_toolcall_approvals SET status=?, approver=?, note=? " +
          "WHERE id=? AND status='pending' AND expires_at>?",
        ok ? "approved" : "denied",
        approver,
        note,
        id,
        now,
      );
      return count === 1;
    });
  }

  consumeApproval(id: string, binding: string): Promise<boolean> {
    return this.run(id, function* (now): Work<boolean> {
      const { count } = yield q(
        "UPDATE llm_toolcall_approvals SET status='consumed' " +
          "WHERE id=? AND binding=? AND status='approved' AND expires_at>?",
        id,
        binding,
        now,
      );
      return count === 1;
    });
  }

  reserve(
    key: string,
    units: bigint,
    limit: bigint,
    windowMs: number,
  ): Promise<string | undefined> {
    return this.run(key, function* (now): Work<string | undefined> {
      yield q("DELETE FROM llm_toolcall_usage WHERE key=? AND expires_at<=?", key, now);
      const { rows } = yield q("SELECT amount FROM llm_toolcall_usage WHERE key=?", key);
      if (rows.reduce((sum, r) => sum + toUnits(r.amount), units) > limit) return undefined;
      const id = newId("use");
      yield q(
        "INSERT INTO llm_toolcall_usage (id, key, amount, expires_at) VALUES (?, ?, ?, ?)",
        id,
        key,
        fromUnits(units),
        now + windowMs / 1000,
      );
      return id;
    });
  }

  async unreserve(reservation: string): Promise<void> {
    await this.#change(reservation, "DELETE FROM llm_toolcall_usage WHERE id=?", reservation);
  }

  #change(lock: string, sql: string, ...args: Param[]): Promise<number> {
    return this.run(lock, function* (): Work<number> {
      return (yield q(sql, ...args)).count;
    });
  }
}

function* live(now: number, binding: string): Work<Approval | undefined> {
  const { rows } = yield q(
    "SELECT * FROM llm_toolcall_approvals WHERE binding=? AND status!='consumed' AND expires_at>?",
    binding,
    now,
  );
  return rows[0] && approval(rows[0]);
}

function approval(row: any): Approval {
  const { task_id, call_id, ...body } = JSON.parse(row.body);
  return {
    ...body,
    id: row.id,
    binding: row.binding,
    tenant: row.tenant,
    status: row.status,
    approver: row.approver,
    note: row.note,
    taskId: task_id,
    callId: call_id,
    createdAt: Math.round(row.created_at * 1000),
    expiresAt: Math.round(row.expires_at * 1000),
  };
}
