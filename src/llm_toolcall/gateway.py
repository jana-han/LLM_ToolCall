"""The gateway: one controlled path from a proposed call to an executed one.

    registry -> validate -> authorise -> approve -> execute -> screen

Every step fails closed, and every call leaves an audit record.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import difflib
import inspect
import json
import logging
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol, TypeVar

from pydantic_core import to_jsonable_python

from .audit import AuditSink, LoggingAudit
from .errors import ConfigurationError, OutcomeUnknown, ToolError, TransientError
from .policy import Budget, Control, Decision, Policy, PolicyRequest
from .registry import Registry, search_tools
from .screening import Screener
from .store import Approval, SqliteStore, Store
from .tool import Applied, Args, NotApplied, RateLimit, SpendLimit, Tool, Validated
from .tracing import finish_span, tool_span
from .types import (
    Agent,
    Clock,
    Principal,
    RiskTier,
    Status,
    Token,
    ToolContext,
    ToolResult,
    canonical_json,
    default_clock,
    digest,
    new_id,
)

log = logging.getLogger("llm_toolcall")
F = TypeVar("F", bound=Callable[..., Any])

_BACKOFF_BASE_S = 0.25
_BACKOFF_CAP_S = 8.0
_HOOK_TIMEOUT_S = 10.0
_MESSAGE_CAP = 2_000


class TokenProvider(Protocol):
    """Exchanges the user's identity for a short-lived token bound to one audience."""

    async def __call__(
        self, principal: Principal, agent: Agent, audience: str, scopes: frozenset[str]
    ) -> Token: ...


Invoker = Callable[[Tool, Args, ToolContext], Awaitable[Any]]
Middleware = Callable[[Tool, Args, ToolContext, Invoker], Awaitable[Any]]


@dataclass(frozen=True)
class Action:
    """A write that was asked for in a session, and what became of it."""

    tool: str
    arguments: Mapping[str, Any]  # sensitive ones are redacted
    result: ToolResult

    @property
    def ok(self) -> bool:
        """True only if the change was made."""
        return self.result.ok


class _Refusal(Exception):
    """Stops the pipeline with a result for the model."""

    def __init__(self, status: Status, code: str, message: str, **extra: Any) -> None:
        super().__init__(code)
        self.status, self.code, self.message, self.extra = status, code, message, extra


@dataclass
class _Trail:
    """What the audit record will say about a call."""

    call_id: str
    tool: Tool | None = None
    arguments: Any = None
    canonical: Args = field(default_factory=dict)
    decision: Decision | None = None
    approval_id: str | None = None
    approver: str | None = None
    key: str | None = None
    attempts: int = 0


class Gateway:
    """Owns tools and policy. Create one per application and a :meth:`session` per task.

    Args:
        policy: Controls per risk tier, plus custom rules.
        store: Idempotency, approval and usage state. Defaults to in-memory, which does **not**
            survive a restart; use ``SqliteStore("path.db")`` or your own for real writes.
        audit: Where audit events go. If it raises, tools above tier 0 do not run.
        screener: Cleans tool output.
        token_provider: Supplies delegated tokens for tools that set ``audience``.
        pins: Fingerprints from ``registry.lock()``. Unpinned or changed tools are refused.
        digest_key: Secret that keys idempotency digests, so that logged keys do not let anyone
            test guesses about arguments. Keep it stable across processes sharing a store.
        middleware: Wraps each tool invocation. Used for fault injection.
        on_approval: Called once with each new :class:`Approval` request, so that you can tell a
            person. If it fails or takes over 10 seconds, that is logged and the call still waits.
    """

    def __init__(
        self,
        *,
        policy: Policy | None = None,
        store: Store | None = None,
        audit: AuditSink | None = None,
        screener: Screener | None = None,
        token_provider: TokenProvider | None = None,
        pins: Mapping[str, str] | None = None,
        digest_key: bytes | None = None,
        middleware: Middleware | None = None,
        on_approval: Callable[[Approval], Any] | None = None,
        clock: Clock = default_clock,
    ) -> None:
        self.policy = policy or Policy()
        self.store: Store = store or SqliteStore(clock=clock)
        self.audit: AuditSink = audit or LoggingAudit()
        self.screener = screener or Screener()
        self.registry = Registry(pins)
        self.token_provider = token_provider
        self.digest_key = digest_key
        self.middleware = middleware
        self.on_approval = on_approval
        self.clock = clock

    # -- tools -----------------------------------------------------------------------------

    def tool(self, *, tier: RiskTier, owner: str, **options: Any) -> Callable[[F], F]:
        """Register a typed function as a tool. Options are the fields of :class:`Tool`.

        The function is returned unchanged; calling it directly bypasses every control.
        """

        def register(fn: F) -> F:
            self.register(Tool.from_function(fn, tier=tier, owner=owner, **options))
            return fn

        return register

    def register(self, tool: Tool) -> Tool:
        if tool.audience and self.token_provider is None:
            raise ConfigurationError(f"{tool.name}: audience is set but there is no token_provider")
        return self.registry.add(tool)

    def session(
        self,
        principal: Principal,
        agent: Agent,
        *,
        task_id: str | None = None,
        budget: Budget | None = None,
        tainted: bool = False,
        saw_sensitive: bool = False,
    ) -> Session:
        """Start or continue a task.

        Reuse a ``task_id`` to resume after a crash: finished writes are replayed, not repeated.
        Pass ``tainted=True`` when the conversation already holds untrusted content, and
        ``saw_sensitive=True`` when it already holds sensitive data.
        """
        return Session(
            self,
            principal,
            agent,
            task_id or new_id("task"),
            budget or Budget(),
            tainted,
            saw_sensitive=saw_sensitive,
        )

    # -- people ----------------------------------------------------------------------------

    async def pending_approvals(self, tenant: str = "") -> list[Approval]:
        return await self.store.pending_approvals(tenant)

    async def approve(self, approval_id: str, approver: Principal, note: str = "") -> None:
        """Approve one exact call. Then run it with :meth:`Session.resume`."""
        await self._decide(approval_id, approver, True, note)

    async def reject(self, approval_id: str, approver: Principal, note: str = "") -> None:
        await self._decide(approval_id, approver, False, note)

    async def _decide(self, approval_id: str, approver: Principal, ok: bool, note: str) -> None:
        request = await self.store.get_approval(approval_id)
        if request is None or request.tenant != approver.tenant:
            raise PermissionError("No such approval request")
        tool = self.registry.get(request.tool)
        if tool is None or not tool.approver_scopes <= approver.scopes:
            raise PermissionError("Not allowed to decide this request")
        if ok and self.policy.require_second_person and approver.id == request.principal:
            raise PermissionError("Someone other than the requester must approve")
        self.audit.write(
            {
                "type": "approval.decision",
                "time": self.clock(),
                "approval_id": approval_id,
                "tool": request.tool,
                "approved": ok,
                "approver": approver.id,
                "tenant": approver.tenant,
            }
        )
        if not await self.store.decide_approval(approval_id, ok, approver.id, note):
            raise ValueError("This request was already decided or has expired")

    async def resolve_unknown(
        self, idempotency_key: str, *, applied: bool, operator: Principal, result: Any = None
    ) -> None:
        """Settle a write whose outcome was unknown, after someone checked the target system.

        This is an operator action: confirm that ``operator`` may do it before calling.
        """
        self.audit.write(
            {
                "type": "write.resolved",
                "time": self.clock(),
                "idempotency_key": idempotency_key,
                "applied": applied,
                "operator": operator.id,
                "tenant": operator.tenant,
            }
        )
        data, _, _ = self.screener.screen(result)
        if not await self.store.resolve(idempotency_key, applied, data):
            raise ValueError("That write is not in an unknown state")


@dataclass
class Session:
    """One task: a user, an agent, a budget and a taint flag. Create it with Gateway.session."""

    gateway: Gateway
    principal: Principal
    agent: Agent
    task_id: str
    budget: Budget
    tainted: bool = False
    spent: Decimal = Decimal(0)
    calls: int = 0
    saw_sensitive: bool = False
    _invalid: Counter[str] = field(default_factory=Counter, repr=False)
    _seen: Counter[str] = field(default_factory=Counter, repr=False)
    _started: float = field(default_factory=time.monotonic, repr=False)
    _done: list[tuple[str, Args]] = field(default_factory=list, repr=False)
    _actions: dict[str, Action] = field(default_factory=dict, repr=False)

    def actions(self) -> list[Action]:
        """Every write asked for in this session, with its latest outcome.

        Compare it with what the agent tells the user. A call whose arguments were not valid is
        not listed. The list belongs to this object; the audit log is the lasting record.
        """
        return list(self._actions.values())

    def tools(self) -> list[Tool]:
        """Tools this user and agent may use. Only offer these to the model."""
        registry = self.gateway.registry
        return [
            t
            for t in registry
            if registry.disabled_reason(t.name) is None and not self._missing_scopes(t)
        ]

    def search_tools(self, query: str, limit: int = 5) -> list[Tool]:
        """Find permitted tools by keyword, to load definitions on demand."""
        return search_tools(self.tools(), query, limit)

    async def call(
        self, name: str, arguments: Mapping[str, Any] | str | None = None, *, call_id: str = ""
    ) -> ToolResult:
        """Run a proposed call through every control.

        Expected failures come back as a result, never as an exception. ``arguments`` may be the
        raw JSON string from a provider.
        """
        return await self._call(name, arguments, call_id or new_id("call"), resumed=False)

    async def resume(self, approval_id: str) -> ToolResult:
        """Run a call that a person approved, with exactly the arguments they saw."""
        request = await self.gateway.store.get_approval(approval_id)
        mine = (self.principal.id, self.principal.tenant, self.agent.id, self.task_id)
        if request is None or mine != (
            request.principal,
            request.tenant,
            request.agent,
            request.task_id,
        ):
            raise PermissionError("No such approval request in this task")
        return await self._call(request.tool, request.arguments, request.call_id, resumed=True)

    def functions(self, *names: str) -> list[Callable[..., Awaitable[str]]]:
        """Tools as plain async functions, for an agent framework that takes functions.

        Each has the name, parameters and docstring of your own function, runs through every
        control, and returns the text for the model. Give names to pick some. Frameworks build
        their schema from the parameters, so tools made from a raw JSON Schema are not supported.
        """
        for name in names:
            if self.gateway.registry.get(name) is None:
                raise ConfigurationError(f"No tool {name}")
        return [self._function(t) for t in self.tools() if not names or t.name in names]

    def _function(self, tool: Tool) -> Callable[..., Awaitable[str]]:
        signature = tool.signature
        if signature is None:
            raise ConfigurationError(f"{tool.name}: has no typed function; use session.call")

        async def run(*args: Any, **kwargs: Any) -> str:
            given = signature.bind_partial(*args, **kwargs).arguments
            result = await self.call(tool.name, to_jsonable_python(given))
            return result.to_model_text()

        run.__name__ = run.__qualname__ = tool.name
        run.__doc__ = tool.doc
        run.__annotations__ = {p.name: p.annotation for p in signature.parameters.values()}
        run.__annotations__["return"] = str
        run.__signature__ = signature  # type: ignore[attr-defined]
        return run

    async def call_many(
        self, calls: Iterable[tuple[str, Mapping[str, Any] | str | None, str]]
    ) -> list[ToolResult]:
        """Run (name, arguments, call_id) items, returning results in order.

        Neighbouring reads run together. Writes run alone and in order.
        """
        results: list[ToolResult] = []
        reads: list[Awaitable[ToolResult]] = []
        for name, arguments, call_id in calls:
            tool = self.gateway.registry.get(name)
            if tool is None or not tool.tier.is_write:
                reads.append(self.call(name, arguments, call_id=call_id))
                continue
            results += await asyncio.gather(*reads)
            reads = []
            results.append(await self.call(name, arguments, call_id=call_id))
        return results + list(await asyncio.gather(*reads))

    def call_sync(self, name: str, arguments: Mapping[str, Any] | str | None = None) -> ToolResult:
        """:meth:`call` for code without an event loop."""
        return asyncio.run(self.call(name, arguments))

    # -- pipeline --------------------------------------------------------------------------

    async def _call(self, name: str, raw: Any, call_id: str, *, resumed: bool) -> ToolResult:
        trail, started = _Trail(call_id), time.monotonic()
        # A model can invent any name, so only known ones become span names.
        known = name if self.gateway.registry.get(name) else "unknown_tool"
        attributes = {
            "gen_ai.tool.call.id": call_id,
            "gen_ai.tool.type": "function",
            "gen_ai.agent.name": self.agent.id,
            "gen_ai.conversation.id": self.task_id,
        }
        with tool_span(known, attributes) as span:
            try:
                result = await self._pipeline(name, raw, trail, resumed)
            except _Refusal as refusal:
                result = self._refused(name, call_id, refusal)
            except asyncio.CancelledError:
                if trail.attempts:
                    self._remember(self._refused(name, call_id, self._unknown_refusal()), trail)
                self._audit_outcome(name, trail, "cancelled", "cancelled", started)
                finish_span(span, {}, "cancelled")
                raise
            except Exception as exc:
                # A control failed (store, policy, audit...). Nothing runs without its controls.
                log.error("Gateway failure for tool %s: %s", known, type(exc).__name__)
                log.debug("Gateway failure detail", exc_info=True)
                if trail.attempts and trail.tool and trail.tool.tier.is_write:
                    # Too late to promise that nothing happened.
                    stop = self._unknown_refusal()
                else:
                    stop = _Refusal(
                        Status.ERROR,
                        "gateway_error",
                        "The tool could not be run safely, so no result is available.",
                    )
                result = self._refused(name, call_id, stop)
            result.idempotency_key = trail.key
            result.message = self.gateway.screener.redact(result.message)[:_MESSAGE_CAP]
            result.fix = self.gateway.screener.redact(result.fix)[:_MESSAGE_CAP]
            ran = trail.attempts > 0 or result.status is Status.DRY_RUN
            if ran and trail.tool and trail.tool.untrusted_output:
                # Error text from an untrusted source can carry instructions too.
                result.untrusted = self.tainted = True
            if ran and trail.tool and trail.tool.tier is RiskTier.SENSITIVE_READ:
                self.saw_sensitive = True
            self._remember(result, trail)
            self._audit_outcome(name, trail, result.status.value, result.code, started, result)
            finish_span(
                span,
                {
                    "llm_toolcall.status": result.status.value,
                    "llm_toolcall.tool.version": trail.tool.version if trail.tool else None,
                    "llm_toolcall.decision": trail.decision.control.name
                    if trail.decision
                    else None,
                    "llm_toolcall.approval_id": trail.approval_id,
                    "llm_toolcall.attempts": trail.attempts,
                },
                "" if result.ok or result.status is Status.DRY_RUN else result.code,
            )
        return result

    def _remember(self, result: ToolResult, trail: _Trail) -> None:
        tool, key = trail.tool, trail.key
        if tool is None or key is None:
            return
        if result.ok:
            self._done.append((tool.name, trail.canonical))
        if not tool.tier.is_write:
            return
        before = self._actions.get(key)
        # A later refusal of the same call does not undo what an earlier attempt did.
        settled = before and (
            before.ok or (before.result.status is Status.UNKNOWN and not trail.attempts)
        )
        if result.ok or not settled:
            self._actions[key] = Action(tool.name, trail.arguments, result)

    @staticmethod
    def _refused(name: str, call_id: str, stop: _Refusal) -> ToolResult:
        return ToolResult(
            stop.status, name, call_id, code=stop.code, message=stop.message, **stop.extra
        )

    async def _pipeline(self, name: str, raw: Any, trail: _Trail, resumed: bool) -> ToolResult:
        gw = self.gateway

        # 1. Registry
        self._spend_call(resumed)
        tool = trail.tool = self._resolve(name)

        # 2. Validate
        args = self._validate(tool, raw)
        trail.arguments = self._redacted(tool, args.canonical)
        trail.canonical = args.canonical
        key = trail.key = self._idempotency_key(tool, args, trail.call_id)
        self._stop_loops(tool, args, resumed)

        # 3. Authorise
        if missing := self._missing_scopes(tool):
            raise _Refusal(
                Status.DENIED,
                "insufficient_scope",
                f"Not permitted: requires {', '.join(sorted(missing))}.",
                fix="Do not retry. Tell the user they lack access.",
            )
        cost = self._cost(tool, args)
        decision = gw.policy.decide(
            PolicyRequest(
                tool,
                args.canonical,
                self.principal,
                self.agent,
                self.tainted,
                cost,
                self.saw_sensitive,
            )
        )
        if resumed and decision.control < Control.APPROVE:
            # What called for approval may be unknown to this session, but a person was asked.
            decision = Decision(Control.APPROVE, "approval was requested for this call")
        trail.decision = decision
        ctx = ToolContext(
            self.principal, self.agent, self.task_id, trail.call_id, key, egress=tool.egress
        )
        if decision.control is Control.DENY:
            raise _Refusal(Status.DENIED, "policy_denied", f"Blocked by policy: {decision.reason}.")
        if not resumed:  # checked before the approval was asked for
            self._require_steps(tool, args)
        if decision.control is Control.DRY_RUN:
            preview = await self._preview(tool, args, ctx)
            return ToolResult(
                Status.DRY_RUN,
                name,
                trail.call_id,
                data={"would_call": name, "arguments": args.canonical, "preview": preview},
                message=f"Dry run only; nothing was changed ({decision.reason}).",
            )

        if not tool.tier.is_write:
            return await self._approve_and_run(tool, args, ctx, trail, cost, _Lease())

        # 4-5. A write holds a lease on its idempotency key while it is approved and executed.
        attempts = tool.retries + 1
        lease_s = attempts * (tool.timeout_s + _BACKOFF_CAP_S) + 6 * _HOOK_TIMEOUT_S
        claim = await gw.store.claim(key, lease_s)
        if claim.state == "succeeded":
            return self._success(tool, trail, claim.result, replayed=True)
        if claim.state == "in_progress":
            raise _Refusal(
                Status.ERROR,
                "in_progress",
                "This exact call is already running.",
                fix="Wait for it to finish instead of repeating it.",
            )
        lease = _Lease(key, claim.token)
        try:
            if claim.state == "unknown":
                lease.effects_possible = True
                outcome = await self._check_status(tool, args, ctx)
                if isinstance(outcome, Applied):
                    return await self._finish_write(tool, trail, lease, outcome.result)
                if outcome is None:
                    raise self._unknown_refusal()
                lease.effects_possible = False
            return await self._approve_and_run(tool, args, ctx, trail, cost, lease)
        except BaseException:
            # Release only when nothing can have happened; otherwise hold for a status check.
            if lease.effects_possible:
                await gw.store.mark_unknown(key, claim.token)
            else:
                await gw.store.release(key, claim.token)
            raise

    async def _approve_and_run(
        self,
        tool: Tool,
        args: Validated,
        ctx: ToolContext,
        trail: _Trail,
        cost: Decimal | None,
        lease: _Lease,
    ) -> ToolResult:
        gw = self.gateway
        assert trail.decision is not None

        # 4. Approve
        approval: Approval | None = None
        binding = self._binding(tool, args)
        if trail.decision.control is Control.APPROVE:
            approval = await self._require_approval(tool, args, ctx, trail, binding)

        reservations = await self._reserve(tool, cost)
        try:
            if tool.audience:
                ctx = replace(ctx, token=await self._token(tool))
            if tool.tier > RiskTier.READ:
                gw.audit.write(self._event("tool.intent", tool.name, trail))
            if approval and not await gw.store.consume_approval(approval.id, binding):
                raise _Refusal(
                    Status.DENIED, "approval_expired", "The approval was already used or expired."
                )

            # 5. Execute
            data = await self._execute(tool, args, ctx, trail, lease)
        except BaseException:
            # Attempts count against the rate limit. Money is given back only if none was spent.
            if not lease.started or (tool.tier.is_write and not lease.effects_possible):
                for kind, reservation in reservations:
                    if kind == "spend" or not lease.started:
                        await gw.store.unreserve(reservation)
                self.spent -= cost or 0
            raise
        if tool.tier.is_write:
            return await self._finish_write(tool, trail, lease, data)
        if self._unexpected(tool, data):
            raise _Refusal(
                Status.ERROR,
                "unexpected_output",
                "The tool answered in an unexpected format, so its answer is withheld.",
                fix="Do not guess the answer. Tell the user that this tool is not working.",
            )
        return self._success(tool, trail, self._screen(tool, data))

    async def _execute(
        self, tool: Tool, args: Validated, ctx: ToolContext, trail: _Trail, lease: _Lease
    ) -> Any:
        write = tool.tier.is_write
        middleware = self.gateway.middleware
        lease.started = True
        for attempt in range(1, tool.retries + 2):
            trail.attempts = attempt
            last = attempt > tool.retries
            delay = random.uniform(0.5, 1) * min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * 2**attempt)
            lease.effects_possible = write
            began = time.monotonic()
            try:
                # Fresh values each time, so a tool cannot change what a retry sends.
                values = tool.validate(args.canonical).values
                now = replace(ctx, attempt=attempt)
                run = (
                    middleware(tool, values, now, _invoke)
                    if middleware
                    else _invoke(tool, values, now)
                )
                return await asyncio.wait_for(run, tool.timeout_s)
            except TransientError as exc:
                lease.effects_possible = False
                if last:
                    raise _Refusal(
                        Status.ERROR, exc.code, exc.message, fix=exc.fix, retryable=True
                    ) from None
                delay = min(_BACKOFF_CAP_S, max(delay, exc.retry_after or 0))
            except ToolError as exc:
                lease.effects_possible = False
                raise _Refusal(Status.ERROR, exc.code, exc.message, fix=exc.fix) from None
            except OutcomeUnknown:
                return await self._after_unknown(tool, args, ctx, lease)
            except (asyncio.TimeoutError, TimeoutError):
                if write:
                    # Python cannot stop a thread, so a sync tool that ran out of time runs on.
                    out_of_time = time.monotonic() - began >= tool.timeout_s - 0.02
                    running = out_of_time and not tool.is_async
                    return await self._after_unknown(tool, args, ctx, lease, running)
                if last:
                    raise _Refusal(
                        Status.ERROR,
                        "timeout",
                        f"No answer within {tool.timeout_s:g} seconds.",
                        fix="Try a narrower request.",
                        retryable=True,
                    ) from None
            except Exception as exc:
                # The text may hold secrets or internals, so the model only learns it failed.
                log.error("Tool %s raised %s", tool.name, type(exc).__name__)
                log.debug("Tool failure detail", exc_info=True)
                if write:
                    return await self._after_unknown(tool, args, ctx, lease)
                raise _Refusal(
                    Status.ERROR, "tool_crashed", "The tool failed unexpectedly."
                ) from None
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _after_unknown(
        self,
        tool: Tool,
        args: Validated,
        ctx: ToolContext,
        lease: _Lease,
        still_running: bool = False,
    ) -> Any:
        """Never repeat a write blindly: ask the target system what happened."""
        outcome = await self._check_status(tool, args, ctx)
        if isinstance(outcome, Applied):
            return outcome.result
        if outcome is None or still_running:  # "not applied" proves nothing while it runs on
            raise self._unknown_refusal()
        lease.effects_possible = False
        raise _Refusal(
            Status.ERROR,
            "not_applied",
            "The call failed, and a status check confirmed nothing was changed.",
            retryable=True,
        )

    async def _check_status(
        self, tool: Tool, args: Validated, ctx: ToolContext
    ) -> Applied | NotApplied | None:
        if tool.check_status is None:
            return None
        try:
            if tool.audience:
                ctx = replace(ctx, token=await self._token(tool))
            outcome = await _hook(tool.check_status, dict(args.values), ctx)
        except Exception as exc:
            log.warning("Status check for %s failed: %s", tool.name, type(exc).__name__)
            return None
        if outcome is NotApplied:
            return NotApplied()
        return outcome if isinstance(outcome, (Applied, NotApplied)) else None

    @staticmethod
    def _unknown_refusal() -> _Refusal:
        return _Refusal(
            Status.UNKNOWN,
            "outcome_unknown",
            "It is not known whether this change was applied.",
            fix="Do not repeat it. Tell the user that someone must check the target system.",
        )

    # -- steps -----------------------------------------------------------------------------

    def _spend_call(self, resumed: bool) -> None:
        budget = self.budget
        self.calls += 1
        if budget.max_calls is not None and self.calls > budget.max_calls:
            raise _Refusal(
                Status.DENIED,
                "budget_calls",
                f"This task reached its limit of {budget.max_calls} tool calls.",
                fix="Stop calling tools and report progress to the user.",
            )
        elapsed = time.monotonic() - self._started
        # Waiting for a person should not use up the task's time.
        if not resumed and budget.max_seconds is not None and elapsed > budget.max_seconds:
            raise _Refusal(
                Status.DENIED,
                "budget_time",
                "This task ran out of time.",
                fix="Stop calling tools and report progress to the user.",
            )

    def _resolve(self, name: str) -> Tool:
        registry = self.gateway.registry
        tool = registry.get(name)
        if tool is None:
            close = difflib.get_close_matches(name, [t.name for t in self.tools()], 3)
            raise _Refusal(
                Status.ERROR,
                "unknown_tool",
                "No such tool.",
                fix=f"Did you mean: {', '.join(close)}?" if close else "Use a listed tool.",
            )
        if reason := registry.disabled_reason(name):
            raise _Refusal(Status.DENIED, "tool_disabled", f"This tool is switched off: {reason}.")
        return tool

    def _validate(self, tool: Tool, raw: Any) -> Validated:
        try:
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw or "{}")
                except (ValueError, RecursionError):
                    raise ToolError(
                        "Arguments are not valid JSON.",
                        fix="Send them again as one complete JSON object.",
                        code="invalid_arguments",
                    ) from None
            raw = {} if raw is None else raw
            if not isinstance(raw, Mapping):
                raise ToolError("Arguments must be a JSON object.", code="invalid_arguments")
            args = tool.validate(dict(raw))
            for check in tool.checks:
                if problem := check(dict(args.values)):
                    raise ToolError(
                        problem,
                        fix="Correct the arguments and call again.",
                        code="invalid_arguments",
                    )
            self._invalid[tool.name] = 0
            return args
        except ToolError as exc:
            self._invalid[tool.name] += 1
            cap = self.budget.max_invalid_calls
            if cap is not None and self._invalid[tool.name] > cap:
                raise _Refusal(
                    Status.DENIED,
                    "repeated_invalid",
                    exc.message,
                    fix="Stop calling this tool. Tell the user what information is missing.",
                ) from None
            raise _Refusal(Status.ERROR, exc.code, exc.message, fix=exc.fix) from None

    def _stop_loops(self, tool: Tool, args: Validated, resumed: bool) -> None:
        cap = self.budget.max_identical_calls
        if cap is None or resumed:
            return
        mark = digest([tool.name, args.canonical])
        self._seen[mark] += 1
        if self._seen[mark] > cap:
            raise _Refusal(
                Status.DENIED,
                "repeated_call",
                f"The same call was already made {cap} times in this task.",
                fix="Use the earlier result or try a different approach.",
            )

    def _require_steps(self, tool: Tool, args: Validated) -> None:
        for step in tool.steps:
            same = {name: args.canonical.get(name) for name in step.same}
            if any(
                name == step.tool and all(k in earlier and earlier[k] == v for k, v in same.items())
                for name, earlier in self._done
            ):
                continue
            detail = f" with the same {', '.join(sorted(same))}" if same else ""
            raise _Refusal(
                Status.ERROR,
                "step_required",
                f"{step.tool} must succeed first{detail}. Nothing was changed.",
                fix=f"Call {step.tool}{detail}, check its result, then call this again.",
            )

    def _missing_scopes(self, tool: Tool) -> frozenset[str]:
        return tool.scopes - (self.principal.scopes & self.agent.scopes)

    def _cost(self, tool: Tool, args: Validated) -> Decimal | None:
        if tool.cost is None:
            return None
        try:
            cost = Decimal(str(tool.cost(dict(args.values))))
        except InvalidOperation:
            cost = Decimal("NaN")
        if not cost.is_finite() or cost < 0:
            raise _Refusal(Status.DENIED, "invalid_cost", "The cost could not be determined.")
        cap = tool.max_cost_per_call
        if cap is not None and cost > Decimal(str(cap)):
            raise _Refusal(
                Status.DENIED,
                "over_call_limit",
                f"The amount is above the limit of {cap} per call.",
            )
        return cost

    async def _reserve(self, tool: Tool, cost: Decimal | None) -> list[tuple[str, str]]:
        store = self.gateway.store
        held: list[tuple[str, str]] = []

        async def take(
            kind: str, amount: Decimal, most: Any, limit: RateLimit | SpendLimit, alone: bool
        ) -> None:
            key = self._limit_key(kind, tool, limit, alone)
            got = await store.reserve(key, amount, Decimal(str(most)), limit.per_seconds)
            if got is None:
                for _, reservation in held:
                    await store.unreserve(reservation)
                raise _Refusal(
                    Status.DENIED,
                    f"{kind}_limit",
                    f"The {kind} limit for this tool is used up for now.",
                    fix="Do not retry straight away. Tell the user.",
                )
            held.append((kind, got))

        cap = self.budget.max_spend
        if cost and cap is not None and self.spent + cost > Decimal(str(cap)):
            raise _Refusal(Status.DENIED, "budget_spend", "This task would exceed its spend limit.")
        # Taken before the first await below, so parallel calls cannot both fit.
        self.spent += cost or 0
        try:
            rates, spends = tool.rate_limits, tool.spend_limits if cost else ()
            for rate in rates:
                await take("rate", Decimal(1), rate.calls, rate, len(rates) == 1)
            for spend in spends:
                await take("spend", cost or Decimal(0), spend.amount, spend, len(spends) == 1)
        except BaseException:
            self.spent -= cost or 0
            raise
        return held

    def _limit_key(self, kind: str, tool: Tool, limit: RateLimit | SpendLimit, alone: bool) -> str:
        """Names the count that a limit draws on. The TypeScript package builds the same keys."""
        tenant, user = self.principal.tenant, self.principal.id
        if alone and limit.per == "user" and limit.group is None:
            # The key that 0.2.0 used, so an upgrade does not reset what was already used.
            return canonical_json([kind, tenant, user, tool.name])
        who = {
            "user": [tenant, user],
            "agent": [tenant, self.agent.id],
            "tenant": [tenant],
            "everyone": [],
        }[limit.per]
        what = ["tool", tool.name] if limit.group is None else ["group", limit.group]
        window_ms = round(limit.per_seconds * 1000)
        return canonical_json([kind, limit.per, what, window_ms, who])

    async def _token(self, tool: Tool) -> Token:
        gw = self.gateway
        assert gw.token_provider is not None and tool.audience is not None
        try:
            token = await asyncio.wait_for(
                gw.token_provider(self.principal, self.agent, tool.audience, tool.scopes),
                _HOOK_TIMEOUT_S,
            )
        except Exception as exc:
            log.error("Token provider failed for %s: %s", tool.name, type(exc).__name__)
            raise _Refusal(
                Status.DENIED, "no_token", "Access for this user could not be obtained."
            ) from None
        life = token.expires_at - gw.clock()
        if token.audience != tool.audience or not 0 < life <= gw.policy.max_token_ttl_s:
            log.error("Token provider returned an unsuitable token for %s", tool.name)
            raise _Refusal(Status.DENIED, "no_token", "Access for this user could not be obtained.")
        return token

    async def _require_approval(
        self, tool: Tool, args: Validated, ctx: ToolContext, trail: _Trail, binding: str
    ) -> Approval:
        store, now = self.gateway.store, self.gateway.clock()
        approval = await store.find_approval(binding)
        if approval is None:
            assert trail.decision is not None
            request_id = new_id("apr")
            approval = await store.request_approval(
                Approval(
                    id=request_id,
                    binding=binding,
                    tool=tool.name,
                    arguments=args.canonical,
                    principal=self.principal.id,
                    tenant=self.principal.tenant,
                    agent=self.agent.id,
                    task_id=self.task_id,
                    call_id=trail.call_id,
                    reason=trail.decision.reason,
                    preview=await self._preview(tool, args, ctx),
                    created_at=now,
                    expires_at=now + self.gateway.policy.approval_ttl_s,
                )
            )
            if approval.id == request_id:  # or another process asked first
                await self._notify(approval)
        trail.approval_id = approval.id
        trail.approver = approval.approver or None
        if approval.status == "denied":
            raise _Refusal(
                Status.DENIED,
                "approval_rejected",
                "A person rejected this action."
                + (f" Note: {approval.note}" if approval.note else ""),
                fix="Do not repeat it.",
                approval_id=approval.id,
            )
        if approval.status != "approved":
            raise _Refusal(
                Status.APPROVAL_REQUIRED,
                "approval_required",
                "This action is waiting for a person to approve these exact arguments.",
                fix="Tell the user it needs approval. Do not call it again meanwhile.",
                approval_id=approval.id,
            )
        return approval

    async def _notify(self, approval: Approval) -> None:
        if (notify := self.gateway.on_approval) is None:
            return
        try:
            await _hook(notify, copy.deepcopy(approval))
        except Exception as exc:
            log.error("on_approval failed for %s: %s", approval.id, type(exc).__name__)
            log.debug("on_approval failure detail", exc_info=True)

    async def _preview(self, tool: Tool, args: Validated, ctx: ToolContext) -> Any:
        if tool.preview is None:
            return None
        try:
            if tool.audience:
                ctx = replace(ctx, token=await self._token(tool))
            preview = await _hook(tool.preview, dict(args.values), ctx)
        except Exception as exc:
            log.warning("Preview for %s failed: %s", tool.name, type(exc).__name__)
            return "Preview unavailable."
        return self.gateway.screener.screen(preview)[0]

    # -- outcomes --------------------------------------------------------------------------

    async def _finish_write(
        self, tool: Tool, trail: _Trail, lease: _Lease, data: Any
    ) -> ToolResult:
        screened = self._screen(tool, data)
        if self._unexpected(tool, data):
            # The change was made, so this must not look like a failure.
            screened["warnings"].append(
                "The change was made, but this result is not in the expected format. "
                "Do not rely on its details."
            )
        try:
            await self.gateway.store.complete(lease.key, lease.token, screened)
        except Exception as exc:
            # The write happened. The lease will expire into "unknown", which is still safe.
            log.critical("Could not record a completed write: %s", type(exc).__name__)
        return self._success(tool, trail, screened)

    @staticmethod
    def _unexpected(tool: Tool, data: Any) -> bool:
        if problem := tool.output_problem(data):
            log.error("Tool %s returned an unexpected result: %s", tool.name, problem)
        return problem is not None

    def _screen(self, tool: Tool, data: Any) -> dict[str, Any]:
        clean, warnings, suspicious = self.gateway.screener.screen(data)
        return {
            "data": clean,
            "warnings": warnings,
            "untrusted": tool.untrusted_output or suspicious,
        }

    def _success(
        self, tool: Tool, trail: _Trail, screened: Any, *, replayed: bool = False
    ) -> ToolResult:
        if not (
            isinstance(screened, dict) and screened.keys() == {"data", "warnings", "untrusted"}
        ):
            screened = self._screen(tool, screened)  # settled by hand
        self.tainted = self.tainted or screened["untrusted"]
        return ToolResult(Status.OK, tool.name, trail.call_id, replayed=replayed, **screened)

    # -- identity and audit ----------------------------------------------------------------

    def _idempotency_key(self, tool: Tool, args: Validated, call_id: str) -> str:
        parts = [
            self.principal.tenant,
            self.principal.id,
            self.agent.id,
            self.task_id,
            tool.name,
            args.canonical,
            call_id if tool.repeatable else None,
        ]
        return "ltc_" + digest(parts, self.gateway.digest_key)

    def _binding(self, tool: Tool, args: Validated) -> str:
        who = [self.principal.tenant, self.principal.id, self.agent.id, self.task_id]
        return digest([*who, tool.fingerprint, args.canonical], self.gateway.digest_key)

    def _redacted(self, tool: Tool, arguments: Args) -> Args:
        hidden = {k: "[redacted]" if k in tool.sensitive else v for k, v in arguments.items()}
        clean: Args = self.gateway.screener.redact(hidden)
        return clean

    def _event(self, kind: str, name: str, trail: _Trail) -> dict[str, Any]:
        tool, decision = trail.tool, trail.decision
        return {
            "type": kind,
            "time": self.gateway.clock(),
            "tool": name[:128],
            "tool_version": tool.version if tool else None,
            "tier": tool.tier.name if tool else None,
            "owner": tool.owner if tool else None,
            "arguments": trail.arguments,
            "principal": self.principal.id,
            "tenant": self.principal.tenant,
            "agent": self.agent.id,
            "task_id": self.task_id,
            "call_id": trail.call_id,
            "decision": decision.control.name if decision else None,
            "decision_reason": decision.reason if decision else None,
            "approval_id": trail.approval_id,
            "approver": trail.approver,
            "idempotency_key": trail.key,
        }

    def _audit_outcome(
        self,
        name: str,
        trail: _Trail,
        status: str,
        code: str,
        started: float,
        result: ToolResult | None = None,
    ) -> None:
        event = self._event("tool.outcome", name, trail)
        event |= {
            "status": status,
            "code": code,
            "attempts": trail.attempts,
            "replayed": bool(result and result.replayed),
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
        }
        try:
            self.gateway.audit.write(event)
        except Exception as exc:
            # The call is over, so hiding its result would only make things worse.
            log.critical("Could not write an audit outcome: %s", type(exc).__name__)


@dataclass
class _Lease:
    key: str = ""
    token: str = ""
    started: bool = False
    effects_possible: bool = False


async def _invoke(tool: Tool, values: Args, ctx: ToolContext) -> Any:
    return await _maybe_thread(tool.invoke, tool.is_async, values, ctx)


async def _hook(fn: Callable[..., Any], *args: Any) -> Any:
    run = _maybe_thread(fn, inspect.iscoroutinefunction(fn), *args)
    return await asyncio.wait_for(run, _HOOK_TIMEOUT_S)


async def _maybe_thread(fn: Callable[..., Any], is_async: bool, *args: Any) -> Any:
    """Await async functions; run sync ones in a thread so they cannot block the loop."""
    if is_async:
        return await fn(*args)
    context = contextvars.copy_context()
    result = await asyncio.get_running_loop().run_in_executor(None, lambda: context.run(fn, *args))
    return await result if inspect.isawaitable(result) else result
