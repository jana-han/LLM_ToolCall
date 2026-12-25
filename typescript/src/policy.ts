import type { Tool } from "./tool.ts";
import {
  type Agent,
  type Amount,
  type JsonObject,
  nameOf,
  type Principal,
  RiskTier,
} from "./types.ts";

/** Ordered by strictness. When several apply, the strictest wins. */
export const Control = { AUTO: 0, APPROVE: 1, DRY_RUN: 2, DENY: 3 } as const;
export type Control = (typeof Control)[keyof typeof Control];

export interface Decision {
  control: Control;
  reason: string;
}

export interface PolicyRequest {
  tool: Tool;
  arguments: JsonObject;
  principal: Principal;
  agent: Agent;
  tainted: boolean;
  /** The cost as a decimal string, if the tool has a cost function. */
  cost: string | undefined;
  /** The session has read sensitive data. */
  sawSensitive: boolean;
}

export type Rule = (request: PolicyRequest) => Decision | undefined;

/** Risk tiers set the default control; rules can only make it stricter. */
export interface Policy {
  controls?: Partial<Record<RiskTier, Control>>;
  /** Applied once untrusted content has entered the session. Default: tier 2 needs approval. */
  taintedControls?: Partial<Record<RiskTier, Control>>;
  /** Applied to tools with `sendsOut` once the session has read sensitive data. Default: APPROVE. */
  leakControl?: Control;
  rules?: readonly Rule[];
  approvalTtlMs?: number;
  /** Require someone other than the requesting user to approve. */
  requireSecondPerson?: boolean;
  maxTokenTtlMs?: number;
}

/** Caps for one task (one session). `null` removes a cap. */
export interface Budget {
  maxCalls?: number | null;
  maxMs?: number | null;
  maxSpend?: Amount | null;
  maxIdenticalCalls?: number | null;
  /** Invalid calls in a row to one tool. A valid call always gets through. */
  maxInvalidCalls?: number | null;
}

export function decide(policy: Policy, request: PolicyRequest): Decision {
  const { tier } = request.tool;
  const base = tier === RiskTier.IRREVERSIBLE ? Control.APPROVE : Control.AUTO;
  let decision: Decision = {
    control: policy.controls?.[tier] ?? base,
    reason: `tier ${nameOf(RiskTier, tier)}`,
  };
  const tighten = (next: Decision) => {
    if (!isControl(next.control) || next.control > decision.control) decision = next;
  };
  if (request.tainted) {
    const tainted = policy.taintedControls ?? { [RiskTier.REVERSIBLE_WRITE]: Control.APPROVE };
    tighten({ control: tainted[tier] ?? Control.AUTO, reason: "untrusted content in session" });
  }
  if (request.sawSensitive && request.tool.settings.sendsOut) {
    const reason = "sensitive data could leave through this tool";
    tighten({ control: policy.leakControl ?? Control.APPROVE, reason });
  }
  for (const rule of policy.rules ?? []) {
    let verdict: Decision | undefined;
    try {
      verdict = rule(request);
    } catch {
      return { control: Control.DENY, reason: "a policy rule failed" };
    }
    if (verdict === undefined) continue;
    if (!isControl(verdict?.control)) {
      return { control: Control.DENY, reason: "a policy rule returned an invalid verdict" };
    }
    tighten(verdict);
  }
  // A misspelt control from plain JavaScript must not compare as "not DENY" and run.
  if (!isControl(decision.control)) {
    return { control: Control.DENY, reason: "the policy sets an invalid control" };
  }
  return decision;
}

const isControl = (value: unknown): boolean => Object.values<unknown>(Control).includes(value);
