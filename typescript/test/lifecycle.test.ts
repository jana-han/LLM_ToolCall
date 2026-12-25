import assert from "node:assert/strict";
import { test } from "node:test";
import { z } from "zod";
import { OutcomeUnknown, RiskTier, ToolError, type ToolSettings } from "../src/index.ts";
import { addWrite, MANAGER, session, setup } from "./helpers.ts";

type Refund = ToolSettings<{ orderId: string; amount: number }>;
const GOOD = { orderId: "A", total: 5 };

function shop(answer: unknown = GOOD, options: Partial<Refund> = {}) {
  const all = setup();
  const refunds: string[] = [];
  all.gateway.tool({
    name: "get_order",
    description: "Look up one order.",
    tier: RiskTier.READ,
    owner: "orders",
    input: z.object({ orderId: z.string() }),
    output: z.object({ orderId: z.string(), total: z.int() }),
    run: ({ orderId }) => {
      if (orderId === "missing") throw new ToolError("No such order.");
      return answer;
    },
  });
  all.gateway.tool({
    name: "refund",
    description: "Refund an order.",
    tier: RiskTier.REVERSIBLE_WRITE,
    owner: "payments",
    scopes: ["refunds:write"],
    input: z.object({ orderId: z.string(), amount: z.int() }),
    requires: [{ tool: "get_order", same: ["orderId"] }],
    run: ({ orderId }) => {
      refunds.push(orderId);
      return { refundId: "R1" };
    },
    ...options,
  });
  return { ...all, refunds };
}
const pay = (orderId: string) => ["refund", { orderId, amount: 1 }] as const;

test("an unexpected read is withheld", async () => {
  const fine = await session(shop({ ...GOOD, extra: 1 }).gateway).call("get_order", GOOD_ARGS);
  assert.deepEqual(fine.data, { ...GOOD, extra: 1 });
  for (const answer of [{ ...GOOD, total: "5" }, { error: "secret" }, [], undefined, 1n]) {
    const { gateway, errors } = shop(answer === undefined ? null : answer);
    const result = await session(gateway).call("get_order", GOOD_ARGS);
    assert.equal(result.code, "unexpected_output");
    assert.doesNotMatch(result.toModelText(), /secret/);
    assert.match(errors[0]!, /get_order returned an unexpected result/);
  }
});
const GOOD_ARGS = { orderId: "A" };

test("an unexpected write still counts as done", async () => {
  const { gateway, refunds } = shop(GOOD, { requires: [], output: z.array(z.int()) });
  const s = session(gateway);
  for (const replayed of [false, true]) {
    const result = await s.call(...pay("A"));
    assert.equal(result.ok, true);
    assert.equal(result.replayed, replayed);
    assert.match(result.warnings[0]!, /The change was made/);
    assert.deepEqual(result.data, { refundId: "R1" });
  }
  assert.deepEqual(refunds, ["A"]);
});

test("a step must succeed first with the same argument", async () => {
  const { gateway, refunds } = shop();
  const s = session(gateway);
  const first = await s.call(...pay("A"));
  assert.equal(first.code, "step_required");
  assert.match(first.fix, /Call get_order with the same orderId/);
  await s.call("get_order", { orderId: "missing" });
  assert.equal((await s.call(...pay("missing"))).code, "step_required");
  await s.call("get_order", { orderId: "B" });
  assert.equal((await s.call(...pay("A"))).code, "step_required");
  assert.deepEqual(refunds, []);
  await s.call("get_order", { orderId: "A" });
  assert.equal((await s.call(...pay("A"))).ok, true);
});

test("no approval is asked for too early, and a new process can resume", async () => {
  const { gateway, refunds } = shop(GOOD, { tier: RiskTier.IRREVERSIBLE });
  const s = session(gateway, { taskId: "t" });
  await s.call(...pay("A"));
  assert.deepEqual(await gateway.pendingApprovals("acme"), []);
  await s.call("get_order", { orderId: "A" });
  const { approvalId } = await s.call(...pay("A"));
  assert.equal(s.actions()[0]!.result.status, "approval_required");
  await gateway.approve(approvalId!, MANAGER);
  assert.equal((await session(gateway, { taskId: "t" }).resume(approvalId!)).ok, true);
  assert.deepEqual(refunds, ["A"]);
});

test("mistakes in requires are refused, and it is part of the review", () => {
  assert.throws(() => shop(GOOD, { requires: ["refund"] }), /require itself/);
  const same = ["id"];
  assert.throws(() => shop(GOOD, { requires: [{ tool: "get_order", same }] }), /has no parameter/);
  const pin = (requires: Refund["requires"]) =>
    shop(GOOD, { requires: requires! }).gateway.registry.get("refund")!.fingerprint;
  const step = { tool: "get_order", same: ["orderId"] };
  assert.equal(new Set([pin([]), pin(["get_order"]), pin([step])]).size, 3);
});

test("actions say what became of each write", async () => {
  const { gateway } = shop(GOOD, { requires: [] });
  const s = session(gateway, { budget: { maxIdenticalCalls: 1 } });
  await s.call("get_order", { orderId: "A" }); // a read is no action
  await s.call("refund", {}); // nor is a call that makes no sense
  assert.deepEqual(s.actions(), []);
  await s.call(...pay("A"));
  // A later refusal does not hide the change.
  assert.equal((await s.call(...pay("A"))).code, "repeated_call");
  const [action, ...rest] = s.actions();
  assert.equal(rest.length, 0);
  assert.equal(action!.result.ok, true);
  assert.deepEqual(action!.arguments, { orderId: "A", amount: 1 });
});

test("an unknown outcome stays until it is settled", async () => {
  const { gateway } = setup();
  addWrite(gateway, {
    body: () => {
      throw new OutcomeUnknown();
    },
  });
  const s = session(gateway, { budget: { maxIdenticalCalls: 1 } });
  await s.call("create_ticket", { title: "a" });
  assert.equal((await s.call("create_ticket", { title: "a" })).code, "repeated_call");
  assert.deepEqual(
    s.actions().map((a) => a.result.status),
    ["unknown"],
  );
});
