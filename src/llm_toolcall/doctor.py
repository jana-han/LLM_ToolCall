"""Checks that a gateway is set up for real writes, not only for a first try."""

from __future__ import annotations

from .audit import JsonlAudit, LoggingAudit, MemoryAudit
from .gateway import Gateway
from .policy import Control
from .types import RiskTier


def doctor(gateway: Gateway) -> list[str]:
    """Return what to change before production. Empty means nothing was found.

    It cannot see network limits, who your login system lets approve, or where the logs go.
    """
    say = []
    if getattr(gateway.store, "in_memory", False):
        say.append(
            "store: in memory, so a restart forgets approvals and finished writes; "
            "use SqliteStore(path) or PostgresStore"
        )
    audit = gateway.audit
    if isinstance(audit, MemoryAudit):
        say.append("audit: in memory, so a restart loses it; use JsonlAudit or your own sink")
    elif isinstance(audit, LoggingAudit):
        say.append("audit: goes to Python logging at INFO, which most setups hide; use JsonlAudit")
    elif isinstance(audit, JsonlAudit) and not audit.keyed:
        say.append("audit: has no key, so whoever can edit the file can rebuild the chain")
    if not gateway.digest_key:
        say.append("digest_key: not set, so logged keys let someone test guesses about arguments")
    if not gateway.registry.pinned:
        say.append("pins: not set, so a changed tool is accepted; run `lock` and pass the file")
    if gateway.policy.controls.get(RiskTier.IRREVERSIBLE, Control.APPROVE) < Control.APPROVE:
        say.append("policy: irreversible tools run without approval")
    for tool in gateway.registry:
        if tool.tier is RiskTier.IRREVERSIBLE and not tool.approver_scopes:
            say.append(f"{tool.name}: no approver_scopes, so anyone in the tenant can approve it")
        if tool.tier.is_write and tool.check_status is None:
            say.append(f"{tool.name}: no check_status, so a lost reply needs a person to resolve")
    return say
