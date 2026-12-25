import { closeSync, existsSync, fsyncSync, openSync, readFileSync, writeSync } from "node:fs";
import { digest, type JsonObject } from "./types.ts";

export interface AuditSink {
  /** Persist one event, or throw. If this throws, the gateway does not run the tool. */
  write(event: JsonObject): void | Promise<void>;
}

/** Default sink: one JSON line per event on stderr. */
export class ConsoleAudit implements AuditSink {
  write(event: JsonObject): void {
    console.error(JSON.stringify(event));
  }
}

/** Keeps events in an array, for tests. */
export class MemoryAudit implements AuditSink {
  readonly events: any[] = [];
  write(event: JsonObject): void {
    this.events.push(event);
  }
}

/** The hash chain does not verify. */
export class AuditTampered extends Error {
  override readonly name = "AuditTampered";
}

type Key = string | Uint8Array | undefined;

/**
 * Append-only JSON lines, each chained to the one before by hash.
 *
 * Give a `key` held outside this host's reach, or anyone who can edit the file can rebuild the
 * chain. Removing the newest lines is not detectable, so also ship events to separate storage.
 * Use one file per process.
 */
export class JsonlAudit implements AuditSink {
  readonly #key: Key;
  readonly #file: number;
  #previous: string;

  constructor(path: string, options: { key?: string | Uint8Array } = {}) {
    this.#key = options.key;
    this.#previous = existsSync(path) ? walk(path, this.#key).last : "";
    this.#file = openSync(path, "a", 0o600);
  }

  write(event: JsonObject): void {
    const record = { event, previous: this.#previous };
    const hash = digest(record, this.#key);
    writeSync(this.#file, `${JSON.stringify({ ...record, hash })}\n`);
    fsyncSync(this.#file);
    this.#previous = hash;
  }

  get keyed(): boolean {
    return this.#key !== undefined;
  }

  close(): void {
    closeSync(this.#file);
  }
}

/** Check a {@link JsonlAudit} file. Returns the number of events, or throws AuditTampered. */
export function verifyAudit(path: string, options: { key?: string | Uint8Array } = {}): number {
  return walk(path, options.key).count;
}

function walk(path: string, key: Key): { count: number; last: string } {
  let last = "";
  let count = 0;
  for (const line of readFileSync(path, "utf8").split("\n")) {
    if (!line) continue;
    count++;
    let valid = false;
    try {
      const { event, previous, hash } = JSON.parse(line);
      valid = previous === last && hash === digest({ event, previous }, key);
      last = hash;
    } catch {
      // not a record
    }
    if (!valid) throw new AuditTampered(`${path}: line ${count} does not verify`);
  }
  return { count, last };
}
