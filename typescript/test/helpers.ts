import { z } from "zod";
import {
  type Agent,
  Gateway,
  type GatewayOptions,
  MemoryAudit,
  type Principal,
  RiskTier,
  type Session,
  type ToolContext,
  type ToolSettings,
} from "../src/index.ts";

const scopes = ["crm:read", "tickets:write", "refunds:write"];
export const USER: Principal = { id: "user-1", scopes, tenant: "acme" };
export const MANAGER: Principal = { id: "manager-1", scopes: ["refunds:approve"], tenant: "acme" };
export const AGENT: Agent = { id: "support-bot", scopes };

export class Clock {
  now = 1_000_000_000;
  read = () => this.now;
}

export function setup(options: GatewayOptions = {}) {
  const clock = new Clock();
  const audit = new MemoryAudit();
  const errors: string[] = [];
  const gateway = new Gateway({
    audit,
    clock: clock.read,
    backoffMs: 0.1,
    onError: (message) => errors.push(message),
    ...options,
  });
  const outcomes = () => audit.events.filter((e) => e.type === "tool.outcome");
  return { gateway, clock, audit, errors, outcomes };
}

type SessionOptions = Partial<Parameters<Gateway["session"]>[0]>;
export const session = (gateway: Gateway, options: SessionOptions = {}): Session =>
  gateway.session({ principal: USER, agent: AGENT, ...options });

/** Register a `create_ticket` write and return the log of its real executions. */
export function addWrite(
  gateway: Gateway,
  options: Partial<ToolSettings<{ title: string }>> & {
    body?: (ctx: ToolContext) => unknown;
  } = {},
): string[] {
  const done: string[] = [];
  const { body, ...settings } = options;
  gateway.tool({
    name: "create_ticket",
    description: "Create a support ticket.",
    tier: RiskTier.REVERSIBLE_WRITE,
    owner: "support",
    scopes: ["tickets:write"],
    input: z.object({ title: z.string() }),
    run: async ({ title }, ctx) => {
      await body?.(ctx);
      done.push(ctx.idempotencyKey);
      return { ticket: title };
    },
    ...settings,
  });
  return done;
}

export function addRead(gateway: Gateway, options: Partial<ToolSettings<{ id: string }>> = {}) {
  return gateway.tool({
    name: "get_customer",
    description: "Look up a customer.",
    tier: RiskTier.SENSITIVE_READ,
    owner: "crm",
    scopes: ["crm:read"],
    input: z.object({ id: z.string() }),
    run: ({ id }) => ({ id, name: "Ada" }),
    ...options,
  });
}
