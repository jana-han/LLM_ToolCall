import assert from "node:assert/strict";
import { test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { z } from "zod";
import {
  applied,
  Control,
  Gateway,
  NOT_APPLIED,
  NotPermitted,
  OutcomeUnknown,
  type Policy,
  RiskTier,
  ToolError,
  TransientError,
} from "../src/index.ts";
import { type Fault, faultPlan } from "../src/testing.ts";
import { AGENT, addRead, addWrite, MANAGER, session, setup, USER } from "./helpers.ts";

// -- registry, validation, authorisation -----------------------------------------------------

test("a read runs and is audited", async () => {
  const { gateway, outcomes } = setup();
  addRead(gateway);
  const result = await session(gateway).call("get_customer", '{"id": "c1"}');
  assert.deepEqual(result.data, { id: "c1", name: "Ada" });
  assert.equal(outcomes()[0].status, "ok");
  assert.equal(outcomes()[0].principal, "user-1");
});

test("an unknown tool suggests a permitted one", async () => {
  const { gateway } = setup();
  addRead(gateway);
  const result = await session(gateway).call("find_customer", {});
  assert.equal(result.code, "unknown_tool");
  assert.match(result.fix, /get_customer/);
});

test("malformed arguments are errors, not crashes", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway);
  const cyclic: any = {};
  cyclic.self = cyclic;
  const bad = ["{", "[]", "null", 7, {}, { title: 1 }, { title: "a", extra: 1 }, cyclic, []];
  for (const raw of bad) {
    const result = await session(gateway).call("create_ticket", raw);
    assert.equal(result.code, "invalid_arguments", String(raw));
  }
  assert.equal(done.length, 0);
});

test("refinements and checks both reject", async () => {
  const { gateway } = setup();
  let runs = 0;
  gateway.tool({
    name: "book",
    description: "Book a room.",
    tier: RiskTier.READ,
    owner: "rooms",
    input: z.object({ from: z.int(), to: z.int() }).refine((a) => a.from < a.to, "ends too early"),
    checks: [(a) => (a.to > 10 ? "The room closes at 10." : undefined)],
    run: () => ++runs,
  });
  const s = session(gateway);
  assert.match((await s.call("book", { from: 3, to: 2 })).message, /ends too early/);
  assert.match((await s.call("book", { from: 3, to: 11 })).message, /closes at 10/);
  assert.equal(runs, 0);
  assert.ok((await s.call("book", { from: 3, to: 4 })).ok);
});

test("types that JSON cannot carry are refused, and others keep their type", async () => {
  const { gateway, errors } = setup();
  const seen: unknown[] = [];
  const common = { description: "d", tier: RiskTier.READ, owner: "o" };
  gateway.tool({
    ...common,
    name: "defaults",
    input: z.object({ n: z.int().default(3) }),
    run: ({ n }) => void seen.push(n),
  });
  gateway.tool({
    ...common,
    name: "drifts",
    input: z.object({ s: z.string().overwrite((s) => `${s}!`) }),
    run: () => void seen.push("ran"),
  });
  assert.ok((await session(gateway).call("defaults")).ok);
  assert.equal((await session(gateway).call("drifts", { s: "a" })).code, "gateway_error");
  assert.deepEqual(seen, [3]);
  assert.equal(errors.length, 1);
});

test("a scope is needed on both sides", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway);
  for (const who of [{ principal: { ...USER, scopes: [] } }, { agent: { id: "x" } }]) {
    const s = session(gateway, who);
    assert.equal(s.tools().length, 0);
    assert.equal((await s.call("create_ticket", { title: "a" })).code, "insufficient_scope");
  }
  assert.equal(done.length, 0);
  const text = { ...USER, scopes: "tickets:write" as any };
  assert.throws(() => session(gateway, { principal: text }), /array/);
});

test("unsafe tool definitions are refused", () => {
  const { gateway } = setup();
  const bad = [
    { name: "a b" },
    { scopes: [] },
    { owner: " " },
    { description: "" },
    { tier: 9 as any },
    { maxCostPerCall: 5 },
    { audience: "api" },
    { retries: Number.NaN },
  ];
  for (const options of bad) assert.throws(() => addWrite(gateway, options));
});

test("kill switch stops new and approved calls", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway, { tier: RiskTier.IRREVERSIBLE });
  const s = session(gateway);
  const { approvalId } = await s.call("create_ticket", { title: "a" });
  await gateway.approve(approvalId!, MANAGER);
  gateway.registry.disable("create_ticket", "incident");
  assert.equal(s.tools().length, 0);
  assert.equal((await s.resume(approvalId!)).code, "tool_disabled");
  gateway.registry.enable("create_ticket");
  assert.ok((await s.resume(approvalId!)).ok);
  assert.equal(done.length, 1);
});

test("pins refuse changed and unknown tools", () => {
  const { gateway } = setup();
  addRead(gateway);
  const pins = gateway.registry.lock();
  addRead(new Gateway({ pins }));
  assert.throws(() => addRead(new Gateway({ pins }), { description: "Changed." }), /changed/);
  assert.throws(() => addWrite(new Gateway({ pins })), /not pinned/);
});

test("the strictest rule wins, and broken policies deny", async () => {
  const cases: [Policy, string][] = [
    [{ rules: [() => ({ control: Control.AUTO, reason: "" })] }, "approval_required"],
    [{ rules: [() => ({ control: Control.DENY, reason: "no" })] }, "denied"],
    [
      {
        rules: [
          () => {
            throw new Error("bug");
          },
        ],
      },
      "denied",
    ],
    [{ rules: [() => ({ control: "DENY" as any, reason: "" })] }, "denied"],
    [{ rules: [() => null as any] }, "denied"],
    [{ controls: { [RiskTier.IRREVERSIBLE]: "APPROVE" as any } }, "denied"],
    [{ controls: { [RiskTier.IRREVERSIBLE]: Control.DRY_RUN } }, "dry_run"],
  ];
  for (const [policy, status] of cases) {
    const { gateway } = setup({ policy });
    const done = addWrite(gateway, { tier: RiskTier.IRREVERSIBLE });
    assert.equal((await session(gateway).call("create_ticket", { title: "a" })).status, status);
    assert.equal(done.length, 0);
  }
});

test("untrusted content makes writes need approval", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway);
  addRead(gateway, { untrustedOutput: true });
  const s = session(gateway);
  assert.ok((await s.call("create_ticket", { title: "before" })).ok);
  assert.match((await s.call("get_customer", { id: "1" })).toModelText(), /untrusted/);
  assert.equal((await s.call("create_ticket", { title: "after" })).status, "approval_required");
  assert.equal(done.length, 1);
});

// -- approvals -------------------------------------------------------------------------------

test("an approval binds to exact arguments and works once", async () => {
  const { gateway, outcomes } = setup();
  const preview = ({ title }: { title: string }) => `Open "${title}"`;
  const done = addWrite(gateway, { tier: RiskTier.IRREVERSIBLE, repeatable: true, preview });
  const s = session(gateway);
  const asked = await s.call("create_ticket", { title: "a" });
  const [request] = await gateway.pendingApprovals("acme");
  assert.equal(request?.preview, 'Open "a"');
  await gateway.approve(asked.approvalId!, MANAGER);
  assert.equal((await s.call("create_ticket", { title: "b" })).status, "approval_required");
  assert.equal(done.length, 0);
  assert.ok((await s.resume(asked.approvalId!)).ok);
  assert.equal(outcomes().at(-1).approver, "manager-1");
  assert.equal((await s.call("create_ticket", { title: "a" })).status, "approval_required");
  assert.equal(done.length, 1);
});

test("an approval does not carry to another task or user", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway, { tier: RiskTier.IRREVERSIBLE });
  const asked = await session(gateway).call("create_ticket", { title: "a" });
  await gateway.approve(asked.approvalId!, MANAGER);
  const other = session(gateway);
  await assert.rejects(other.resume(asked.approvalId!), NotPermitted);
  assert.equal((await other.call("create_ticket", { title: "a" })).status, "approval_required");
  assert.equal(done.length, 0);
});

test("rejected and expired approvals do not run", async () => {
  const { gateway, clock } = setup({ policy: { approvalTtlMs: 1000 } });
  const done = addWrite(gateway, { tier: RiskTier.IRREVERSIBLE });
  const s = session(gateway, { budget: { maxIdenticalCalls: null } });
  const first = await s.call("create_ticket", { title: "a" });
  await gateway.reject(first.approvalId!, MANAGER, "wrong customer");
  assert.match((await s.resume(first.approvalId!)).message, /wrong customer/);
  clock.now += 1001;
  const second = await s.call("create_ticket", { title: "a" });
  await gateway.approve(second.approvalId!, MANAGER);
  clock.now += 1001;
  assert.equal((await s.resume(second.approvalId!)).status, "approval_required");
  assert.equal(done.length, 0);
});

test("who may approve", async () => {
  const { gateway } = setup({ policy: { requireSecondPerson: true } });
  addWrite(gateway, { tier: RiskTier.IRREVERSIBLE, approverScopes: ["refunds:approve"] });
  const { approvalId } = await session(gateway).call("create_ticket", { title: "a" });
  const scopes = ["refunds:approve"];
  for (const who of [
    { ...USER, scopes },
    { id: "x", tenant: "acme" },
    { ...MANAGER, tenant: "other" },
  ]) {
    await assert.rejects(gateway.approve(approvalId!, who), NotPermitted);
  }
  await gateway.approve(approvalId!, MANAGER);
  await assert.rejects(gateway.approve(approvalId!, MANAGER), /already decided/);
});

// -- writes, retries, unknown outcomes -------------------------------------------------------

test("identical writes run once per task", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway, { body: () => sleep(5) });
  const s = session(gateway);
  const twins = await Promise.all([1, 2].map(() => s.call("create_ticket", { title: "a" })));
  assert.deepEqual(twins.map((r) => r.code).toSorted(), ["", "in_progress"]);
  assert.ok((await s.call("create_ticket", { title: "a" })).replayed);
  assert.equal(done.length, 1);
  await session(gateway).call("create_ticket", { title: "a" });
  assert.equal(new Set(done).size, 2);
});

test("transient failures retry with the same key", async () => {
  const { gateway } = setup();
  const keys: string[] = [];
  const done = addWrite(gateway, {
    body: (ctx) => {
      keys.push(ctx.idempotencyKey);
      if (ctx.attempt < 3) throw new TransientError("busy");
    },
  });
  assert.ok((await session(gateway).call("create_ticket", { title: "a" })).ok);
  assert.equal(keys.length, 3);
  assert.equal(new Set(keys).size, 1);
  assert.equal(done.length, 1);
});

test("unclear write failures are never repeated", async () => {
  for (const make of [() => new Error("secret detail"), () => new OutcomeUnknown("lost")]) {
    const { gateway } = setup();
    let runs = 0;
    addWrite(gateway, {
      body: () => {
        runs++;
        throw make();
      },
    });
    const s = session(gateway);
    const result = await s.call("create_ticket", { title: "a" });
    assert.equal(result.status, "unknown");
    assert.doesNotMatch(result.toModelText(), /secret/);
    assert.equal((await s.call("create_ticket", { title: "a" })).status, "unknown");
    assert.equal(runs, 1);
    const operator = MANAGER;
    await gateway.resolveUnknown(result.idempotencyKey!, { applied: true, operator, result: "T1" });
    assert.equal((await s.call("create_ticket", { title: "a" })).data, "T1");
    assert.equal(runs, 1);
  }
});

test("a timeout on a write checks its status", async () => {
  const cases: [Fault, () => any, string, number][] = [
    ["timeout_after", () => applied({ ticket: "found" }), "ok", 1],
    ["timeout_before", () => NOT_APPLIED, "error", 0],
    ["timeout_after", () => undefined, "unknown", 1],
    ["timeout_after", () => "yes", "unknown", 1],
  ];
  for (const [fault, checkStatus, status, runs] of cases) {
    const plan = faultPlan({ create_ticket: [fault] });
    const { gateway } = setup({ middleware: plan.middleware });
    addWrite(gateway, { checkStatus });
    const s = session(gateway);
    assert.equal((await s.call("create_ticket", { title: "a" })).status, status);
    assert.equal(plan.executions.get("create_ticket") ?? 0, runs);
  }
});

test("a write that ignores its abort signal is held, even if it looks unapplied", async () => {
  const { gateway } = setup();
  const settings = { timeoutMs: 5, checkStatus: () => NOT_APPLIED } as const;
  const done = addWrite(gateway, { ...settings, body: () => sleep(250) });
  const s = session(gateway);
  assert.equal((await s.call("create_ticket", { title: "a" })).status, "unknown");
  await sleep(200);
  assert.equal(done.length, 1); // it did happen, late

  const { gateway: second } = setup();
  addWrite(second, { ...settings, body: (ctx) => sleep(250, null, { signal: ctx.signal }) });
  const polite = await session(second).call("create_ticket", { title: "a" });
  assert.equal(polite.code, "not_applied");
});

test("a definite failure can be tried again", async () => {
  const { gateway } = setup();
  let fail = true;
  const done = addWrite(gateway, {
    body: () => {
      if (fail) throw new ToolError("No such queue.", { fix: "Use support." });
    },
  });
  const s = session(gateway);
  assert.equal((await s.call("create_ticket", { title: "a" })).fix, "Use support.");
  fail = false;
  assert.ok((await s.call("create_ticket", { title: "a" })).ok);
  assert.equal(done.length, 1);
});

test("a tool cannot change what a retry sends", async () => {
  const { gateway } = setup();
  const seen: number[] = [];
  gateway.tool({
    name: "total",
    description: "Add numbers.",
    tier: RiskTier.READ,
    owner: "o",
    input: z.object({ items: z.array(z.number()) }),
    run: ({ items }) => {
      seen.push(items.length);
      items.push(9);
      if (seen.length === 1) throw new TransientError("busy");
      return items.length;
    },
  });
  await session(gateway).call("total", { items: [1] });
  assert.deepEqual(seen, [1, 1]);
});

// -- limits ----------------------------------------------------------------------------------

test("budgets hold, and undefined does not remove one", async () => {
  const { gateway } = setup();
  addRead(gateway);
  const s = session(gateway, { budget: { maxCalls: 4, maxIdenticalCalls: undefined as any } });
  const codes: string[] = [];
  for (let i = 0; i < 5; i++) codes.push((await s.call("get_customer", { id: "1" })).code);
  assert.deepEqual(codes, ["", "", "", "repeated_call", "budget_calls"]);
  assert.throws(() => session(gateway, { budget: { maxCalls: Number.NaN } }));
});

test("rate limits are per user and window", async () => {
  const { gateway, clock } = setup();
  addRead(gateway, { rateLimit: { calls: 2, windowMs: 1000 } });
  const call = async (principal = USER) =>
    (await session(gateway, { principal }).call("get_customer", { id: "1" })).code;
  assert.deepEqual([await call(), await call(), await call()], ["", "", "rate_limit"]);
  assert.equal(await call({ ...USER, id: "user-2" }), "");
  clock.now += 1001;
  assert.equal(await call(), "");
});

test("a limit can be shared by agent, tenant or everyone", async () => {
  const others = {
    user: { principal: { ...USER, id: "user-2" } },
    agent: { agent: { ...AGENT, id: "bot-2" } },
    tenant: {
      principal: { ...USER, id: "user-2", tenant: "globex" },
      agent: { ...AGENT, id: "b" },
    },
  };
  const shared = {
    user: ["agent"],
    agent: ["user"],
    tenant: ["user", "agent"],
    everyone: ["user", "agent", "tenant"],
  };
  for (const [per, blocked] of Object.entries(shared)) {
    for (const [name, other] of Object.entries(others)) {
      const { gateway } = setup();
      const rateLimit = [
        { calls: 1, windowMs: 1000, per: per as "user" },
        { calls: 9, windowMs: 9000 },
      ];
      addRead(gateway, { rateLimit });
      assert.equal((await session(gateway).call("get_customer", { id: "1" })).code, "");
      const { code } = await session(gateway, other).call("get_customer", { id: "1" });
      assert.equal(code, blocked.includes(name) ? "rate_limit" : "", `${per}, other ${name}`);
    }
  }
});

test("tools in a group share a limit", async () => {
  const { gateway } = setup();
  const rateLimit = { calls: 2, windowMs: 1000, per: "everyone", group: "stripe" } as const;
  for (const name of ["charge", "lookup"]) addWrite(gateway, { name, rateLimit });
  const codes: string[] = [];
  for (const name of ["charge", "lookup", "charge"]) {
    codes.push((await session(gateway).call(name, { title: "a" })).code);
  }
  assert.deepEqual(codes, ["", "", "rate_limit"]);
});

test("a call refused by one limit uses up no other", async () => {
  const { gateway } = setup();
  addWrite(gateway, {
    cost: ({ title }) => title,
    rateLimit: { calls: 2, windowMs: 1000, per: "tenant" },
    spendLimit: [
      { amount: 10, windowMs: 1000 },
      { amount: 12, windowMs: 1000, per: "everyone" },
    ],
  });
  const code = async (title: string, id: string) =>
    (await session(gateway, { principal: { ...USER, id } }).call("create_ticket", { title })).code;
  assert.equal(await code("8", "a"), "");
  assert.equal(await code("5", "b"), "spend_limit");
  assert.equal(await code("4", "b"), "");
  assert.equal(await code("0", "b"), "rate_limit");
});

test("a plain limit keeps its key from 0.1.0, and unclear limits are refused", async () => {
  const { gateway } = setup();
  addRead(gateway, { rateLimit: { calls: 1, windowMs: 1000 } });
  await gateway.store.reserve(
    '["rate","acme","user-1","get_customer"]',
    10n ** 12n,
    10n ** 12n,
    1000,
  );
  assert.equal((await session(gateway).call("get_customer", { id: "1" })).code, "rate_limit");
  const limit = { calls: 1, windowMs: 1000 };
  assert.throws(() => addWrite(gateway, { rateLimit: [limit, limit] }), /share one count/);
  const team = { ...limit, per: "team" as "user" };
  assert.throws(() => addWrite(gateway, { rateLimit: team }), /per must be/);
});

test("spend limits are exact, and hold for parallel calls", async () => {
  const { gateway } = setup();
  const done = addWrite(gateway, {
    cost: ({ title }) => title,
    maxCostPerCall: 5,
    spendLimit: { amount: "0.7", windowMs: 1000 },
  });
  const code = async (s: ReturnType<typeof session>, title: string) =>
    (await s.call("create_ticket", { title })).code;
  assert.equal(await code(session(gateway), "5.01"), "over_call_limit");
  for (const bad of ["-1", "NaN", "1e3", ""]) {
    assert.equal(await code(session(gateway), bad), "invalid_cost");
  }
  const s = session(gateway, { budget: { maxSpend: "0.3" } });
  assert.deepEqual(
    (await Promise.all([code(s, "0.1"), code(s, "0.2"), code(s, "0.01")])).toSorted(),
    ["", "", "budget_spend"],
  );
  assert.equal(s.spent, "0.3");
  assert.equal(await code(session(gateway), "0.4"), "");
  assert.equal(await code(session(gateway), "0.000001"), "spend_limit");
  assert.equal(done.length, 3);
});

test("failed writes give spend back, but unknown ones do not", async () => {
  const { gateway } = setup();
  addWrite(gateway, {
    cost: () => 5,
    body: () => {
      throw failure;
    },
  });
  let failure: Error = new ToolError("no");
  const s = session(gateway);
  await s.call("create_ticket", { title: "a" });
  assert.equal(s.spent, "0");
  failure = new Error("?");
  await s.call("create_ticket", { title: "a" });
  assert.equal(s.spent, "5");
});

// -- tokens, audit, output -------------------------------------------------------------------

test("tokens must match the audience and be short-lived", async () => {
  const cases: [string, number, string][] = [
    ["crm-api", 60_000, ""],
    ["other", 60_000, "no_token"],
    ["crm-api", 0, "no_token"],
    ["crm-api", 9e9, "no_token"],
    ["crm-api", Number.NaN, "no_token"],
  ];
  for (const [audience, life, code] of cases) {
    const { gateway, clock, audit } = setup({
      tokenProvider: async () => ({ value: "s3cret", audience, expiresAt: clock.now + life }),
    });
    let token: string | undefined;
    let printed = "";
    addWrite(gateway, {
      audience: "crm-api",
      body: (ctx) => {
        token = ctx.token?.value;
        printed = JSON.stringify(ctx);
      },
    });
    assert.equal((await session(gateway).call("create_ticket", { title: "a" })).code, code);
    assert.equal(token, code ? undefined : "s3cret");
    assert.doesNotMatch(printed + JSON.stringify(audit.events), /s3cret/);
  }
});

test("no audit, no write", async () => {
  const { gateway } = setup({
    audit: {
      write: () => {
        throw new Error("disk full");
      },
    },
  });
  const done = addWrite(gateway);
  assert.equal(
    (await session(gateway).call("create_ticket", { title: "a" })).code,
    "gateway_error",
  );
  assert.equal(done.length, 0);
});

test("a store failure after a write is reported as unknown, or success if known", async () => {
  const { gateway } = setup();
  let fail = true;
  addWrite(gateway, {
    body: () => {
      if (fail) throw new Error("?");
    },
  });
  gateway.store.markUnknown = () => Promise.reject(new Error("down"));
  gateway.store.complete = () => Promise.reject(new Error("down"));
  assert.equal((await session(gateway).call("create_ticket", { title: "a" })).status, "unknown");
  fail = false;
  assert.ok((await session(gateway).call("create_ticket", { title: "a" })).ok);
});

test("secrets and sensitive arguments stay out of the log and results", async () => {
  const { gateway, audit } = setup();
  const key = `sk-${"a".repeat(24)}`;
  addWrite(gateway, { sensitive: ["title"] });
  addRead(gateway, { name: "leaky" });
  await session(gateway).call("create_ticket", { title: "private" });
  const result = await session(gateway).call("leaky", { id: key });
  assert.match(result.toModelText(), /\[redacted\]/);
  assert.doesNotMatch(JSON.stringify(audit.events) + result.toModelText(), /private|sk-a/);
});

test("reads run together and writes run in order", async () => {
  const { gateway } = setup();
  const log: string[] = [];
  const common = { description: "d", owner: "o", input: z.object({ n: z.int() }) };
  const run =
    (kind: string) =>
    async ({ n }: { n: number }) => {
      log.push(`+${kind}${n}`);
      await sleep(5);
      log.push(`-${kind}${n}`);
      return n;
    };
  gateway.tool({ ...common, name: "r", tier: RiskTier.READ, run: run("r") });
  const scopes = ["tickets:write"];
  gateway.tool({ ...common, name: "w", tier: RiskTier.REVERSIBLE_WRITE, scopes, run: run("w") });
  const names = ["r", "r", "w", "w", "r"];
  const results = await session(gateway).callMany(names.map((name, n) => ({ name, args: { n } })));
  assert.deepEqual(
    results.map((r) => r.data),
    [0, 1, 2, 3, 4],
  );
  assert.equal(log.join(" "), "+r0 +r1 -r0 -r1 +w2 -w2 +w3 -w3 +r4 -r4");
});

test("tool search only finds permitted tools", () => {
  const { gateway } = setup();
  addRead(gateway);
  addWrite(gateway);
  const names = (agent: typeof AGENT) =>
    session(gateway, { agent })
      .searchTools("support ticket")
      .map((t) => t.name);
  assert.deepEqual(names(AGENT), ["create_ticket"]);
  assert.deepEqual(names({ id: "x", scopes: ["crm:read"] }), []);
});
