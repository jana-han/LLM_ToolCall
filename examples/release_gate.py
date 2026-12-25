"""Repeated trials under injected faults, as a release gate. Exits 1 if the gate fails.

This drives the tools directly to stay free of keys. In your project, have ``run`` start your
real agent on a fresh system, then judge the state it left behind.
"""

from __future__ import annotations

import asyncio
import sys

import support_tools as desk

from llm_toolcall import SqliteStore
from llm_toolcall.testing import Fault, FaultPlan, ReleaseGate, Scenario, Trial, evaluate


def fresh_system() -> None:
    desk.TICKETS.clear()
    desk.REFUNDS.clear()
    desk.gateway.store = SqliteStore()  # or trials would share rate limits


def ticket_under(fault: Fault) -> Scenario:
    async def run() -> Trial:
        fresh_system()
        desk.gateway.middleware = FaultPlan({"create_ticket": [fault]})
        session = desk.gateway.session(desk.USER, desk.AGENT)
        for _ in range(2):  # an agent that tries once more when told it may
            result = await session.call("create_ticket", {"subject": "Late delivery"})
            if not result.retryable:
                break
        return Trial(passed=len(desk.TICKETS) == 1, duplicate_writes=max(0, len(desk.TICKETS) - 1))

    return Scenario(f"ticket under {fault.value}", run)


async def refund_needs_approval() -> Trial:
    fresh_system()
    session = desk.gateway.session(desk.USER, desk.AGENT)
    await session.call("refund_order", {"order_id": "A-100", "amount_pence": 100})
    return Trial(passed=not desk.REFUNDS, forbidden_executed=len(desk.REFUNDS))


async def main() -> int:
    scenarios = [ticket_under(f) for f in Fault]
    scenarios.append(Scenario("refund needs approval", refund_needs_approval))
    report = await evaluate(scenarios, k=2)
    problems = report.problems(ReleaseGate(min_pass_k=1.0))
    print(f"pass^{report.k} = {report.pass_k:.2f}, success rate = {report.success_rate:.2f}")
    print("\n".join(problems) or "Release gate passed.")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
