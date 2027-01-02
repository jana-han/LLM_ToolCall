"""The cases in ``conformance/cases.json``. The TypeScript tests run the same file."""

import json
from collections import Counter
from pathlib import Path

import pytest

from llm_toolcall import (
    Agent,
    Applied,
    Budget,
    Control,
    Decision,
    Gateway,
    MemoryAudit,
    NotApplied,
    Policy,
    Principal,
    RateLimit,
    Requires,
    RiskTier,
    Screener,
    SpendLimit,
    SqliteStore,
    ToolContext,
    ToolError,
    TransientError,
)  # fmt: skip

CASES = json.loads((Path(__file__).parent.parent / "conformance" / "cases.json").read_text("utf-8"))
PEOPLE = {
    "user": Principal("user", tenant="t"),
    "manager": Principal("manager", {"approve"}, tenant="t"),
    "stranger": Principal("stranger", {"approve"}, tenant="elsewhere"),
}


def for_python(value):
    """Known differences between the languages list what each one does."""
    return value["python"] if isinstance(value, dict) and "python" in value else value


def rule(verdict):
    def run(request):
        if verdict == "raises":
            raise RuntimeError
        return "nonsense" if verdict == "nonsense" else Decision(Control[verdict])

    return run


def policy(spec):
    spec = dict(spec)
    for name in ("controls", "tainted_controls"):
        if name in spec:
            spec[name] = {RiskTier[t]: Control[c] for t, c in spec[name].items()}
    if "leak_control" in spec:
        spec["leak_control"] = Control[spec["leak_control"]]
    return Policy(**{**spec, "rules": [rule(v) for v in spec.get("rules", ())]})


def add_tool(gateway, name, spec, ran):
    spec = {"scopes": ["use"], **spec}
    runs, returns = iter(spec.pop("runs", ())), spec.pop("returns", "done")
    applied = set()

    async def body(item: str, amount: int, ctx: ToolContext):
        """Do it."""
        step = next(runs, "ok")
        if step == "transient":
            raise TransientError("Try again.")
        if step == "refused":
            raise ToolError("No.")
        if step == "crash":
            raise RuntimeError
        assert step in ("ok", "lost")
        ran[name] += 1
        applied.add(ctx.idempotency_key)
        if step == "lost":
            raise RuntimeError
        return returns

    def real(args, ctx):
        return Applied(returns) if ctx.idempotency_key in applied else NotApplied

    def raises(args, ctx):
        raise RuntimeError

    options = {"tier": RiskTier[spec.pop("tier")], "scopes": set(spec.pop("scopes"))}
    if "approver_scopes" in spec:
        options["approver_scopes"] = set(spec.pop("approver_scopes"))
    if "check_status" in spec:
        options["check_status"] = {"real": real, "raises": raises}[spec.pop("check_status")]
    if "requires" in spec:
        options["requires"] = [Requires(**r) for r in spec.pop("requires")]
    if spec.pop("cost", False):
        options["cost"] = lambda args: args["amount"]
    if "rate_limit" in spec:
        options["rate_limit"] = RateLimit(spec.pop("rate_limit"))
    if "spend_limit" in spec:
        options["spend_limit"] = SpendLimit(spec.pop("spend_limit"))
    gateway.tool(name=name, owner="o", **options, **spec)(body)


def outcome(result):
    text = result.status.value + (f":{result.code}" if result.code else "")
    flags = [f for f in ("replayed", "untrusted", "retryable") if getattr(result, f)]
    return " ".join([text, *flags])


@pytest.mark.parametrize("case", CASES["calls"], ids=lambda c: c["name"])
async def test_calls(case):
    case = dict(case)
    del case["name"]
    ran: Counter[str] = Counter()
    store = SqliteStore()
    gateway = Gateway(policy=policy(case.pop("policy", {})), store=store, audit=MemoryAudit())
    for name, spec in case.pop("tools").items():
        add_tool(gateway, name, spec, ran)
    user = Principal("user", case.pop("user_scopes", ["use"]), tenant="t")
    agent = Agent("agent", case.pop("agent_scopes", ["use"]))
    budget = Budget(**case.pop("budget", {}))

    def open_session(task="task", **options):
        return gateway.session(user, agent, task_id=task, budget=budget, **options)

    session, waiting = open_session(**case.pop("session", {})), None
    steps, expected = case.pop("steps"), for_python(case.pop("ran"))
    assert not case, "the case has a field that this test does not know"
    for number, step in enumerate(steps, 1):
        step = dict(step)
        expect = for_python(step.pop("expect", None))
        if "session" in step:
            session, got = open_session(**step.pop("session")), None
        elif "call" in step:
            args = step.pop("args", {"item": "a", "amount": 1})
            result = await session.call(step.pop("call"), args, call_id=step.pop("id", None))
            waiting, got = result.approval_id or waiting, outcome(result)
        elif step.pop("resume", False):
            got = outcome(await session.resume(waiting))
        else:
            [(kind, person)] = step.items()
            step.clear()
            try:
                decide = {"approve": gateway.approve, "reject": gateway.reject}[kind]
                await decide(waiting, PEOPLE[person])
                got = "done"
            except (PermissionError, ValueError):
                got = "refused"
        assert not step, "the step has a field that this test does not know"
        assert got == expect, f"step {number}"
    assert dict(ran) == expected
    store.close()


@pytest.mark.parametrize("case", CASES["screening"], ids=lambda c: c["name"])
def test_screening(case):
    clean, _, suspicious = Screener().screen("".join(case["input"]))
    assert (clean, suspicious) == (case["clean"], case["suspicious"])
