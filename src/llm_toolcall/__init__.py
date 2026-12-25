"""Governed tool calling: the model proposes a call, a deterministic layer decides."""

from .audit import AuditSink, AuditTampered, JsonlAudit, LoggingAudit, MemoryAudit, verify_audit
from .errors import (
    ConfigurationError,
    OutcomeUnknown,
    PinMismatch,
    ToolError,
    TransientError,
)
from .gateway import Gateway, Session, TokenProvider
from .policy import Budget, Control, Decision, Policy, PolicyRequest
from .registry import Registry
from .saga import Saga, SagaFailed, SagaPaused
from .screening import Screener
from .store import Approval, SqliteStore, Store
from .tool import Applied, NotApplied, RateLimit, Sensitive, SpendLimit, Tool
from .types import Agent, Principal, RiskTier, Status, Token, ToolContext, ToolResult

__version__ = "0.2.0"

__all__ = [
    "Agent",
    "Applied",
    "Approval",
    "AuditSink",
    "AuditTampered",
    "Budget",
    "ConfigurationError",
    "Control",
    "Decision",
    "Gateway",
    "JsonlAudit",
    "LoggingAudit",
    "MemoryAudit",
    "NotApplied",
    "OutcomeUnknown",
    "PinMismatch",
    "Policy",
    "PolicyRequest",
    "Principal",
    "RateLimit",
    "Registry",
    "RiskTier",
    "Saga",
    "SagaFailed",
    "SagaPaused",
    "Screener",
    "Sensitive",
    "Session",
    "SpendLimit",
    "SqliteStore",
    "Status",
    "Store",
    "Token",
    "TokenProvider",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolResult",
    "TransientError",
    "verify_audit",
]
