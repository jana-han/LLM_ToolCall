import { closeSync, openSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { SCHEMA, SqlStore, type Work } from "./sql.ts";

/** Durable state for one host, in a file. */
export class SqliteStore extends SqlStore {
  readonly inMemory: boolean;
  readonly #db: DatabaseSync;
  readonly #clock: () => number;

  constructor(path: string, options: { clock?: () => number } = {}) {
    super();
    const file = path !== ":memory:";
    this.inMemory = !file;
    // The file holds call arguments and results, so create it private to this user.
    if (file) closeSync(openSync(path, "a", 0o600));
    this.#clock = options.clock ?? Date.now;
    this.#db = new DatabaseSync(path);
    this.#db.exec("PRAGMA busy_timeout=10000");
    if (file) this.#db.exec("PRAGMA journal_mode=WAL");
    this.#db.exec(SCHEMA);
  }

  // No awaits inside, so transactions in one process cannot interleave.
  protected override async run<T>(_lock: string, work: (now: number) => Work<T>): Promise<T> {
    this.#db.exec("BEGIN IMMEDIATE");
    try {
      const steps = work(this.#clock() / 1000);
      let step = steps.next();
      while (!step.done) {
        const statement = this.#db.prepare(step.value.sql);
        const { args } = step.value;
        step = steps.next(
          step.value.sql.startsWith("SELECT")
            ? { rows: statement.all(...args), count: 0 }
            : { rows: [], count: Number(statement.run(...args).changes) },
        );
      }
      this.#db.exec("COMMIT");
      return step.value;
    } catch (error) {
      if (this.#db.isOpen) this.#db.exec("ROLLBACK");
      throw error;
    }
  }

  close(): void {
    this.#db.close();
  }
}
