// One contract for every store. Set TEST_POSTGRES_URL to include PostgreSQL.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";
import pg from "pg";
import { type Approval, MemoryStore, RiskTier, type Store } from "../src/index.ts";
import { PostgresStore } from "../src/postgres.ts";
import { SqliteStore } from "../src/sqlite.ts";
import { toUnits } from "../src/types.ts";
import { addWrite, Clock, MANAGER, session, setup } from "./helpers.ts";

const url = process.env.TEST_POSTGRES_URL;
const pool = new pg.Pool({ connectionString: url });
const folder = mkdtempSync(join(tmpdir(), "store-"));
after(async () => {
  await pool.end();
  rmSync(folder, { recursive: true });
});

const stores: Record<string, (clock?: () => number) => Store | Promise<Store>> = {
  memory: (clock) => new MemoryStore({ clock: clock! }),
  sqlite: (clock) => new SqliteStore(join(folder, randomUUID()), { clock: clock! }),
};
if (url) stores.postgres = (clock) => PostgresStore.create(pool, { clock: clock! });

for (const [name, create] of Object.entries(stores)) {
  describe(name, () => {
    const start = async () => {
      const clock = new Clock();
      return { clock, store: await create(clock.read), key: randomUUID() };
    };

    test("claims", async () => {
      const { store, clock, key } = await start();
      const first: any = await store.claim(key, 10_000);
      assert.equal(first.state, "acquired");
      assert.equal((await store.claim(key, 10_000)).state, "in_progress");
      await store.complete(key, "someone else", 1);
      assert.equal((await store.claim(key, 10_000)).state, "in_progress");

      clock.now += 10_001;
      const second: any = await store.claim(key, 10_000);
      assert.equal(second.state, "unknown");
      await store.complete(key, first.token, "late"); // lost its lease, so it may not settle
      assert.equal((await store.claim(key, 10_000)).state, "in_progress");
      await store.complete(key, second.token, { a: [1, null, "é"] });
      const result = { a: [1, null, "é"] };
      assert.deepEqual(await store.claim(key, 10_000), { state: "succeeded", result });
    });

    test("release and resolve", async () => {
      const { store, clock, key } = await start();
      await store.release(key, ((await store.claim(key, 10_000)) as any).token);
      const claim: any = await store.claim(key, 10_000);
      assert.equal(claim.state, "acquired");
      assert.equal(await store.resolve(key, true, 1), false);
      await store.markUnknown(key, claim.token);
      assert.ok(await store.resolve(key, false, null));
      await store.claim(key, 10_000);
      clock.now += 10_001; // an expired lease can be settled too
      assert.ok(await store.resolve(key, true, "by hand"));
      assert.equal(((await store.claim(key, 10_000)) as any).result, "by hand");
    });

    test("one of many claims wins", async () => {
      const { store, key } = await start();
      const claims = await Promise.all(Array.from({ length: 20 }, () => store.claim(key, 10_000)));
      assert.equal(claims.filter((c) => c.state === "acquired").length, 1);
      assert.equal(claims.filter((c) => c.state === "in_progress").length, 19);
    });

    test("reservations never exceed the limit", async () => {
      const { store, clock, key } = await start();
      const reserve = (n: string) => store.reserve(key, toUnits(n), toUnits("0.3"), 60_000);
      const held = (await Promise.all(Array.from({ length: 20 }, () => reserve("0.1")))).filter(
        (r) => r !== undefined,
      );
      assert.equal(held.length, 3); // exact decimals: 0.1 three times is 0.3
      await store.unreserve(held[0]!);
      assert.ok(await reserve("0.1"));
      assert.equal(await reserve("0.1"), undefined);
      clock.now += 60_001;
      assert.ok(await reserve("0.3"));
    });

    test("approvals", async () => {
      const { store, clock, key } = await start();
      const asked: Approval = {
        id: `apr_${key}`,
        binding: key,
        tool: "t",
        arguments: { n: 1 },
        principal: "u",
        tenant: key,
        agent: "a",
        taskId: "t",
        callId: "c",
        reason: "r",
        preview: null,
        createdAt: clock.now,
        expiresAt: clock.now + 100_123,
        status: "pending",
        approver: "",
        note: "",
      };
      const got = await Promise.all(
        Array.from({ length: 10 }, (_, n) =>
          store.requestApproval({ ...asked, id: `apr_${key}${n}` }),
        ),
      );
      const one = got[0]!;
      assert.equal(new Set(got.map((a) => a.id)).size, 1);
      assert.deepEqual(await store.pendingApprovals(key), [one]);
      assert.deepEqual(await store.pendingApprovals("x"), []);
      assert.deepEqual(await store.getApproval(one.id), one);
      assert.equal(await store.getApproval("nope"), undefined);
      assert.equal(await store.consumeApproval(one.id, key), false);

      assert.ok(await store.decideApproval(one.id, true, "alex", "fine"));
      assert.equal(await store.decideApproval(one.id, false, "alex", ""), false);
      const decided = { ...one, status: "approved", approver: "alex", note: "fine" };
      assert.deepEqual(await store.findApproval(key), decided);
      assert.equal(await store.consumeApproval(one.id, "another call"), false);
      const used = await Promise.all(
        Array.from({ length: 10 }, () => store.consumeApproval(one.id, key)),
      );
      assert.equal(used.filter(Boolean).length, 1);
      assert.equal(await store.findApproval(key), undefined);

      await store.requestApproval({ ...asked, id: `late${key}` });
      clock.now += 100_124;
      assert.equal(await store.decideApproval(`late${key}`, true, "alex", ""), false);
    });

    test("two gateways share state", async () => {
      const { store, clock, key: taskId } = await start();
      const gateways = [1, 2].map(() => setup({ store, clock: clock.read }).gateway);
      const ran = gateways.map((gw) =>
        addWrite(gw, { tier: RiskTier.IRREVERSIBLE, scopes: ["tickets:write"] }),
      );
      const { approvalId } = await session(gateways[0]!, { taskId }).call("create_ticket", {
        title: "a",
      });
      await gateways[1]!.approve(approvalId!, MANAGER);
      const results = await Promise.all(
        [0, 1, 0, 1, 0, 1].map((i) => session(gateways[i]!, { taskId }).resume(approvalId!)),
      );
      assert.equal(ran.flat().length, 1);
      assert.ok(results.some((r) => r.ok));
    });
  });
}

test("a SQLite store survives a restart and holds interrupted work", async () => {
  const path = join(folder, "restart");
  const store = new SqliteStore(path);
  const { token } = (await store.claim("done", 10_000)) as any;
  await store.complete("done", token, "result");
  await store.claim("interrupted", 0);
  store.close();
  const again = new SqliteStore(path);
  assert.equal((await again.claim("done", 1)).state, "succeeded");
  assert.equal((await again.claim("interrupted", 1)).state, "unknown");
  again.close();
});

test("PostgreSQL uses its own clock and rolls back on errors", { skip: !url }, async () => {
  const store = await PostgresStore.create(pool, { createTables: false });
  const key = randomUUID();
  assert.equal((await store.claim(key, 0)).state, "acquired");
  assert.equal((await store.claim(key, 60_000)).state, "unknown");
  assert.equal((await store.claim(key, 60_000)).state, "in_progress");
  await assert.rejects(store.claim("nul\0byte", 1));
  assert.equal((await store.claim(key, 1)).state, "in_progress");
});
