/** The cases in `conformance/cases.json`. The Python tests run the same file. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { z } from "zod";
import {
  applied,
  Control,
  type Decision,
  Gateway,
  MemoryAudit,
  NOT_APPLIED,
  type Policy,
  type Principal,
  RiskTier,
  Screener,
  type Session,
  ToolError,
  type ToolResult,
  type ToolSettings,
  TransientError,
} from "../src/index.ts";

const file = new URL("../../conformance/cases.json", import.meta.url);
const CASES = JSON.parse(readFileSync(file, "utf8"));
const PEOPLE: Record<string, Principal> = {
  user: { id: "user", tenant: "t" },
  manager: { id: "manager", scopes: ["approve"], tenant: "t" },
  stranger: { id: "stranger", scopes: ["approve"], tenant: "elsewhere" },
};

type Spec = Record<string, any>;
const control = (name: string) => Control[name as keyof typeof Control];
const tier = (name: string) => RiskTier[name as keyof typeof RiskTier];
const isEmpty = (spec: Spec, what: string) =>
  assert.deepEqual(spec, {}, `the ${what} has a field that this test does not know`);

/** Known differences between the languages list what each one does. */
const forTypeScript = (value: any) => value?.typescript ?? value;

function policy(spec: Spec): Policy {
  const { controls, tainted_controls, leak_control, require_second_person, rules, ...rest } = spec;
  isEmpty(rest, "policy");
  const byTier = (map: Record<string, string>) =>
    Object.fromEntries(Object.entries(map).map(([t, c]) => [tier(t), control(c)]));
  const rule = (verdict: string) => (): Decision => {
    if (verdict === "raises") throw new Error();
    if (verdict === "nonsense") return "nonsense" as unknown as Decision;
    return { control: control(verdict), reason: "" };
  };
  return {
    ...(controls && { controls: byTier(controls) }),
    ...(tainted_controls && { taintedControls: byTier(tainted_controls) }),
    ...(leak_control && { leakControl: control(leak_control) }),
    ...(require_second_person && { requireSecondPerson: true }),
    rules: (rules ?? []).map(rule),
  };
}

function addTool(gateway: Gateway, name: string, spec: Spec, ran: Record<string, number>) {
  const { tier: level, scopes = ["use"], runs = [], returns = "done", ...rest } = spec;
  const { approver_scopes, check_status, cost, max_cost_per_call, ...more } = rest;
  const { rate_limit, spend_limit, requires, untrusted_output, sends_out, repeatable, ...left } =
    more;
  isEmpty(left, "tool");
  const steps = [...runs];
  const done = new Set<string>();
  const settings: Partial<ToolSettings<{ item: string; amount: number }>> = {
    ...(approver_scopes && { approverScopes: approver_scopes }),
    ...(check_status && {
      checkStatus: (_: unknown, ctx: { idempotencyKey: string }) => {
        if (check_status === "raises") throw new Error();
        assert.equal(check_status, "real");
        return done.has(ctx.idempotencyKey) ? applied(returns) : NOT_APPLIED;
      },
    }),
    ...(cost && { cost: ({ amount }: { amount: number }) => amount }),
    ...(max_cost_per_call && { maxCostPerCall: max_cost_per_call }),
    ...(rate_limit && { rateLimit: { calls: rate_limit, windowMs: 60_000 } }),
    ...(spend_limit && { spendLimit: { amount: spend_limit, windowMs: 86_400_000 } }),
    ...(requires && { requires }),
    ...(untrusted_output && { untrustedOutput: true }),
    ...(sends_out && { sendsOut: true }),
    ...(repeatable && { repeatable: true }),
  };
  gateway.tool({
    name,
    description: "Do it.",
    tier: tier(level)!,
    owner: "o",
    scopes,
    input: z.object({ item: z.string(), amount: z.int() }),
    run: (_, ctx) => {
      const step = steps.shift() ?? "ok";
      if (step === "transient") throw new TransientError("Try again.");
      if (step === "refused") throw new ToolError("No.");
      if (step === "crash") throw new Error();
      assert.ok(step === "ok" || step === "lost");
      ran[name] = (ran[name] ?? 0) + 1;
      done.add(ctx.idempotencyKey);
      if (step === "lost") throw new Error();
      return returns;
    },
    ...settings,
  });
}

function outcome(result: ToolResult): string {
  const flags = (["replayed", "untrusted", "retryable"] as const).filter((f) => result[f]);
  return [result.status + (result.code && `:${result.code}`), ...flags].join(" ");
}

for (const { name, ...given } of CASES.calls) {
  test(`conformance: ${name}`, async () => {
    const { tools, steps, ran: expected, user_scopes = ["use"], ...rest } = given;
    const {
      agent_scopes = ["use"],
      budget = {},
      session: first = {},
      policy: rules,
      ...left
    } = rest;
    isEmpty(left, "case");
    const { max_calls, max_spend, ...otherCaps } = budget;
    isEmpty(otherCaps, "budget");
    const ran: Record<string, number> = {};
    const gateway = new Gateway({
      policy: policy(rules ?? {}),
      audit: new MemoryAudit(),
      backoffMs: 0.1,
      onError: () => {},
    });
    for (const [tool, spec] of Object.entries(tools)) addTool(gateway, tool, spec as Spec, ran);
    const open = ({ task = "task", tainted = false, saw_sensitive = false, ...other }: Spec) => {
      isEmpty(other, "session");
      return gateway.session({
        principal: { id: "user", scopes: user_scopes, tenant: "t" },
        agent: { id: "agent", scopes: agent_scopes },
        taskId: task,
        budget: { maxCalls: max_calls, maxSpend: max_spend },
        tainted,
        sawSensitive: saw_sensitive,
      });
    };

    let session: Session = open(first);
    let waiting = "";
    for (const [index, { expect, ...step }] of steps.entries()) {
      let got: string | undefined;
      if ("session" in step) {
        const { session: options, ...other } = step;
        isEmpty(other, "step");
        session = open(options);
      } else if ("call" in step) {
        const { call, args = { item: "a", amount: 1 }, id, ...other } = step;
        isEmpty(other, "step");
        const result = await session.call(call, args, { callId: id });
        waiting = result.approvalId ?? waiting;
        got = outcome(result);
      } else if ("resume" in step) {
        got = outcome(await session.resume(waiting));
      } else {
        const [[kind, person]] = Object.entries(step) as [["approve" | "reject", string]];
        try {
          await gateway[kind](waiting, PEOPLE[person]!);
          got = "done";
        } catch (error) {
          assert.match((error as Error).message, /No such|Not allowed|Someone other|already/);
          got = "refused";
        }
      }
      assert.equal(got, forTypeScript(expect), `step ${index + 1}`);
    }
    assert.deepEqual(ran, forTypeScript(expected));
  });
}

for (const { name, input, clean, suspicious } of CASES.screening) {
  test(`conformance: ${name}`, () => {
    const screened = new Screener().screen(input.join(""));
    assert.deepEqual([screened.data, screened.suspicious], [clean, suspicious]);
  });
}
