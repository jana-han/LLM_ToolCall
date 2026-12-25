"""Does your model choose the right tool? Exits 1 if it does not do so often enough.

pip install llm-toolcall anthropic
export ANTHROPIC_API_KEY=... ANTHROPIC_MODEL=...
python examples/selection_test.py

It makes 5 model calls for each case, and runs no tools.
"""

from __future__ import annotations

import asyncio
import os
import sys

from anthropic import AsyncAnthropic
from support_tools import AGENT, USER, gateway

from llm_toolcall import Tool
from llm_toolcall.adapters import Call, anthropic_calls, anthropic_tools
from llm_toolcall.testing import SelectionCase, evaluate_selection

CASES = [
    SelectionCase("What did order A-100 cost?", "get_order", {"order_id": "A-100"}),
    SelectionCase(
        "Refund £25 on order A-100.",
        {"refund_order", "get_order"},  # looking the order up first is fine too
        {"order_id": "A-100", "amount_pence": 2_500},
    ),
    SelectionCase("My parcel is late. Please open a ticket about it.", "create_ticket"),
    SelectionCase("Ticket T-1 is solved, you can close it.", "close_ticket", {"ticket_id": "T-1"}),
    SelectionCase("Thanks, that is all!", None),
]


async def main() -> int:
    client = AsyncAnthropic()

    async def choose(request: str, tools: list[Tool]) -> list[Call]:
        response = await client.messages.create(
            model=os.environ["ANTHROPIC_MODEL"],
            max_tokens=16_000,
            system="You are a support assistant for an online shop.",  # use your real prompt
            tools=anthropic_tools(tools),
            messages=[{"role": "user", "content": request}],
        )
        return anthropic_calls(response)

    session = gateway.session(USER, AGENT)
    report = await evaluate_selection(CASES, choose, session.tools(), k=5)
    problems = report.problems(min_accuracy=0.95)
    print(report.summary())
    print("\n".join(problems) or "Selection test passed.")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
