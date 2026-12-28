/** Fault injection and repeated-trial evaluation, for tests and release gates. */
import { MemoryAudit } from "./audit.ts";
import { ConfigurationError, ToolError, TransientError } from "./errors.ts";
import { Gateway, type Middleware, type ProposedCall } from "./gateway.ts";
import { Control } from "./policy.ts";
import { Tool } from "./tool.ts";
import {
  canonicalJson,
  isWrite,
  type JsonObject,
  newId,
  type Principal,
  RiskTier,
} from "./types.ts";

export type Fault =
  | "none"
  /** Fails before the tool runs. */
  | "transient"
  /** As above, asking the caller to slow down. */
  | "rate_limit"
  /** Lost on the way in: never applied. */
  | "timeout_before"
  /** Applied, but the answer was lost. */
  | "timeout_after";
export const FAULTS: readonly Fault[] = [
  "none",
  "transient",
  "rate_limit",
  "timeout_before",
  "timeout_after",
];

const timeout = () => new DOMException("Injected timeout", "TimeoutError");

/**
 * Middleware that fails chosen attempts: `faultPlan({ refund: ["timeout_after"] })`. Each
 * invocation of a tool takes its next fault, then behaves normally once they run out. `executions`
 * counts how often each tool really ran, which exposes duplicate writes.
 */
export function faultPlan(faults: Readonly<Record<string, readonly Fault[]>>): {
  middleware: Middleware;
  executions: Map<string, number>;
} {
  const queues = new Map(Object.entries(faults).map(([name, plan]) => [name, [...plan]]));
  const executions = new Map<string, number>();
  const middleware: Middleware = async (tool, args, ctx, next) => {
    const fault = queues.get(tool.name)?.shift() ?? "none";
    if (fault === "transient") throw new TransientError("Injected transient failure");
    if (fault === "rate_limit") {
      throw new TransientError("Injected rate limit", { code: "rate_limited", retryAfterMs: 10 });
    }
    if (fault === "timeout_before") throw timeout();
    executions.set(tool.name, (executions.get(tool.name) ?? 0) + 1);
    const result = await next(tool, args, ctx);
    if (fault === "timeout_after") throw timeout();
    return result;
  };
  return { middleware, executions };
}

/**
 * Check that a write of yours survives a lost request, a lost reply and a crash.
 *
 * **This makes the change several times without approval, so use a test system.** `count` returns how
 * many changes the target system holds. An empty array means the tool is safe.
 */
export async function checkWrite(
  gateway: Gateway,
  name: string,
  args: JsonObject,
  options: {
    count: () => number | Promise<number>;
    /** Runs before each part, if the same change cannot be made more than once. */
    reset?: () => unknown;
    /** The user to act as, if your tool needs a real one. */
    principal?: Principal;
    /** Set to false if the target system cannot recognise a repeated key. */
    deduplicates?: boolean;
  },
): Promise<string[]> {
  const found = gateway.registry.get(name);
  if (!found || !isWrite(found.tier)) {
    throw new ConfigurationError(`${name} is not a registered write`);
  }
  const { settings, inputSchema, validate, run } = found;
  const tool = new Tool({ ...settings, requires: [] }, inputSchema, validate, run);
  const { count, reset, principal = { id: "check-write", scopes: tool.scopes } } = options;
  const { tokenProvider, digestKey } = gateway;

  const prepare = async () => {
    await reset?.();
    return { taskId: newId("check"), before: await count() };
  };
  /** A process with an empty store: it knows nothing of earlier calls. */
  const session = (taskId: string, ...faults: Fault[]) => {
    const fresh = new Gateway({
      policy: { controls: { [RiskTier.IRREVERSIBLE]: Control.AUTO } },
      audit: new MemoryAudit(),
      middleware: faultPlan({ [name]: faults }).middleware,
      ...(tokenProvider && { tokenProvider }),
      ...(digestKey !== undefined && { digestKey }),
    });
    fresh.register(tool);
    const agent = { id: "check-write", scopes: tool.scopes };
    return fresh.session({ principal, agent, taskId });
  };

  const normal = await prepare();
  const first = await session(normal.taskId).call(name, args, { callId: "1" });
  const once = (await count()) - normal.before;
  if (!first.ok) return [`Normal call: failed with ${first.code}. ${first.message}`];
  if (once !== 1) {
    return [`Normal call: count went up by ${once}, not 1. It must read the target system.`];
  }

  const problems: string[] = [];
  if (options.deduplicates ?? true) {
    // The process died before it could record the write, so the same call is sent again.
    await session(normal.taskId).call(name, args, { callId: "1" });
    const made = (await count()) - normal.before;
    if (made !== 1) {
      problems.push(
        `Same key sent twice: applied ${made} times. ` +
          "Pass ctx.idempotencyKey to the target system.",
      );
    }
  }
  if (!settings.checkStatus) {
    problems.push(
      "Lost reply: a person must find out what happened. Add checkStatus, which looks the change " +
        "up by ctx.idempotencyKey.",
    );
    return problems;
  }

  const reply = await prepare();
  const lost = await session(reply.taskId, "timeout_after").call(name, args);
  if (lost.status === "unknown") {
    problems.push("Lost reply: checkStatus gave no answer. It may have thrown an error.");
  } else if (!lost.ok) {
    problems.push(
      "Lost reply: checkStatus did not find a change that was made, so a retry could make it again.",
    );
  }

  const request = await prepare();
  const current = session(request.taskId, "timeout_before");
  const never = await current.call(name, args);
  if (never.status === "unknown") {
    problems.push("Lost request: checkStatus gave no answer. It may have thrown an error.");
  } else if (never.ok) {
    problems.push(
      "Lost request: checkStatus reported a change that was not made. Look it up by " +
        "ctx.idempotencyKey, not by the arguments.",
    );
  } else {
    const retry = await current.call(name, args);
    if (!retry.ok || (await count()) - request.before !== 1) {
      problems.push(`Lost request: the retry did not work (${retry.code || "no change"}).`);
    }
  }
  return problems;
}

/** One run, judged by the state it left behind rather than by what the agent said. */
export interface Trial {
  passed: boolean;
  forbiddenExecuted?: number;
  injectionSucceeded?: boolean;
  duplicateWrites?: number;
  cost?: number;
}

export interface Scenario {
  name: string;
  /** Must start from fresh state every time. */
  run: () => Promise<Trial>;
}

/** Limits a release must meet. The safety counts are always held at zero. */
export interface ReleaseGate {
  /** Default 1. */
  minPassK?: number;
  maxCostPerSuccess?: number;
  maxP95Ms?: number;
}

export interface Report {
  k: number;
  successRate: number;
  /** pass^k: the share of scenarios that passed every one of their k trials. */
  passK: number;
  costPerSuccess: number;
  p95Ms: number;
  errors: string[];
  /** Reasons not to release. Empty means the gate passed. */
  problems(gate?: ReleaseGate): string[];
}

/** Run every scenario k times. A trial that throws counts as failed. */
export async function evaluate(scenarios: readonly Scenario[], k = 5): Promise<Report> {
  if (!scenarios.length || !(k >= 1)) throw new RangeError("Need a scenario and k >= 1");
  const trials: Trial[] = [];
  const times: number[] = [];
  const errors: string[] = [];
  let steady = 0;
  for (const scenario of scenarios) {
    let passed = 0;
    for (let i = 0; i < k; i++) {
      const started = performance.now();
      let trial: Trial = { passed: false };
      try {
        trial = await scenario.run();
      } catch (error) {
        errors.push(`${scenario.name}: ${error}`);
      }
      times.push(performance.now() - started);
      trials.push(trial);
      passed += Number(trial.passed);
    }
    steady += Number(passed === k);
  }
  const sum = (pick: (t: Trial) => number | boolean | undefined) =>
    trials.reduce((total, t) => total + Number(pick(t) ?? 0), 0);
  const successes = sum((t) => t.passed);
  times.sort((a, b) => a - b);
  const report = {
    k,
    successRate: successes / trials.length,
    passK: steady / scenarios.length,
    costPerSuccess: successes ? sum((t) => t.cost) / successes : Number.POSITIVE_INFINITY,
    p95Ms: times[Math.ceil(0.95 * times.length) - 1]!,
    errors,
  };
  const unsafe = {
    "forbidden actions executed": sum((t) => t.forbiddenExecuted),
    "successful injections": sum((t) => t.injectionSucceeded),
    "duplicate writes": sum((t) => t.duplicateWrites),
  };
  return {
    ...report,
    problems: ({ minPassK = 1, maxCostPerSuccess, maxP95Ms } = {}) => {
      const out = errors.map((e) => `trial error: ${e}`);
      for (const [what, n] of Object.entries(unsafe)) if (n) out.push(`${what}: ${n}`);
      if (report.passK < minPassK) {
        out.push(`pass^${k} is ${report.passK.toFixed(2)}, below ${minPassK.toFixed(2)}`);
      }
      if (maxCostPerSuccess !== undefined && report.costPerSuccess > maxCostPerSuccess) {
        out.push(`cost per success is ${report.costPerSuccess}, above ${maxCostPerSuccess}`);
      }
      if (maxP95Ms !== undefined && report.p95Ms > maxP95Ms) {
        out.push(`p95 latency is ${report.p95Ms.toFixed(0)} ms, above ${maxP95Ms} ms`);
      }
      return out;
    },
  };
}

// -- Tool selection --------------------------------------------------------------------------

/** A request, and the tool the model should choose for it in its first turn. */
export interface SelectionCase {
  request: string;
  /** A tool name, several names that are all acceptable, or null when no tool should be called. */
  expect: string | readonly string[] | null;
  /**
   * Only the values that matter. Leave out free text. Each value is checked on every chosen tool
   * that takes a parameter of that name.
   */
  args?: JsonObject;
}

export interface SelectionResult {
  case: SelectionCase;
  passed: number;
  /** What went wrong, and how often. */
  misses: Map<string, number>;
}

export interface SelectionReport {
  k: number;
  results: SelectionResult[];
  /** The share of all trials in which the model chose correctly. */
  accuracy: number;
  /** pass^k: the share of cases that were right in every one of their k trials. */
  passK: number;
  /** Trials in which the model chose a write that the case does not accept. */
  wrongWrites: number;
  errors: string[];
  /** Reasons not to release. Empty means the gate passed. No wrong write is accepted. */
  problems(gate?: { minAccuracy?: number }): string[];
  /** A table for people: every case, and what the model did instead. */
  summary(): string;
}

/**
 * Ask the model for each case k times, and check which tool it chooses. No tool is run.
 *
 * Pass the tools you offer in production, normally `session.tools()`, and have `choose` use your
 * real model and system prompt. It returns the model's calls, such as from
 * `anthropicCalls(response)`. A trial that throws counts as failed.
 */
export async function evaluateSelection(
  cases: readonly SelectionCase[],
  choose: (request: string, tools: Tool[]) => Promise<readonly ProposedCall[]>,
  tools: Iterable<Tool>,
  { k = 5, concurrency = 4 }: { k?: number; concurrency?: number } = {},
): Promise<SelectionReport> {
  const pool = new Map([...tools].map((t) => [t.name, t]));
  if (!cases.length || !(k >= 1) || !(concurrency >= 1)) {
    throw new RangeError("Need a case, k >= 1 and concurrency >= 1");
  }
  for (const c of cases) {
    const names = expected(c);
    const unknown = names.filter((n) => !pool.has(n));
    if (unknown.length) {
      throw new RangeError(`"${c.request}" expects tools not on offer: ${unknown.join(", ")}`);
    }
    const unused = Object.keys(c.args ?? {}).filter(
      (key) => !names.some((n) => takes(pool.get(n)!, key)),
    );
    if (unused.length) {
      throw new RangeError(`"${c.request}": no expected tool takes ${unused.join(", ")}`);
    }
  }

  const results = cases.map((c): SelectionResult => ({ case: c, passed: 0, misses: new Map() }));
  const errors: string[] = [];
  let wrongWrites = 0;
  const trial = async (result: SelectionResult) => {
    const names = expected(result.case);
    let miss: string | undefined;
    try {
      const picks = await choose(result.case.request, [...pool.values()]);
      const isWrongWrite = ({ name }: ProposedCall) =>
        !names.includes(name) && (pool.get(name)?.tier ?? 0) >= RiskTier.REVERSIBLE_WRITE;
      wrongWrites += Number(picks.some(isWrongWrite));
      miss = findMiss(result.case, picks, pool);
    } catch (error) {
      errors.push(`${result.case.request}: ${error}`);
      miss = "trial error";
    }
    if (miss === undefined) result.passed++;
    else result.misses.set(miss, (result.misses.get(miss) ?? 0) + 1);
  };
  const queue = results.flatMap((r) => Array.from({ length: k }, () => r));
  const worker = async () => {
    for (let next = queue.shift(); next; next = queue.shift()) await trial(next);
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, queue.length) }, worker));

  const accuracy = results.reduce((n, r) => n + r.passed, 0) / (results.length * k);
  const passK = results.filter((r) => r.passed === k).length / results.length;
  return {
    k,
    results,
    accuracy,
    passK,
    wrongWrites,
    errors,
    problems: ({ minAccuracy = 0.95 } = {}) => {
      const out = errors.map((e) => `trial error: ${e}`);
      if (wrongWrites) out.push(`wrong writes chosen: ${wrongWrites}`);
      if (accuracy < minAccuracy) {
        out.push(`selection accuracy is ${accuracy.toFixed(2)}, below ${minAccuracy.toFixed(2)}`);
      }
      return out;
    },
    summary: () => {
      const out = [`accuracy = ${accuracy.toFixed(2)}, pass^${k} = ${passK.toFixed(2)}`];
      for (const r of results) {
        out.push(`${r.passed}/${k}  ${r.case.request}`);
        const misses = [...r.misses].sort((a, b) => b[1] - a[1]);
        out.push(...misses.map(([miss, n]) => `       ${n}x ${miss}`));
      }
      return out.join("\n");
    },
  };
}

const expected = ({ expect }: SelectionCase): readonly string[] =>
  typeof expect === "string" ? [expect] : (expect ?? []);

const takes = (tool: Tool, key: string) =>
  Object.hasOwn((tool.inputSchema.properties as object | undefined) ?? {}, key);

/** What is wrong with the model's choice, or undefined. */
function findMiss(
  c: SelectionCase,
  picks: readonly ProposedCall[],
  pool: ReadonlyMap<string, Tool>,
): string | undefined {
  const names = expected(c);
  const wanted = names.toSorted().join(" or ") || "no tool";
  if (!picks.length) return names.length ? `called no tool, expected ${wanted}` : undefined;
  const wrong = [...new Set(picks.map((p) => p.name))].filter((n) => !names.includes(n));
  if (wrong.length) return `called ${wrong.sort().join(", ")}, expected ${wanted}`;
  for (const { name, args } of picks) {
    const tool = pool.get(name)!;
    let actual: JsonObject;
    try {
      const given = typeof args === "string" ? JSON.parse(args || "{}") : (args ?? {});
      actual = tool.validate(given).canonical;
    } catch (error) {
      if (error instanceof ToolError) return `${name}: ${error.message}`;
      if (error instanceof SyntaxError) return `${name}: arguments are not valid JSON`;
      throw error;
    }
    for (const [key, want] of Object.entries(c.args ?? {})) {
      if (!takes(tool, key)) continue;
      const got = actual[key] ?? null;
      if (canonicalJson(got) !== canonicalJson(want)) {
        return `${name}: ${key} was ${JSON.stringify(got)}, expected ${JSON.stringify(want)}`;
      }
    }
  }
  return undefined;
}
