from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from llm_toolcall import Agent, Gateway, MemoryAudit, Principal, RiskTier, Session, ToolContext

SCOPES = {"crm:read", "tickets:write", "refunds:write"}
USER = Principal("user-1", SCOPES, tenant="acme")
MANAGER = Principal("manager-1", {"refunds:approve"}, tenant="acme")
AGENT = Agent("support-bot", SCOPES)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("llm_toolcall.gateway._BACKOFF_BASE_S", 0.0001)


def session(gateway: Gateway, **options: Any) -> Session:
    return gateway.session(USER, AGENT, **options)


def add_write(gateway: Gateway, body: Callable[[], Any] | None = None, **options: Any) -> list[str]:
    """Register a ``create_ticket`` write and return the log of its real executions."""
    done: list[str] = []

    async def create_ticket(title: str, ctx: ToolContext) -> dict[str, str]:
        """Create a support ticket."""
        if body:
            body()
        done.append(ctx.idempotency_key)
        return {"ticket": title}

    defaults: dict[str, Any] = {
        "tier": RiskTier.REVERSIBLE_WRITE,
        "owner": "support",
        "scopes": {"tickets:write"},
    }
    gateway.tool(**{**defaults, **options})(create_ticket)
    return done


def events(gateway: Gateway, kind: str = "tool.outcome") -> list[dict[str, Any]]:
    assert isinstance(gateway.audit, MemoryAudit)
    return [e for e in gateway.audit.events if e["type"] == kind]
