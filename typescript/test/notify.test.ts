import assert from "node:assert/strict";
import { test } from "node:test";
import { type Approval, MemoryStore, RiskTier } from "../src/index.ts";
import { addWrite, Clock, MANAGER, session, setup } from "./helpers.ts";

const tier = RiskTier.IRREVERSIBLE;

test("a person is told once per request", async () => {
  const seen: Approval[] = [];
  const { gateway, clock } = setup({
    onApproval: async (request) => {
      assert.ok((await gateway.pendingApprovals("acme")).some((p) => p.id === request.id));
      seen.push(request);
    },
  });
  const done = addWrite(gateway, { tier });
  const s = session(gateway);
  const first = await s.call("create_ticket", { title: "a" });
  const again = await s.call("create_ticket", { title: "a" });
  assert.equal(first.approvalId, again.approvalId);
  assert.deepEqual([seen[0]!.id, seen[0]!.arguments], [first.approvalId, { title: "a" }]);
  await gateway.approve(first.approvalId!, MANAGER);
  assert.ok((await s.resume(first.approvalId!)).ok);
  assert.deepEqual([seen.length, done.length], [1, 1]);

  await s.call("create_ticket", { title: "b" });
  clock.now += 3_600_001; // expired, so asking again is a new request
  await s.call("create_ticket", { title: "b" });
  assert.equal(new Set(seen.map((r) => r.id)).size, 3);
});

test("a failing hook neither runs nor loses the call", async () => {
  for (const onApproval of [
    () => {
      throw new Error("no");
    },
    () => Promise.reject(new Error("no")),
  ]) {
    const { gateway, errors } = setup({ onApproval });
    const done = addWrite(gateway, { tier });
    const result = await session(gateway).call("create_ticket", { title: "a" });
    assert.equal(result.status, "approval_required");
    assert.deepEqual(done, []);
    assert.equal((await gateway.pendingApprovals("acme")).length, 1);
    assert.deepEqual(errors, [`onApproval failed for ${result.approvalId}`]);
  }
});

test("the hook cannot change what was asked", async () => {
  const { gateway } = setup({
    onApproval: (request) => Object.assign(request, { id: "x", arguments: {}, status: "approved" }),
  });
  const done = addWrite(gateway, { tier });
  const result = await session(gateway).call("create_ticket", { title: "a" });
  const [waiting] = await gateway.pendingApprovals("acme");
  assert.deepEqual([waiting!.id, waiting!.arguments], [result.approvalId, { title: "a" }]);
  assert.equal(result.status, "approval_required");
  assert.deepEqual(done, []);
});

test("hosts that ask at the same time tell once", async () => {
  class Racing extends MemoryStore {
    override async findApproval() {
      return undefined; // as if neither had seen the other's request yet
    }
  }
  const seen: Approval[] = [];
  const clock = new Clock();
  const store = new Racing({ clock: clock.read });
  for (let i = 0; i < 2; i++) {
    const { gateway } = setup({ store, onApproval: (request) => seen.push(request) });
    addWrite(gateway, { tier });
    await session(gateway, { taskId: "t" }).call("create_ticket", { title: "a" });
  }
  assert.equal(seen.length, 1);
});
