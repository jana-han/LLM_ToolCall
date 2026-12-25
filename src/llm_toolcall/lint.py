"""Advice on tool design, drawn from common failure modes."""

from __future__ import annotations

import json
from collections.abc import Iterable

from .tool import Tool
from .types import RiskTier

VAGUE = frozenset(
    {"user", "id", "data", "input", "value", "name", "type", "item", "object", "date"}
)
TOKEN_BUDGET = 10_000


def estimate_tokens(tools: Iterable[Tool]) -> int:
    """Rough size of the definitions, at four characters a token. Use it only for a warning."""
    return sum(len(json.dumps(t.definition())) for t in tools) // 4


def lint(tools: Iterable[Tool]) -> list[str]:
    """Return advice as ``tool: message`` lines."""
    pool, out = list(tools), []
    for tool in pool:
        say = [
            f"parameter '{p}' is vague; say what it holds, such as '{p}_id'"
            if p in ("user", "item", "object")
            else f"parameter '{p}' is vague; name what it holds"
            for p in tool.input_schema.get("properties", {})
            if p in VAGUE
        ]
        say += [
            f"parameter '{p}' has no description"
            for p, schema in tool.input_schema.get("properties", {}).items()
            if "description" not in schema and "$ref" not in schema
        ]
        if len(tool.description) < 20:
            say.append("description is too short to choose the tool by")
        if tool.tier.is_write and tool.check_status is None:
            say.append("write has no check_status, so a timeout needs a person to resolve it")
        if tool.tier is RiskTier.REVERSIBLE_WRITE and tool.compensate is None:
            say.append("reversible write has no compensate hook")
        if tool.tier is RiskTier.IRREVERSIBLE and tool.preview is None:
            say.append("irreversible tool has no preview for the approver")
        out += [f"{tool.name}: {s}" for s in say]
    if (size := estimate_tokens(pool)) > TOKEN_BUDGET:
        out.append(f"definitions take about {size} tokens; load them on demand with tool search")
    return out
