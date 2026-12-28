import assert from "node:assert/strict";
import { test } from "node:test";
import { z } from "zod";
import { applied, NOT_APPLIED, RiskTier } from "../src/index.ts";
import { checkWrite } from "../src/testing.ts";
import { addRead, MANAGER, setup } from "./helpers.ts";

type Status = "by key" | "by account" | "throws" | "never" | "none";

function bank(options: { keyed?: boolean; status?: Status } = {}) {
  const { keyed = true, status = "by key" } = options;
  const { gateway, audit } = setup();
  const payments: { key: string | undefined; account: string }[] = [];
  gateway.tool({
    name: "pay",
    description: "Pay an account.",
    tier: RiskTier.IRREVERSIBLE,
    owner: "o",
    scopes: ["pay"],
    requires: ["login"],
    input: z.object({ account: z.string() }),
    run: ({ account }, { idempotencyKey: key }) => {
      if (!keyed || !payments.some((p) => p.key === key)) {
        payments.push({ key: keyed ? key : undefined, account });
      }
      return "paid";
    },
    ...(status !== "none" && {
      checkStatus: ({ account }: { account: string }, ctx: { idempotencyKey: string }) => {
        if (status === "throws") throw new Error("no");
        const found = payments.some((p) =>
          status === "by key"
            ? p.key === ctx.idempotencyKey
            : status === "by account" && p.account === account,
        );
        return found ? applied("paid") : NOT_APPLIED;
      },
    }),
  });
  const check = (more: Partial<Parameters<typeof checkWrite>[3]> = {}) =>
    checkWrite(gateway, "pay", { account: "a" }, { count: () => payments.length, ...more });
  return { gateway, audit, payments, check };
}

test("a safe write passes and leaves the gateway alone", async () => {
  const { check, payments, audit } = bank();
  assert.deepEqual(await check(), []);
  assert.equal(payments.length, 3);
  assert.deepEqual(audit.events, []);
});

test("each mistake is named", async () => {
  const cases: [Parameters<typeof bank>[0], RegExp[]][] = [
    [{ keyed: false, status: "never" }, [/Same key sent twice: applied 2/, /did not find/]],
    [{ status: "never" }, [/Lost reply: checkStatus did not find/]],
    [{ status: "by account" }, [/Lost request: checkStatus reported a change/]],
    [{ status: "throws" }, [/Lost reply: checkStatus gave no/, /Lost request: checkStatus gave/]],
    [{ status: "none" }, [/Add checkStatus/]],
  ];
  for (const [options, expected] of cases) {
    const found = await bank(options).check();
    assert.equal(found.length, expected.length, found.join("\n"));
    expected.forEach((pattern, i) => {
      assert.match(found[i]!, pattern);
    });
  }
});

test("a system without keys can rely on checkStatus", async () => {
  const { check, payments } = bank({ keyed: false, status: "by account" });
  const reset = () => payments.splice(0);
  assert.deepEqual(await check({ deduplicates: false, reset }), []);
});

test("a check that shows nothing does not pass", async () => {
  const { check, gateway } = bank();
  assert.match((await check({ count: () => 0 }))[0]!, /count went up by 0/);
  assert.match((await check({ principal: MANAGER }))[0]!, /insufficient_scope/);
  addRead(gateway);
  for (const name of ["get_customer", "nope"]) {
    await assert.rejects(checkWrite(gateway, name, {}, { count: () => 0 }), /not a registered/);
  }
});
