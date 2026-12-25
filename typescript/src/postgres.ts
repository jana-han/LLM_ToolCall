import { SCHEMA, SqlStore, type Work } from "./sql.ts";

export { SCHEMA } from "./sql.ts";

interface Connection {
  query(sql: string, args?: any[]): Promise<{ rows: any[]; rowCount: number | null }>;
  release(error?: Error | boolean): void;
}
/** The part of a `pg.Pool` this store uses. */
export interface Pool {
  connect(): Promise<Connection>;
}

/**
 * Shared state for several processes and hosts. Time comes from the database, so clock differences
 * between hosts cannot shorten a lease. You own the pool, and close it.
 */
export class PostgresStore extends SqlStore {
  readonly #pool: Pool;
  readonly #clock: (() => number) | undefined;

  private constructor(pool: Pool, clock?: () => number) {
    super();
    this.#pool = pool;
    this.#clock = clock;
  }

  /**
   * Connect, creating missing tables unless `createTables` is false. In that case run the exported
   * `SCHEMA` in your migrations. `clock` replaces the database clock, for tests.
   */
  static async create(
    pool: Pool,
    options: { createTables?: boolean; clock?: () => number } = {},
  ): Promise<PostgresStore> {
    const store = new PostgresStore(pool, options.clock);
    // Under a lock, or two hosts starting together would race to create a table.
    if (options.createTables ?? true) {
      await store.#transaction("schema", (connection) => connection.query(SCHEMA));
    }
    return store;
  }

  protected override run<T>(lock: string, work: (now: number) => Work<T>): Promise<T> {
    return this.#transaction(lock, async (connection) => {
      const now = this.#clock
        ? this.#clock() / 1000
        : (await connection.query("SELECT extract(epoch FROM clock_timestamp())::float8 AS now"))
            .rows[0].now;
      const steps = work(now);
      let step = steps.next();
      while (!step.done) {
        let n = 0;
        const sql = step.value.sql.replace(/\?/g, () => `$${++n}`);
        const { rows, rowCount } = await connection.query(sql, step.value.args);
        step = steps.next({ rows, count: rowCount ?? 0 });
      }
      return step.value;
    });
  }

  async #transaction<T>(lock: string, body: (connection: Connection) => Promise<T>): Promise<T> {
    const connection = await this.#pool.connect();
    let broken: Error | undefined;
    try {
      await connection.query("BEGIN");
      // Row locks cannot cover a row that does not exist yet. This is held until the commit.
      await connection.query("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [
        `llm_toolcall:${lock}`,
      ]);
      const result = await body(connection);
      await connection.query("COMMIT");
      return result;
    } catch (error) {
      await connection.query("ROLLBACK").catch((e) => {
        broken = e;
      });
      throw error;
    } finally {
      connection.release(broken);
    }
  }
}
