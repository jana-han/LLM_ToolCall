import assert from "node:assert/strict";
import { test } from "node:test";
import { z } from "zod";
import { anthropicCalls, IncompleteResponse } from "../src/adapters.ts";
import { RiskTier } from "../src/index.ts";
import { evaluateSelection, type SelectionCase } from "../src/testing.ts";
import { setup } from "./helpers.ts";

function desk() {
  const { gateway } = setup();
  const ran: string[] = [];
  gateway.tool({
    name: "get_order",
    description: "Look up one order.",
    tier: RiskTier.READ,
    owner: "orders",
    input: z.object({ orderId: z.string() }),
    run: () => ran.push("get_order"),
  });
  gateway.tool({
    name: "refund_order",
    description: "Refund an order.",
    tier: RiskTier.IRREVERSIBLE,
    owner: "payments",
    scopes: ["refunds:write"],
    input: z.object({ orderId: z.string(), pence: z.int().positive() }),
    run: () => ran.push("refund_order"),
  });
  return { tools: [...gateway.registry], ran };
}

const call = (name: string, args: unknown) => ({ name, args, callId: "c" }) as any;
const refund: SelectionCase = {
  request: "refund it",
  expect: "refund_order",
  args: { pence: 500 },
};

async function one(c: SelectionCase, ...calls: any[]) {
  const { tools, ran } = desk();
  const report = await evaluateSelection([c], async () => calls, tools, { k: 2 });
  assert.deepEqual(ran, []); // choosing never runs a tool
  return { report, miss: [...report.results[0]!.misses.keys()][0] };
}

test("a right choice passes", async () => {
  const { report, miss } = await one(refund, call("refund_order", { orderId: "A", pence: 500 }));
  assert.equal(miss, undefined);
  assert.equal(report.accuracy, 1);
  assert.equal(report.passK, 1);
  assert.deepEqual(report.problems(), []);
});

test("misses are explained", async () => {
  const right = call("refund_order", { orderId: "A", pence: 500 });
  const table: [any[], RegExp][] = [
    [[], /called no tool, expected refund_order/],
    [[call("get_order", { orderId: "A" })], /called get_order, expected refund_order/],
    [[call("invented", {})], /called invented/],
    [[call("refund_order", { orderId: "A", pence: 5 })], /pence was 5, expected 500/],
    [[call("refund_order", { orderId: "A", pence: "500" })], /Invalid arguments/],
    [[call("refund_order", "{oops")], /not valid JSON/],
    [[right, call("get_order", { orderId: "A" })], /called get_order/],
  ];
  for (const [calls, expected] of table) {
    const { report, miss } = await one(refund, ...calls);
    assert.match(miss!, expected);
    assert.match(report.summary(), expected);
    assert.equal(report.accuracy, 0);
  }
});

test("several tools can be acceptable", async () => {
  const either: SelectionCase = { ...refund, expect: ["get_order", "refund_order"] };
  assert.equal((await one(either, call("get_order", '{"orderId":"A"}'))).miss, undefined);
});

test("no tool expected, and a wrong write always fails", async () => {
  const thanks: SelectionCase = { request: "thanks", expect: null };
  assert.equal((await one(thanks)).miss, undefined);
  const { report } = await one(thanks, call("refund_order", { orderId: "A", pence: 1 }));
  assert.deepEqual(report.problems({ minAccuracy: 0 }), ["wrong writes chosen: 2"]);
  const read = await one(thanks, call("get_order", { orderId: "A" }));
  assert.deepEqual(read.report.problems({ minAccuracy: 0 }), []);
});

test("errors count as failures, and concurrency is limited", async () => {
  let active = 0;
  let peak = 0;
  const choose = async (request: string) => {
    peak = Math.max(peak, ++active);
    await new Promise((done) => setTimeout(done, 1));
    active--;
    if (request === "down") throw new Error("no model");
    return [];
  };
  const cases = [
    { request: "down", expect: null },
    { request: "thanks", expect: null },
  ];
  const options = { k: 5, concurrency: 3 };
  const report = await evaluateSelection(cases, choose, desk().tools, options);
  assert.equal(peak, 3);
  assert.equal(report.accuracy, 0.5);
  assert.equal(report.passK, 0.5);
  assert.equal(report.errors.length, 5);
  assert.match(report.problems()[0]!, /no model/);
});

test("mistakes in cases are refused", async () => {
  const run = (c: SelectionCase) => evaluateSelection([c], async () => [], desk().tools);
  await assert.rejects(run({ request: "x", expect: "refund" }), /not on offer/);
  const unused = { request: "x", expect: "get_order", args: { pence: 1 } };
  await assert.rejects(run(unused), /no expected tool takes/);
});

test("calls are read without running", () => {
  const content = [{ type: "tool_use", id: "t1", name: "get_order", input: { orderId: "A" } }];
  assert.deepEqual(anthropicCalls({ stop_reason: "tool_use", content }), [
    { name: "get_order", args: { orderId: "A" }, callId: "t1" },
  ]);
  assert.throws(() => anthropicCalls({ stop_reason: "max_tokens", content }), IncompleteResponse);
});
