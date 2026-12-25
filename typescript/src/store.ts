import { type Json, type JsonObject, newId } from "./types.ts";

/** `acquired` and `unknown` both give the caller the lease, identified by `token`. */
export type Claim =
  | { state: "acquired" | "unknown"; token: string }
  | { state: "in_progress" }
  | { state: "succeeded"; result: Json };

/** A request for a person to approve one exact call. Times are milliseconds since the epoch. */
export interface Approval {
  id: string;
  binding: string;
  tool: string;
  arguments: JsonObject;
  principal: string;
  tenant: string;
  agent: string;
  taskId: string;
  callId: string;
  reason: string;
  preview: Json;
  createdAt: number;
  expiresAt: number;
  status: "pending" | "approved" | "denied" | "consumed";
  approver: string;
  note: string;
}

/** Durable state. Each method must be atomic across every process that shares it. */
export interface Store {
  /** Start a write. An expired lease counts as `unknown`, never as free. */
  claim(key: string, leaseMs: number): Promise<Claim>;
  complete(key: string, token: string, result: Json): Promise<void>;
  /** Forget the claim: the write definitely was not applied. */
  release(key: string, token: string): Promise<void>;
  markUnknown(key: string, token: string): Promise<void>;
  /** Settle an unknown outcome by hand. False if the key is not in that state. */
  resolve(key: string, applied: boolean, result: Json): Promise<boolean>;
  /** Insert, or return the live (unexpired, unconsumed) request with the same binding. */
  requestApproval(approval: Approval): Promise<Approval>;
  findApproval(binding: string): Promise<Approval | undefined>;
  getApproval(id: string): Promise<Approval | undefined>;
  pendingApprovals(tenant: string): Promise<Approval[]>;
  decideApproval(id: string, approved: boolean, approver: string, note: string): Promise<boolean>;
  /** Use an approval once. False unless it is approved, unexpired and bound to this call. */
  consumeApproval(id: string, binding: string): Promise<boolean>;
  /** Add usage (from `toUnits`) if it fits in the window, returning an id for `unreserve`. */
  reserve(key: string, units: bigint, limit: bigint, windowMs: number): Promise<string | undefined>;
  unreserve(reservation: string): Promise<void>;
}

interface Write {
  state: "in_progress" | "succeeded" | "unknown";
  token: string;
  leaseUntil: number;
  result: Json;
}

/** State for one process, lost when it ends. For tests and first steps, not for real writes. */
export class MemoryStore implements Store {
  readonly inMemory = true;
  readonly #now: () => number;
  readonly #writes = new Map<string, Write>();
  readonly #approvals = new Map<string, Approval>();
  readonly #usage = new Map<string, { key: string; units: bigint; expiresAt: number }>();

  constructor(options: { clock?: () => number } = {}) {
    this.#now = options.clock ?? Date.now;
  }

  async claim(key: string, leaseMs: number): Promise<Claim> {
    const row = this.#writes.get(key);
    if (row?.state === "succeeded")
      return { state: "succeeded", result: structuredClone(row.result) };
    if (row?.state === "in_progress" && row.leaseUntil > this.#now())
      return { state: "in_progress" };
    const token = newId("lease");
    const leaseUntil = this.#now() + leaseMs;
    this.#writes.set(key, { state: "in_progress", token, leaseUntil, result: null });
    return { state: row ? "unknown" : "acquired", token };
  }

  #held(key: string, token: string): Write | undefined {
    const row = this.#writes.get(key);
    return row?.state === "in_progress" && row.token === token ? row : undefined;
  }

  async complete(key: string, token: string, result: Json): Promise<void> {
    const row = this.#held(key, token);
    if (row) Object.assign(row, { state: "succeeded", result: structuredClone(result) });
  }

  async release(key: string, token: string): Promise<void> {
    if (this.#held(key, token)) this.#writes.delete(key);
  }

  async markUnknown(key: string, token: string): Promise<void> {
    const row = this.#held(key, token);
    if (row) row.state = "unknown";
  }

  async resolve(key: string, applied: boolean, result: Json): Promise<boolean> {
    const row = this.#writes.get(key);
    const stuck =
      row?.state === "unknown" || (row?.state === "in_progress" && row.leaseUntil <= this.#now());
    if (!row || !stuck) return false;
    if (applied) Object.assign(row, { state: "succeeded", result: structuredClone(result) });
    else this.#writes.delete(key);
    return true;
  }

  #live(binding: string): Approval | undefined {
    return [...this.#approvals.values()].find(
      (a) => a.binding === binding && a.status !== "consumed" && a.expiresAt > this.#now(),
    );
  }

  async requestApproval(approval: Approval): Promise<Approval> {
    const live = this.#live(approval.binding);
    if (!live) this.#approvals.set(approval.id, structuredClone(approval));
    return structuredClone(live ?? approval);
  }

  async findApproval(binding: string): Promise<Approval | undefined> {
    return structuredClone(this.#live(binding));
  }

  async getApproval(id: string): Promise<Approval | undefined> {
    return structuredClone(this.#approvals.get(id));
  }

  async pendingApprovals(tenant: string): Promise<Approval[]> {
    const now = this.#now();
    return [...this.#approvals.values()]
      .filter((a) => a.tenant === tenant && a.status === "pending" && a.expiresAt > now)
      .map((a) => structuredClone(a));
  }

  async decideApproval(id: string, ok: boolean, approver: string, note: string): Promise<boolean> {
    const row = this.#approvals.get(id);
    if (row?.status !== "pending" || row.expiresAt <= this.#now()) return false;
    Object.assign(row, { status: ok ? "approved" : "denied", approver, note });
    return true;
  }

  async consumeApproval(id: string, binding: string): Promise<boolean> {
    const row = this.#approvals.get(id);
    const usable = row?.status === "approved" && row.expiresAt > this.#now();
    if (!usable || row.binding !== binding) return false;
    row.status = "consumed";
    return true;
  }

  async reserve(
    key: string,
    units: bigint,
    limit: bigint,
    windowMs: number,
  ): Promise<string | undefined> {
    let used = 0n;
    for (const [id, row] of this.#usage) {
      if (row.expiresAt <= this.#now()) this.#usage.delete(id);
      else if (row.key === key) used += row.units;
    }
    if (used + units > limit) return undefined;
    const id = newId("use");
    this.#usage.set(id, { key, units, expiresAt: this.#now() + windowMs });
    return id;
  }

  async unreserve(reservation: string): Promise<void> {
    this.#usage.delete(reservation);
  }
}
