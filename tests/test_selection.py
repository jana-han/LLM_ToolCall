import asyncio
from typing import Annotated

import pytest
from pydantic import Field

from llm_toolcall import Gateway, MemoryAudit, RiskTier
from llm_toolcall.adapters import IncompleteResponse, anthropic_calls
from llm_toolcall.testing import SelectionCase, evaluate_selection

ran = []


@pytest.fixture
def tools():
    gw = Gateway(audit=MemoryAudit())
    ran.clear()

    @gw.tool(tier=RiskTier.READ, owner="orders")
    async def get_order(order_id: str) -> str:
        """Look up one order."""
        ran.append("get_order")

    @gw.tool(tier=RiskTier.IRREVERSIBLE, owner="payments", scopes={"refunds:write"})
    async def refund_order(order_id: str, pence: Annotated[int, Field(gt=0)]) -> str:
        """Refund an order."""
        ran.append("refund_order")

    return list(gw.registry)


def always(*calls):
    async def choose(request, tools):
        return calls

    return choose


async def one(tools, case, *calls):
    report = await evaluate_selection([case], always(*calls), tools, k=2)
    return report, next(iter(report.results[0].misses), None)


REFUND = SelectionCase("refund it", "refund_order", {"pence": 500})


async def test_right_choice_passes_and_runs_nothing(tools):
    report, miss = await one(tools, REFUND, ("refund_order", {"order_id": "A", "pence": 500}, "c1"))
    assert miss is None and report.accuracy == report.pass_k == 1
    assert report.problems() == [] and not ran


@pytest.mark.parametrize(
    "calls,expected",
    [
        ([], "called no tool, expected refund_order"),
        ([("get_order", {"order_id": "A"})], "called get_order, expected refund_order"),
        ([("invented", {})], "called invented, expected refund_order"),
        ([("refund_order", {"order_id": "A", "pence": 5})], "pence was 5, expected 500"),
        ([("refund_order", {"order_id": "A", "pence": "500"})], "Invalid arguments"),
        ([("refund_order", "{oops")], "not valid JSON"),
        ([("refund_order", "[]")], "Invalid arguments"),
        # One right call does not excuse a wrong one beside it.
        (
            [("refund_order", {"order_id": "A", "pence": 500}), ("get_order", {"order_id": "A"})],
            "called get_order",
        ),
    ],
)
async def test_misses_are_explained(tools, calls, expected):
    report, miss = await one(tools, REFUND, *calls)
    assert expected in miss
    assert report.accuracy == 0 and report.problems()
    assert expected in report.summary()


async def test_several_tools_can_be_acceptable(tools):
    case = SelectionCase("refund it", ["get_order", "refund_order"], {"pence": 500})
    # pence is not checked on get_order, which does not take it
    assert (await one(tools, case, ("get_order", '{"order_id": "A"}')))[1] is None
    assert (await one(tools, case, ("refund_order", {"order_id": "A", "pence": 1})))[1]


async def test_no_tool_expected_and_wrong_writes_always_fail(tools):
    case = SelectionCase("thanks", None)
    assert (await one(tools, case))[1] is None
    report, miss = await one(tools, case, ("refund_order", {"order_id": "A", "pence": 1}))
    assert miss == "called refund_order, expected no tool"
    assert report.wrong_writes == 2
    assert report.problems(min_accuracy=0) == ["wrong writes chosen: 2"]
    read, _ = await one(tools, case, ("get_order", {"order_id": "A"}))
    assert read.wrong_writes == 0 and read.problems(min_accuracy=0) == []


async def test_unsteady_choices_and_errors(tools):
    turns = iter([True, False, True, True])

    async def choose(request, offered):
        if request == "down":
            raise ConnectionError("no model")
        return [("get_order", {"order_id": "A"})] if next(turns) else []

    cases = [SelectionCase("look", "get_order"), SelectionCase("down", None)]
    report = await evaluate_selection(cases, choose, tools, k=4)
    assert report.results[0].passed == 3 and report.pass_k == 0
    assert report.accuracy == 3 / 8
    assert len(report.errors) == 4 and "no model" in report.problems(min_accuracy=0)[0]


async def test_concurrency_is_limited(tools):
    active = peak = 0

    async def choose(request, offered):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.001)
        active -= 1
        return []

    await evaluate_selection([SelectionCase("x", None)], choose, tools, k=10, concurrency=3)
    assert peak == 3


async def test_mistakes_in_cases_are_refused(tools):
    for case, message in [
        (SelectionCase("x", "refund"), "not on offer"),
        (SelectionCase("x", "get_order", {"pence": 1}), "no expected tool takes"),
        (SelectionCase("x", None, {"pence": 1}), "no expected tool takes"),
    ]:
        with pytest.raises(ValueError, match=message):
            await evaluate_selection([case], always(), tools)
    with pytest.raises(ValueError, match="at least one"):
        await evaluate_selection([], always(), tools)


def test_calls_are_read_without_running():
    block = {"type": "tool_use", "id": "t1", "name": "get_order", "input": {"order_id": "A"}}
    message = {"stop_reason": "tool_use", "content": [{"type": "text", "text": "hm"}, block]}
    assert anthropic_calls(message) == [("get_order", {"order_id": "A"}, "t1")]
    with pytest.raises(IncompleteResponse):
        anthropic_calls({**message, "stop_reason": "max_tokens"})
