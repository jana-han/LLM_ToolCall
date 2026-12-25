"""Results of the expected shape, steps in the right order, and a record of what happened."""

import asyncio
from datetime import date

import pytest
from conftest import AGENT, MANAGER, USER, add_write, session
from pydantic import BaseModel

from llm_toolcall import (
    Budget,
    ConfigurationError,
    Control,
    Decision,
    Gateway,
    MemoryAudit,
    OutcomeUnknown,
    Policy,
    Requires,
    RiskTier,
    Saga,
    SagaFailed,
    Status,
    ToolError,
)  # fmt: skip
from llm_toolcall.lint import lint


class Order(BaseModel):
    order_id: str
    total: int
    placed: date


GOOD = {"order_id": "A", "total": 5, "placed": "2026-01-02"}


def shop(answer=None, **refund_options):
    gw = Gateway(audit=MemoryAudit())
    refunds = []

    @gw.tool(tier=RiskTier.READ, owner="orders", output=Order)
    async def get_order(order_id: str) -> dict:
        """Look up one order."""
        if order_id == "missing":
            raise ToolError("No such order.")
        return GOOD if answer is None else answer

    options = {
        "tier": RiskTier.REVERSIBLE_WRITE,
        "requires": [Requires("get_order", same={"order_id"})],
        **refund_options,
    }

    @gw.tool(owner="payments", scopes={"refunds:write"}, **options)
    async def refund(order_id: str, amount: int) -> dict:
        """Refund an order."""
        refunds.append(order_id)
        return {"refund_id": "R1"}

    return gw, refunds


# -- output ------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", [GOOD, Order.model_validate(GOOD), {**GOOD, "extra": 1}])
async def test_expected_results_pass_unchanged(answer):
    gw, _ = shop(answer)
    result = await session(gw).call("get_order", {"order_id": "A"})
    assert result.ok and not result.warnings
    assert result.data["placed"] == "2026-01-02"


@pytest.mark.parametrize("answer", [{**GOOD, "total": "5"}, {"error": "secret"}, [], "x", object()])
async def test_an_unexpected_read_is_withheld(answer, caplog):
    gw, _ = shop(answer)
    result = await session(gw).call("get_order", {"order_id": "A"})
    assert (result.status, result.code) == (Status.ERROR, "unexpected_output")
    assert result.data is None and "secret" not in result.to_model_text()
    assert "get_order returned an unexpected result" in caplog.text
    assert "secret" not in caplog.text


async def test_an_unexpected_write_still_counts_as_done():
    gw, refunds = shop(requires=(), output=list[int])
    s = session(gw)
    for replayed in (False, True):
        result = await s.call("refund", {"order_id": "A", "amount": 1})
        assert result.ok and result.replayed is replayed
        assert "The change was made" in result.warnings[0]
        assert result.data == {"refund_id": "R1"}  # an undo step may need it
    assert refunds == ["A"]


# -- requires ----------------------------------------------------------------------------------


async def test_a_step_must_succeed_first_with_the_same_argument():
    gw, refunds = shop()
    s = session(gw)

    async def refund(order):
        return (await s.call("refund", {"order_id": order, "amount": 1})).code

    result = await s.call("refund", {"order_id": "A", "amount": 1})
    assert (result.status, result.code) == (Status.ERROR, "step_required")
    assert "Call get_order with the same order_id" in result.fix
    await s.call("get_order", {"order_id": "missing"})
    assert await refund("missing") == "step_required"  # it ran, but failed
    await s.call("get_order", {"order_id": "B"})
    assert await refund("A") == "step_required"
    assert refunds == []
    await s.call("get_order", {"order_id": "A"})
    assert await refund("A") == ""
    assert refunds == ["A"]


async def test_steps_in_one_turn_run_in_order():
    gw, refunds = shop()
    look, pay = (
        ("get_order", {"order_id": "A"}, "1"),
        ("refund", {"order_id": "A", "amount": 1}, "2"),
    )
    assert [r.ok for r in await session(gw).call_many([pay, look])] == [False, True]
    assert [r.ok for r in await session(gw).call_many([look, pay])] == [True, True]
    assert refunds == ["A"]


async def test_no_approval_is_asked_for_too_early_and_a_new_process_can_resume():
    gw, refunds = shop(tier=RiskTier.IRREVERSIBLE)
    s = session(gw, task_id="t")
    call = ("refund", {"order_id": "A", "amount": 1})
    assert (await s.call(*call)).code == "step_required"
    assert await gw.pending_approvals("acme") == []
    await s.call("get_order", {"order_id": "A"})
    waiting = await s.call(*call)
    assert waiting.status is Status.APPROVAL_REQUIRED
    await gw.approve(waiting.approval_id, MANAGER)
    assert (await session(gw, task_id="t").resume(waiting.approval_id)).ok
    assert refunds == ["A"]


def test_mistakes_in_requires_are_refused():
    for requires, message in [
        (["refund"], "require itself"),
        ("get_order", "must be a list"),
        ([Requires("get_order", same="order_id")], "not a string"),
        ([Requires("get_order", same={"id"})], "has no parameter"),
    ]:
        with pytest.raises(ConfigurationError, match=message):
            shop(requires=requires)


def test_requires_is_part_of_the_review():
    pins = {
        shop(requires=r)[0].registry.get("refund").fingerprint
        for r in ([], ["get_order"], [Requires("get_order", same=["order_id"])])
    }
    assert len(pins) == 3


# -- actions -----------------------------------------------------------------------------------


async def test_actions_say_what_became_of_each_write():
    gw, _ = shop(requires=())
    s = session(gw)
    await s.call("get_order", {"order_id": "A"})  # a read is no action
    await s.call("refund", {"order_id": "A"})  # nor is a call that makes no sense
    assert s.actions() == []
    await s.call("refund", {"order_id": "A", "amount": 1})
    [action] = s.actions()
    assert action.ok and action.tool == "refund"
    assert action.arguments == {"order_id": "A", "amount": 1}
    assert action.result.data == {"refund_id": "R1"}


async def test_a_later_refusal_does_not_hide_a_change():
    gw = Gateway(audit=MemoryAudit())
    add_write(gw)
    s = session(gw, budget=Budget(max_identical_calls=1))
    assert (await s.call("create_ticket", {"title": "a"})).ok
    assert (await s.call("create_ticket", {"title": "a"})).code == "repeated_call"
    assert [a.ok for a in s.actions()] == [True]


async def test_an_unknown_outcome_stays_until_it_is_settled():
    blocked = []
    policy = Policy(rules=[lambda r: Decision(Control.DENY) if blocked else None])
    gw = Gateway(audit=MemoryAudit(), policy=policy)

    def body():
        raise OutcomeUnknown

    add_write(gw, body)
    s = session(gw)
    result = await s.call("create_ticket", {"title": "a"})
    blocked.append(1)
    assert (await s.call("create_ticket", {"title": "a"})).status is Status.DENIED
    assert [a.result.status for a in s.actions()] == [Status.UNKNOWN]
    blocked.clear()
    await gw.resolve_unknown(result.idempotency_key, applied=True, operator=MANAGER)
    await s.call("create_ticket", {"title": "a"})
    assert [a.ok for a in s.actions()] == [True]


async def test_an_action_follows_its_approval():
    gw, _ = shop(tier=RiskTier.IRREVERSIBLE, requires=())
    s = session(gw)
    results = [await s.call("refund", {"order_id": o, "amount": 1}) for o in "AB"]
    assert {a.result.status for a in s.actions()} == {Status.APPROVAL_REQUIRED}
    await gw.approve(results[0].approval_id, MANAGER)
    await gw.reject(results[1].approval_id, MANAGER)
    for r in results:
        await s.resume(r.approval_id)
    assert [a.result.status for a in s.actions()] == [Status.OK, Status.DENIED]


async def test_a_cancelled_write_is_unknown():
    gw = Gateway(audit=MemoryAudit())

    @gw.tool(tier=RiskTier.REVERSIBLE_WRITE, owner="o", scopes={"tickets:write"})
    async def slow() -> None:
        """Write slowly."""
        await asyncio.sleep(10)

    s = gw.session(USER, AGENT)
    task = asyncio.create_task(s.call("slow"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [a.result.status for a in s.actions()] == [Status.UNKNOWN]


async def test_sagas_check_steps_too():
    gw, refunds = shop()
    with pytest.raises(SagaFailed):
        async with Saga(session(gw)) as saga:
            await saga.call("refund", {"order_id": "A", "amount": 1})
    async with Saga(session(gw)) as saga:
        await saga.call("get_order", {"order_id": "A"})
        await saga.call("refund", {"order_id": "A", "amount": 1})
    assert refunds == ["A"]


# -- lint --------------------------------------------------------------------------------------


def test_lint_finds_look_alikes_and_impossible_steps():
    gw = Gateway(audit=MemoryAudit())

    def add(name, description, **options):
        async def fn(order_id: str) -> str: ...

        gw.tool(name=name, description=description, tier=RiskTier.READ, owner="o", **options)(fn)

    add("find_order", "Find an order of a customer by its number.")
    add("search_orders", "Search the orders of a customer by number.", requires=["login"])
    add("get_customer", "Look up a customer by email address.")
    add("close_order", "Close an order.", requires=[Requires("whoami", same={"order_id"})])

    @gw.tool(tier=RiskTier.READ, owner="o")
    async def whoami() -> str:
        """Say who is signed in."""

    advice = lint(gw.registry)
    alike = [a for a in advice if "looks like" in a]
    assert alike == ["find_order: looks like 'search_orders'; say in both when to use which"]
    assert "search_orders: requires 'login', which is not registered, so it can never run" in advice
    assert "close_order: requires the same ['order_id'], which 'whoami' does not take" in advice
