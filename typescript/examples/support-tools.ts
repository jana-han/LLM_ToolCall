/**
 * A small support desk behind the gateway. The other examples import it.
 *
 * The "systems" are maps, so everything here runs without accounts or keys. In your own project,
 * import from "llm-toolcall" instead of "../src/index.ts".
 */
import { z } from "zod";
import {
  type Agent,
  applied,
  Gateway,
  NOT_APPLIED,
  type Principal,
  RiskTier,
  ToolError,
} from "../src/index.ts";

const orders = new Map([["A-100", { customerId: "c-7", totalPence: 4_500 }]]);
// Keyed by idempotency key, as a real ticket system or payment provider would do.
const tickets = new Map<string, { ticketId: string; subject: string }>();
const refunds = new Map<string, { orderId: string; refundedPence: number }>();

export const gateway = new Gateway(); // in-memory state: pass a SqliteStore for real use

const orderId = z.string().describe("Order number, such as A-100");

gateway.tool({
  name: "get_order",
  description: "Look up one order: its customer and its total in pence.",
  tier: RiskTier.SENSITIVE_READ,
  owner: "orders",
  scopes: ["orders:read"],
  input: z.object({ orderId }),
  run: ({ orderId }) => {
    const order = orders.get(orderId);
    if (!order) {
      throw new ToolError(`No order ${orderId}.`, { fix: "Ask the user for the order number." });
    }
    return order;
  },
});

gateway.tool({
  name: "create_ticket",
  description: "Open a support ticket for the current user.",
  tier: RiskTier.REVERSIBLE_WRITE,
  owner: "support",
  scopes: ["tickets:write"],
  rateLimit: { calls: 10, windowMs: 60_000 },
  input: z.object({ subject: z.string().max(200).describe("One-line summary") }),
  checkStatus: (_args, ctx) => {
    const ticket = tickets.get(ctx.idempotencyKey);
    return ticket ? applied(ticket) : NOT_APPLIED;
  },
  run: ({ subject }, ctx) => {
    const ticket = { ticketId: `T-${tickets.size + 1}`, subject };
    tickets.set(ctx.idempotencyKey, ticket);
    return ticket;
  },
});

gateway.tool({
  name: "refund_order",
  description: "Refund part or all of an order to the customer.",
  tier: RiskTier.IRREVERSIBLE,
  owner: "payments",
  scopes: ["refunds:write"],
  approverScopes: ["refunds:approve"],
  input: z.object({ orderId, amountPence: z.int().positive() }),
  cost: ({ amountPence }) => amountPence,
  maxCostPerCall: 10_000,
  spendLimit: { amount: 50_000, windowMs: 86_400_000 },
  preview: ({ orderId, amountPence }) =>
    `Refund £${(amountPence / 100).toFixed(2)} on order ${orderId}`,
  checkStatus: (_args, ctx) => {
    const refund = refunds.get(ctx.idempotencyKey);
    return refund ? applied(refund) : NOT_APPLIED;
  },
  run: ({ orderId, amountPence }, ctx) => {
    if (amountPence > (orders.get(orderId)?.totalPence ?? 0)) {
      throw new ToolError("The refund is more than the order total.", {
        fix: "Check get_order first.",
      });
    }
    const refund = { orderId, refundedPence: amountPence };
    refunds.set(ctx.idempotencyKey, refund);
    return refund;
  },
});

// In a real service these come from your login system, not from code.
const scopes = ["orders:read", "tickets:write", "refunds:write"];
export const USER: Principal = { id: "sam", scopes, tenant: "acme" };
export const MANAGER: Principal = { id: "alex", scopes: ["refunds:approve"], tenant: "acme" };
export const AGENT: Agent = { id: "support-bot", scopes };
