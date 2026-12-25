import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { z } from "zod";
import { Control, doctor, Gateway, JsonlAudit, RiskTier } from "../src/index.ts";
import { SqliteStore } from "../src/sqlite.ts";
import { addRead, addWrite, MANAGER, session, setup } from "./helpers.ts";

test("a new session cannot resume without the approval", async () => {
  for (const reject of [false, true]) {
    const { gateway } = setup();
    const done = addWrite(gateway);
    const first = session(gateway, { taskId: "t", tainted: true });
    const { approvalId } = await first.call("create_ticket", { title: "a" });
    if (reject) await gateway.reject(approvalId!, MANAGER);
    const result = await session(gateway, { taskId: "t" }).resume(approvalId!);
    assert.equal(result.status, reject ? "denied" : "approval_required");
    assert.equal(done.length, 0);
    if (reject) continue;
    await gateway.approve(approvalId!, MANAGER);
    assert.equal((await session(gateway, { taskId: "t" }).resume(approvalId!)).ok, true);
  }
});

function addSearch(gateway: Gateway) {
  const sent: string[] = [];
  gateway.tool({
    name: "web_search",
    description: "Search the web.",
    tier: RiskTier.READ,
    owner: "web",
    sendsOut: true,
    input: z.object({ query: z.string() }),
    run: ({ query }) => sent.push(query),
  });
  return sent;
}

test("sending out needs approval after a sensitive read", async () => {
  const { gateway } = setup();
  addRead(gateway);
  const sent = addSearch(gateway);
  const s = session(gateway);
  assert.equal((await s.call("web_search", { query: "weather" })).ok, true);
  await s.call("get_customer", { id: "1" });
  assert.equal((await s.call("web_search", { query: "Ada" })).status, "approval_required");
  assert.deepEqual(sent, ["weather"]);
  const continued = session(gateway, { sawSensitive: true });
  assert.equal((await continued.call("web_search", { query: "x" })).status, "approval_required");
});

test("the leak control can be changed", async () => {
  const { gateway } = setup({ policy: { leakControl: Control.DENY } });
  const sent = addSearch(gateway);
  const s = session(gateway, { sawSensitive: true });
  assert.equal((await s.call("web_search", { query: "x" })).status, "denied");
  assert.deepEqual(sent, []);
});

test("invalid calls in a row are stopped, but a valid one gets through", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway);
  const s = session(gateway);
  const bad = async () => (await s.call("create_ticket", '{"title": "a')).code;
  assert.match((await s.call("create_ticket", "{")).fix, /one complete JSON object/);
  assert.deepEqual(
    [await bad(), await bad(), await bad()],
    ["invalid_arguments", "invalid_arguments", "repeated_invalid"],
  );
  assert.equal((await s.call("create_ticket", { title: "a" })).ok, true);
  assert.equal(await bad(), "invalid_arguments");
  assert.equal(done.length, 1);
});

test("doctor", () => {
  const names = (gateway: Gateway) => doctor(gateway).map((line) => line.split(":")[0]);
  const first = new Gateway();
  addWrite(first, { tier: RiskTier.IRREVERSIBLE });
  const ticket = ["create_ticket", "create_ticket"];
  assert.deepEqual(names(first), ["store", "audit", "digestKey", "pins", ...ticket]);
  const relaxed = { controls: { [RiskTier.IRREVERSIBLE]: Control.AUTO } };
  assert.ok(names(new Gateway({ policy: relaxed })).includes("policy"));

  const good = { approverScopes: ["x"], checkStatus: () => undefined };
  const draft = new Gateway();
  addWrite(draft, good);
  const folder = mkdtempSync(join(tmpdir(), "doctor-"));
  const ready = new Gateway({
    store: new SqliteStore(join(folder, "db")),
    audit: new JsonlAudit(join(folder, "audit"), { key: "k" }),
    digestKey: "k",
    pins: draft.registry.lock(),
  });
  addWrite(ready, good);
  assert.deepEqual(doctor(ready), []);
});
