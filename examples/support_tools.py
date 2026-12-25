"""A small support desk behind the gateway. The other examples import it.

The "systems" are dictionaries, so everything here runs without accounts or keys.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from llm_toolcall import (
    Agent,
    Applied,
    Gateway,
    NotApplied,
    Principal,
    RateLimit,
    RiskTier,
    SpendLimit,
    ToolContext,
    ToolError,
)

ORDERS: dict[str, dict[str, Any]] = {"A-100": {"customer_id": "c-7", "total_pence": 4_500}}
TICKETS: dict[str, dict[str, str]] = {}
REFUNDS: dict[str, dict[str, Any]] = {}  # keyed by idempotency key, as a payment provider would

gateway = Gateway()  # in-memory state: pass store=SqliteStore("state.db") for real use

OrderId = Annotated[str, Field(description="Order number, such as A-100")]


@gateway.tool(tier=RiskTier.SENSITIVE_READ, owner="orders", scopes={"orders:read"})
async def get_order(order_id: OrderId) -> dict[str, Any]:
    """Look up one order: its customer and its total in pence."""
    if order_id not in ORDERS:
        raise ToolError(f"No order {order_id}.", fix="Ask the user for the order number.")
    return ORDERS[order_id]


@gateway.tool(
    tier=RiskTier.REVERSIBLE_WRITE,
    owner="support",
    scopes={"tickets:write"},
    rate_limit=RateLimit(10, per_seconds=60),
    check_status=lambda args, ctx: (
        Applied(TICKETS[ctx.idempotency_key]) if ctx.idempotency_key in TICKETS else NotApplied
    ),
    compensate=lambda args, result: ("close_ticket", {"ticket_id": result["ticket_id"]}),
)
async def create_ticket(
    subject: Annotated[str, Field(max_length=200, description="One-line summary")],
    ctx: ToolContext,
) -> dict[str, str]:
    """Open a support ticket for the current user."""
    ticket = {"ticket_id": f"T-{len(TICKETS) + 1}", "subject": subject, "status": "open"}
    TICKETS[ctx.idempotency_key] = ticket
    return ticket


@gateway.tool(
    tier=RiskTier.REVERSIBLE_WRITE,
    owner="support",
    scopes={"tickets:write"},
    check_status=lambda args, ctx: NotApplied,  # closing twice is harmless
)
async def close_ticket(ticket_id: Annotated[str, Field(description="Such as T-1")]) -> str:
    """Close a support ticket."""
    for ticket in TICKETS.values():
        if ticket["ticket_id"] == ticket_id:
            ticket["status"] = "closed"
            return f"Closed {ticket_id}"
    raise ToolError(f"No ticket {ticket_id}.")


@gateway.tool(
    tier=RiskTier.IRREVERSIBLE,
    owner="payments",
    scopes={"refunds:write"},
    approver_scopes={"refunds:approve"},
    cost=lambda args: args["amount_pence"],
    max_cost_per_call=10_000,
    spend_limit=SpendLimit(50_000, per_seconds=86_400),
    preview=lambda args, ctx: (
        f"Refund £{args['amount_pence'] / 100:.2f} on order {args['order_id']}"
    ),
    check_status=lambda args, ctx: (
        Applied(REFUNDS[ctx.idempotency_key]) if ctx.idempotency_key in REFUNDS else NotApplied
    ),
)
async def refund_order(
    order_id: OrderId,
    amount_pence: Annotated[int, Field(gt=0, description="Amount to refund, in pence")],
    ctx: ToolContext,
) -> dict[str, Any]:
    """Refund part or all of an order to the customer."""
    if order_id not in ORDERS or amount_pence > ORDERS[order_id]["total_pence"]:
        raise ToolError("The refund is more than the order total.", fix="Check get_order first.")
    REFUNDS[ctx.idempotency_key] = {"order_id": order_id, "refunded_pence": amount_pence}
    return REFUNDS[ctx.idempotency_key]


# In a real service these come from your login system, not from code.
USER = Principal("sam", {"orders:read", "tickets:write", "refunds:write"}, tenant="acme")
MANAGER = Principal("alex", {"refunds:approve"}, tenant="acme")
AGENT = Agent("support-bot", {"orders:read", "tickets:write", "refunds:write"})
