"""Deterministic policy: what happens to a call that is valid and in scope."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import IntEnum
from typing import Any

from .tool import Tool
from .types import Agent, Principal, RiskTier


class Control(IntEnum):
    """Ordered by strictness. When several apply, the strictest wins."""

    AUTO = 0
    APPROVE = 1
    DRY_RUN = 2
    DENY = 3


@dataclass(frozen=True)
class Decision:
    control: Control
    reason: str = ""


@dataclass(frozen=True)
class PolicyRequest:
    tool: Tool
    arguments: Mapping[str, Any]
    principal: Principal
    agent: Agent
    tainted: bool
    cost: Decimal | None
    saw_sensitive: bool = False


Rule = Callable[[PolicyRequest], "Decision | None"]


@dataclass(frozen=True)
class Policy:
    """Risk tiers set the default control; rules can only make it stricter."""

    controls: Mapping[RiskTier, Control] = field(default_factory=dict)
    # Applied once untrusted content has entered the session (prompt-injection containment).
    tainted_controls: Mapping[RiskTier, Control] = field(
        default_factory=lambda: {RiskTier.REVERSIBLE_WRITE: Control.APPROVE}
    )
    # Applied to tools with ``sends_out`` once the session has read sensitive data.
    leak_control: Control = Control.APPROVE
    rules: Sequence[Rule] = ()
    approval_ttl_s: float = 3600
    # Require someone other than the requesting user to approve.
    require_second_person: bool = False
    max_token_ttl_s: float = 900

    def decide(self, request: PolicyRequest) -> Decision:
        tier = request.tool.tier
        default = Control.APPROVE if tier is RiskTier.IRREVERSIBLE else Control.AUTO
        decision = Decision(self.controls.get(tier, default), f"tier {tier.name}")
        if request.tainted:
            tainted = Decision(
                self.tainted_controls.get(tier, Control.AUTO), "untrusted content in session"
            )
            decision = max(decision, tainted, key=lambda d: d.control)
        if request.saw_sensitive and request.tool.sends_out:
            leak = Decision(self.leak_control, "sensitive data could leave through this tool")
            decision = max(decision, leak, key=lambda d: d.control)
        for rule in self.rules:
            try:
                verdict = rule(request)
            except Exception:
                return Decision(Control.DENY, "a policy rule failed")
            if verdict is not None:
                if not isinstance(verdict, Decision):
                    return Decision(Control.DENY, "a policy rule returned an invalid verdict")
                decision = max(decision, verdict, key=lambda d: d.control)
        return decision


@dataclass(frozen=True)
class Budget:
    """Caps for one task (one session). ``None`` removes a cap."""

    max_calls: int | None = 50
    max_seconds: float | None = 900
    max_spend: Decimal | int | str | None = None
    max_identical_calls: int | None = 3
    # Invalid calls in a row to one tool. A valid call always gets through.
    max_invalid_calls: int | None = 3
