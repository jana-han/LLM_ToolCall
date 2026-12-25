"""Governed tool calling: the model proposes a call, a deterministic layer decides."""

from .audit import AuditSink, AuditTampered, JsonlAudit, LoggingAudit, MemoryAudit, verify_audit
from .doctor import doctor
from .errors import (
    ConfigurationError,
    OutcomeUnknown,
    PinMismatch,
    ToolError,
    TransientError,
)
from .gateway import Action, Gateway, Session, TokenProvider
from .policy import Budget, Control, Decision, Policy, PolicyRequest
from .registry import Registry
from .saga import Saga, SagaFailed, SagaPaused
from .screening import Screener
from .store import Approval, SqliteStore, Store
from .tool import Applied, NotApplied, RateLimit, Requires, Sensitive, SpendLimit, Tool
from .types import Agent, Principal, RiskTier, Status, Token, ToolContext, ToolResult

__version__ = "0.3.0"

__all__ = [
    "Action",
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
    "Requires",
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
    "doctor",
    "verify_audit",
]
