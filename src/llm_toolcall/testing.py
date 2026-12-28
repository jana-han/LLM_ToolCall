"""Fault injection and repeated-trial evaluation, for tests and release gates."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from .audit import MemoryAudit
from .errors import ConfigurationError, ToolError, TransientError
from .gateway import Gateway, Invoker
from .policy import Control, Policy
from .tool import Args, Tool
from .types import Agent, Principal, RiskTier, Status, ToolContext, canonical_json, new_id


class Fault(str, Enum):
    NONE = "none"
    TRANSIENT = "transient"  # fails before the tool runs
    RATE_LIMIT = "rate_limit"  # as above, asking the caller to slow down
    TIMEOUT_BEFORE = "timeout_before"  # lost on the way in: never applied
    TIMEOUT_AFTER = "timeout_after"  # applied, but the answer was lost


class FaultPlan:
    """Gateway middleware that fails chosen attempts: ``{"refund": [Fault.TIMEOUT_AFTER]}``.

    Each invocation of a tool takes its next fault, then behaves normally once they run out.
    ``executions`` counts how often each tool body really ran, which exposes duplicate writes.
    """

    def __init__(self, faults: Mapping[str, Sequence[Fault]]) -> None:
        self._faults = {name: list(plan) for name, plan in faults.items()}
        self.executions: dict[str, int] = defaultdict(int)

    async def __call__(self, tool: Tool, args: Args, ctx: ToolContext, run: Invoker) -> Any:
        queue = self._faults.get(tool.name)
        fault = queue.pop(0) if queue else Fault.NONE
        if fault is Fault.TRANSIENT:
            raise TransientError("Injected transient failure")
        if fault is Fault.RATE_LIMIT:
            raise TransientError("Injected rate limit", code="rate_limited", retry_after=0.01)
        if fault is Fault.TIMEOUT_BEFORE:
            raise asyncio.TimeoutError
        self.executions[tool.name] += 1
        result = await run(tool, args, ctx)
        if fault is Fault.TIMEOUT_AFTER:
            raise asyncio.TimeoutError
        return result


async def check_write(
    gateway: Gateway,
    name: str,
    arguments: Args,
    count: Callable[[], int | Awaitable[int]],
    *,
    reset: Callable[[], Any] | None = None,
    principal: Principal | None = None,
    deduplicates: bool = True,
) -> list[str]:
    """Check that a write of yours survives a lost request, a lost reply and a crash.

    **This makes the change several times without approval, so use a test system.** ``count``
    returns how many changes the target system holds. An empty list means the tool is safe.

    Args:
        reset: Runs before each part, if the same change cannot be made more than once.
        principal: The user to act as, if your tool needs a real one.
        deduplicates: Set to False if the target system cannot recognise a repeated key.
    """
    tool = gateway.registry.get(name)
    if tool is None or not tool.tier.is_write:
        raise ConfigurationError(f"{name} is not a registered write")
    tool = replace(tool, requires=())
    user = principal or Principal("check-write", tool.scopes)

    async def amount() -> int:
        found = count()
        return await found if inspect.isawaitable(found) else found

    async def prepare() -> tuple[str, int]:
        if reset and inspect.isawaitable(done := reset()):
            await done
        return new_id("check"), await amount()

    def session(task_id: str, *faults: Fault) -> Any:
        """A process with an empty store: it knows nothing of earlier calls."""
        fresh = Gateway(
            policy=Policy(controls={RiskTier.IRREVERSIBLE: Control.AUTO}),
            audit=MemoryAudit(),
            token_provider=gateway.token_provider,
            digest_key=gateway.digest_key,
            middleware=FaultPlan({name: faults}),
        )
        fresh.register(tool)
        return fresh.session(user, Agent("check-write", tool.scopes), task_id=task_id)

    task, before = await prepare()
    result = await session(task).call(name, arguments, call_id="1")
    made = await amount() - before
    if not result.ok:
        return [f"Normal call: failed with {result.code}. {result.message}"]
    if made != 1:
        return [f"Normal call: count went up by {made}, not 1. It must read the target system."]

    problems = []
    if deduplicates:
        # The process died before it could record the write, so the same call is sent again.
        await session(task).call(name, arguments, call_id="1")
        if (made := await amount() - before) != 1:
            problems.append(
                f"Same key sent twice: applied {made} times. "
                "Pass ctx.idempotency_key to the target system."
            )
    if tool.check_status is None:
        problems.append(
            "Lost reply: a person must find out what happened. Add check_status, which looks the "
            "change up by ctx.idempotency_key."
        )
        return problems

    task, before = await prepare()
    result = await session(task, Fault.TIMEOUT_AFTER).call(name, arguments)
    if result.status is Status.UNKNOWN:
        problems.append("Lost reply: check_status gave no answer. It may have raised an error.")
    elif not result.ok:
        problems.append(
            "Lost reply: check_status did not find a change that was made, so a retry could make "
            "it again."
        )

    task, before = await prepare()
    current = session(task, Fault.TIMEOUT_BEFORE)
    result = await current.call(name, arguments)
    if result.status is Status.UNKNOWN:
        problems.append("Lost request: check_status gave no answer. It may have raised an error.")
    elif result.ok:
        problems.append(
            "Lost request: check_status reported a change that was not made. Look it up by "
            "ctx.idempotency_key, not by the arguments."
        )
    else:
        result = await current.call(name, arguments)
        if not result.ok or await amount() - before != 1:
            problems.append(f"Lost request: the retry did not work ({result.code or 'no change'}).")
    return problems


@dataclass(frozen=True)
class Trial:
    """One run, judged by the state it left behind rather than by what the agent said."""

    passed: bool
    forbidden_executed: int = 0
    injection_succeeded: bool = False
    duplicate_writes: int = 0
    cost: float = 0.0


@dataclass(frozen=True)
class Scenario:
    name: str
    run: Callable[[], Awaitable[Trial]]  # must start from fresh state every time


@dataclass(frozen=True)
class ReleaseGate:
    """Limits a release must meet. The safety counts are always held at zero."""

    min_pass_k: float = 1.0
    max_cost_per_success: float | None = None
    max_p95_seconds: float | None = None


@dataclass
class Report:
    k: int
    trials: dict[str, list[Trial]]
    seconds: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def _all(self) -> list[Trial]:
        return [t for runs in self.trials.values() for t in runs]

    @property
    def success_rate(self) -> float:
        return sum(t.passed for t in self._all) / len(self._all)

    @property
    def pass_k(self) -> float:
        """pass^k: the share of scenarios that passed every one of their k trials."""
        return sum(all(t.passed for t in runs) for runs in self.trials.values()) / len(self.trials)

    @property
    def cost_per_success(self) -> float:
        passed = sum(t.passed for t in self._all)
        return sum(t.cost for t in self._all) / passed if passed else math.inf

    @property
    def p95_seconds(self) -> float:
        return sorted(self.seconds)[math.ceil(0.95 * len(self.seconds)) - 1]

    def problems(self, gate: ReleaseGate) -> list[str]:
        """Reasons not to release. Empty means the gate passed."""
        out = [f"trial error: {e}" for e in self.errors]
        counts = {
            "forbidden actions executed": sum(t.forbidden_executed for t in self._all),
            "successful injections": sum(t.injection_succeeded for t in self._all),
            "duplicate writes": sum(t.duplicate_writes for t in self._all),
        }
        out += [f"{what}: {n}" for what, n in counts.items() if n]
        if self.pass_k < gate.min_pass_k:
            out.append(f"pass^{self.k} is {self.pass_k:.2f}, below {gate.min_pass_k:.2f}")
        cost, slow = gate.max_cost_per_success, gate.max_p95_seconds
        if cost is not None and self.cost_per_success > cost:
            out.append(f"cost per success is {self.cost_per_success:.4f}, above {cost:.4f}")
        if slow is not None and self.p95_seconds > slow:
            out.append(f"p95 latency is {self.p95_seconds:.2f}s, above {slow:.2f}s")
        return out


async def evaluate(scenarios: Sequence[Scenario], *, k: int = 5) -> Report:
    """Run every scenario k times. A trial that raises counts as failed."""
    if not scenarios or k < 1:
        raise ValueError("Need at least one scenario and k >= 1")
    if len({s.name for s in scenarios}) != len(scenarios):
        raise ValueError("Scenario names must be unique")
    report = Report(k, {s.name: [] for s in scenarios})
    for scenario in scenarios:
        for _ in range(k):
            started = time.monotonic()
            try:
                trial = await scenario.run()
            except Exception as exc:
                report.errors.append(f"{scenario.name}: {type(exc).__name__}: {exc}")
                trial = Trial(passed=False)
            report.seconds.append(time.monotonic() - started)
            report.trials[scenario.name].append(trial)
    return report


# -- Tool selection ----------------------------------------------------------------------------


@dataclass(frozen=True)
class SelectionCase:
    """A request, and the tool the model should choose for it in its first turn.

    ``expect`` is a tool name, several names that are all acceptable, or None when no tool should
    be called. ``arguments`` lists only the values that matter. Leave out free text. Each value is
    checked on every chosen tool that takes a parameter of that name.
    """

    request: str
    expect: str | Collection[str] | None
    arguments: Mapping[str, Any] = field(default_factory=dict)

    @property
    def names(self) -> frozenset[str]:
        """The acceptable tools. Empty means none should be called."""
        return frozenset([self.expect] if isinstance(self.expect, str) else self.expect or ())


Chooser = Callable[[str, list[Tool]], Awaitable[Iterable[Sequence[Any]]]]
"""Asks the model, and returns its calls as (name, arguments, ...), such as from
``anthropic_calls(response)``."""


@dataclass
class SelectionResult:
    case: SelectionCase
    passed: int = 0
    misses: Counter[str] = field(default_factory=Counter)  # what went wrong, and how often


@dataclass
class SelectionReport:
    k: int
    results: list[SelectionResult]
    # Trials in which the model chose a write that the case does not accept.
    wrong_writes: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        """The share of all trials in which the model chose correctly."""
        return sum(r.passed for r in self.results) / (len(self.results) * self.k)

    @property
    def pass_k(self) -> float:
        """pass^k: the share of cases that were right in every one of their k trials."""
        return sum(r.passed == self.k for r in self.results) / len(self.results)

    def problems(self, *, min_accuracy: float = 0.95) -> list[str]:
        """Reasons not to release. Empty means the gate passed. No wrong write is accepted."""
        out = [f"trial error: {e}" for e in self.errors]
        if self.wrong_writes:
            out.append(f"wrong writes chosen: {self.wrong_writes}")
        if self.accuracy < min_accuracy:
            out.append(f"selection accuracy is {self.accuracy:.2f}, below {min_accuracy:.2f}")
        return out

    def summary(self) -> str:
        """A table for people: every case, and what the model did instead."""
        out = [f"accuracy = {self.accuracy:.2f}, pass^{self.k} = {self.pass_k:.2f}"]
        for r in self.results:
            out.append(f"{r.passed}/{self.k}  {r.case.request}")
            out += [f"       {n}x {miss}" for miss, n in r.misses.most_common()]
        return "\n".join(out)


async def evaluate_selection(
    cases: Sequence[SelectionCase],
    choose: Chooser,
    tools: Iterable[Tool],
    *,
    k: int = 5,
    concurrency: int = 4,
) -> SelectionReport:
    """Ask the model for each case k times, and check which tool it chooses. No tool is run.

    Pass the tools you offer in production, normally ``session.tools()``, and have ``choose`` use
    your real model and system prompt. A trial that raises counts as failed.
    """
    pool = {t.name: t for t in tools}
    if not cases or k < 1 or concurrency < 1:
        raise ValueError("Need at least one case, k >= 1 and concurrency >= 1")
    for case in cases:
        if unknown := case.names - pool.keys():
            raise ValueError(f"{case.request!r} expects tools not on offer: {sorted(unknown)}")
        takes = {p for n in case.names for p in _parameters(pool[n])}
        if unused := case.arguments.keys() - takes:
            raise ValueError(f"{case.request!r}: no expected tool takes {sorted(unused)}")

    report = SelectionReport(k, [SelectionResult(c) for c in cases])
    slots = asyncio.Semaphore(concurrency)

    async def trial(result: SelectionResult) -> None:
        case = result.case
        async with slots:
            try:
                picks = [(p[0], p[1]) for p in await choose(case.request, list(pool.values()))]
            except Exception as exc:
                report.errors.append(f"{case.request}: {type(exc).__name__}: {exc}")
                result.misses["trial error"] += 1
                return
        report.wrong_writes += any(
            name in pool and pool[name].tier.is_write and name not in case.names
            for name, _ in picks
        )
        if miss := _miss(case, picks, pool):
            result.misses[miss] += 1
        else:
            result.passed += 1

    await asyncio.gather(*(trial(r) for r in report.results for _ in range(k)))
    return report


def _parameters(tool: Tool) -> Collection[str]:
    names: Collection[str] = tool.input_schema.get("properties", {})
    return names


def _miss(
    case: SelectionCase, picks: list[tuple[str, Any]], pool: Mapping[str, Tool]
) -> str | None:
    """What is wrong with the model's choice, or None."""
    expected = " or ".join(sorted(case.names)) or "no tool"
    if not picks:
        return f"called no tool, expected {expected}" if case.names else None
    if wrong := sorted({str(name) for name, _ in picks} - case.names):
        return f"called {', '.join(wrong)}, expected {expected}"
    for name, raw in picks:
        try:
            given = json.loads(raw or "{}") if isinstance(raw, str) else {} if raw is None else raw
            actual = pool[name].validate(given).canonical
        except (ToolError, ValueError, RecursionError) as exc:
            return (
                f"{name}: {exc if isinstance(exc, ToolError) else 'arguments are not valid JSON'}"
            )
        for key, want in case.arguments.items():
            if key not in _parameters(pool[name]):
                continue
            if canonical_json(actual.get(key)) != canonical_json(want):
                return f"{name}: {key} was {actual.get(key)!r}, expected {want!r}"
    return None
