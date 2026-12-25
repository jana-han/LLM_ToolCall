"""The gateway without a model: run ``python examples/quickstart.py``."""

from __future__ import annotations

import asyncio

from support_tools import AGENT, MANAGER, USER, gateway


async def main() -> None:
    session = gateway.session(USER, AGENT)

    print("1. A read runs straight away")
    print("  ", (await session.call("get_order", {"order_id": "A-100"})).to_model_text())

    print("2. Bad arguments come back with a fix")
    print("  ", (await session.call("get_order", {"order": "A-100"})).to_model_text())

    print("3. A repeated write runs once")
    for _ in range(2):
        print("  ", (await session.call("create_ticket", {"subject": "Late"})).to_model_text())

    print("4. A refund waits for a person, who sees exactly what will run")
    refund = await session.call("refund_order", {"order_id": "A-100", "amount_pence": 2_500})
    print("  ", refund.to_model_text())
    [request] = await gateway.pending_approvals("acme")
    print("   Approver sees:", request.preview)

    print("5. Once approved, that exact call runs")
    await gateway.approve(request.id, MANAGER)
    print("  ", (await session.resume(request.id)).to_model_text())


if __name__ == "__main__":
    asyncio.run(main())
