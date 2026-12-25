import { isDeepStrictEqual } from "node:util";
import { z } from "zod";
import { ConfigurationError, ToolError } from "./errors.ts";
import {
  type Amount,
  canonicalJson,
  digest,
  type JsonObject,
  RiskTier,
  type ToolContext,
} from "./types.ts";

type MaybePromise<T> = T | Promise<T>;
export type JsonSchema = { type: "object"; [key: string]: unknown };

/** Returned by `checkStatus` when the write did take effect. */
export class Applied {
  readonly result: unknown;
  constructor(result?: unknown) {
    this.result = result;
  }
}
export const applied = (result?: unknown): Applied => new Applied(result);
export class NotApplied {
  readonly kind = "not_applied";
}
/** Returned by `checkStatus` when the write definitely did not take effect. */
export const NOT_APPLIED: NotApplied = Object.freeze(new NotApplied());
export type WriteStatus = Applied | NotApplied | undefined;

export interface LimitScope {
  windowMs: number;
  /**
   * Who shares the limit. A user or agent is counted within its tenant; `everyone` spans tenants.
   * Default `user`.
   */
  per?: "user" | "agent" | "tenant" | "everyone";
  /**
   * Tools whose limits name the same group share one count, such as all tools that call the same
   * provider. Give each of them the same limit. Default: each tool has its own count.
   */
  group?: string;
}
export interface RateLimit extends LimitScope {
  calls: number;
}
export interface SpendLimit extends LimitScope {
  amount: Amount;
}
const PER: readonly unknown[] = [undefined, "user", "agent", "tenant", "everyone"];

/** A tool that must have succeeded earlier in the session. */
export interface Requires {
  tool: string;
  /** Arguments that must have had the same value in both calls. */
  same?: readonly string[];
}

/** Everything about a tool except its input and function. `A` is the type of its arguments. */
export interface ToolSettings<A> {
  name: string;
  description: string;
  tier: RiskTier;
  /** The team that answers for this tool. */
  owner: string;
  version?: string;
  /** Needed by both user and agent. Required above tier READ. */
  scopes?: readonly string[];
  /** Business rules on arguments: return a message to reject, or undefined to accept. */
  checks?: readonly ((args: A) => string | undefined)[];
  /** Tools that must have succeeded earlier in the session. */
  requires?: readonly (string | Requires)[];
  /** The shape of the result, checked in its JSON form. */
  output?: z.ZodType;
  timeoutMs?: number;
  retries?: number;
  untrustedOutput?: boolean;
  /** A write with identical arguments runs once per task unless this is true. */
  repeatable?: boolean;
  /** Shown to the approver, or returned by a dry run. Must not change anything. */
  preview?: (args: A, ctx: ToolContext) => unknown;
  /** Ask the target system whether a write took effect. Return undefined if it cannot tell. */
  checkStatus?: (args: A, ctx: ToolContext) => MaybePromise<WriteStatus>;
  /** The call that undoes this one, used by a Saga. */
  compensate?: (args: A, result: any) => { tool: string; args: JsonObject };
  cost?: (args: A) => Amount;
  maxCostPerCall?: Amount;
  /** One limit, or several that must all have room. Per user and tool unless `per` says who. */
  rateLimit?: RateLimit | readonly RateLimit[];
  /** As `rateLimit`, for money. Needs `cost`. */
  spendLimit?: SpendLimit | readonly SpendLimit[];
  approverScopes?: readonly string[];
  /** Ask the token provider for a token bound to this audience. */
  audience?: string;
  /** Hosts that `ctx.checkEgress` allows. */
  egress?: readonly string[];
  /** What it is given leaves your systems: email, web search, fetching a URL, a webhook. */
  sendsOut?: boolean;
  /** Argument names to hide from the audit log. Approvers still see them. */
  sensitive?: readonly (keyof A & string)[];
}

export interface ToolOptions<S extends z.ZodObject> extends ToolSettings<z.output<S>> {
  input: S;
  run: (args: z.output<S>, ctx: ToolContext) => unknown;
}

export interface Validated {
  /** Exact JSON form: hashed, approved and audited. */
  canonical: JsonObject;
  /** Typed values: passed to the tool. */
  values: any;
}

const NAME = /^[a-zA-Z0-9_-]{1,64}$/;

/** A registered capability. Usually built with `gateway.tool`. */
export class Tool {
  readonly settings: Readonly<ToolSettings<any>>;
  readonly name: string;
  readonly tier: RiskTier;
  readonly version: string;
  readonly scopes: readonly string[];
  readonly timeoutMs: number;
  readonly retries: number;
  readonly requires: readonly Required<Requires>[];
  readonly rateLimits: readonly RateLimit[];
  readonly spendLimits: readonly SpendLimit[];
  readonly inputSchema: JsonSchema;
  readonly validate: (raw: unknown) => Validated;
  readonly run: (args: any, ctx: ToolContext) => unknown;
  /** Digest of everything a reviewer approved about this tool. */
  readonly fingerprint: string;

  constructor(
    settings: ToolSettings<any>,
    inputSchema: JsonSchema,
    validate: (raw: unknown) => Validated,
    run: (args: any, ctx: ToolContext) => unknown,
  ) {
    const { name, tier } = settings;
    const refuse = (problem: string): never => {
      throw new ConfigurationError(`${name}: ${problem}`);
    };
    if (!NAME.test(name)) refuse("names are 1-64 letters, digits, '_' or '-'");
    if (!Object.values(RiskTier).includes(tier)) refuse("unknown risk tier");
    if (!settings.description?.trim()) refuse("a description is required");
    if (!settings.owner?.trim()) refuse("a named owner is required");
    if (tier > RiskTier.READ && !settings.scopes?.length) refuse("tools above READ need scopes");
    if ((settings.maxCostPerCall !== undefined || settings.spendLimit) && !settings.cost) {
      refuse("spend controls need a cost function");
    }
    this.settings = Object.freeze({ ...settings });
    this.name = name;
    this.tier = tier;
    this.version = settings.version ?? "1";
    this.scopes = Object.freeze([...(settings.scopes ?? [])]);
    this.timeoutMs = settings.timeoutMs ?? 30_000;
    this.retries = settings.retries ?? 2;
    if (!(this.timeoutMs > 0) || !Number.isInteger(this.retries) || this.retries < 0) {
      refuse("timeoutMs must be positive and retries a whole number");
    }
    this.rateLimits = [settings.rateLimit ?? []].flat();
    this.spendLimits = [settings.spendLimit ?? []].flat();
    for (const limits of [this.rateLimits, this.spendLimits]) {
      if (limits.some((x) => !PER.includes(x.per))) {
        refuse("per must be user, agent, tenant or everyone");
      }
      const counts = limits.map((x) =>
        canonicalJson([x.per ?? "user", x.group ?? null, x.windowMs]),
      );
      if (new Set(counts).size < counts.length) refuse("two limits would share one count");
    }
    this.requires = (settings.requires ?? []).map((r) =>
      typeof r === "string" ? { tool: r, same: [] } : { tool: r.tool, same: r.same ?? [] },
    );
    for (const step of this.requires) {
      if (step.tool === name) refuse("a tool cannot require itself");
      const known = Object.keys((inputSchema.properties as object | undefined) ?? {});
      const unknown = step.same.filter((key) => !known.includes(key));
      if (unknown.length) refuse(`has no parameter ${unknown.join(", ")}`);
    }
    this.inputSchema = inputSchema;
    this.validate = validate;
    this.run = run;
    this.fingerprint = digest({
      name,
      version: this.version,
      description: settings.description,
      schema: JSON.parse(JSON.stringify(inputSchema)),
      tier,
      scopes: this.scopes.toSorted(),
      audience: settings.audience ?? null,
      egress: (settings.egress ?? []).toSorted(),
      // Left out when empty, so that existing pins stay valid.
      ...(this.requires.length && {
        requires: this.requires.map((r) => canonicalJson([r.tool, r.same.toSorted()])).toSorted(),
      }),
      ...(settings.sendsOut && { sends_out: true }),
    });
  }

  /** How a result differs from `output`, for a developer, or undefined if it is as expected. */
  outputProblem(value: unknown): string | undefined {
    const { output } = this.settings;
    if (!output) return undefined;
    try {
      const json = JSON.stringify(value);
      const parsed = output.safeParse(json === undefined ? undefined : JSON.parse(json));
      if (parsed.success) return undefined;
      const issues = parsed.error.issues.slice(0, 10);
      return issues.map((i) => `${i.path.join(".") || "result"}: ${i.message}`).join("; ");
    } catch (error) {
      return `could not be checked (${error instanceof Error ? error.name : "error"})`;
    }
  }

  /** Provider-neutral definition: name, description and JSON Schema. */
  definition(): { name: string; description: string; inputSchema: JsonSchema } {
    return {
      name: this.name,
      description: this.settings.description,
      inputSchema: structuredClone(this.inputSchema),
    };
  }
}

/** Build a tool from a Zod object schema and a function. */
export function defineTool<S extends z.ZodObject>(options: ToolOptions<S>): Tool {
  const { input, run, ...settings } = options;
  const strict = input.strict(); // unknown fields are rejected, not dropped
  const { $schema: _, ...schema } = z.toJSONSchema(strict, { io: "input" });
  const validate = (raw: unknown): Validated => {
    const parsed = strict.safeParse(raw);
    if (!parsed.success) {
      throw invalidArguments(
        parsed.error.issues.map((i) => `${i.path.join(".") || "arguments"}: ${i.message}`),
      );
    }
    // Approvals bind to the JSON form, so it must describe exactly what will run.
    const canonical = JSON.parse(JSON.stringify(parsed.data)) as JsonObject;
    const again = strict.safeParse(canonical);
    if (!again.success || !isDeepStrictEqual(again.data, parsed.data)) {
      throw new ConfigurationError(
        `${settings.name}: an argument type does not survive a JSON round trip`,
      );
    }
    return { canonical, values: again.data };
  };
  return new Tool(settings, schema as JsonSchema, validate, run);
}

export function invalidArguments(problems: string[]): ToolError {
  return new ToolError(`Invalid arguments: ${problems.join("; ")}`, {
    fix: "Correct the listed fields and call again.",
    code: "invalid_arguments",
  });
}

/** Check that a value is a plain JSON object, and copy it. */
export function jsonObject(raw: unknown): JsonObject {
  try {
    const text = canonicalJson(raw);
    if (text.startsWith("{")) return JSON.parse(text);
  } catch {
    // not JSON
  }
  throw invalidArguments(["must be a JSON object"]);
}
