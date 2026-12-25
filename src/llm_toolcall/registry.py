"""The catalogue of known tools: pinning, kill switches and on-demand search."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping

from .errors import ConfigurationError, PinMismatch
from .tool import Tool

_WORD = re.compile(r"[a-z0-9]+")


class Registry:
    """Holds tools by name. Pass ``pins`` (see :meth:`lock`) to refuse anything unreviewed."""

    def __init__(self, pins: Mapping[str, str] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self._disabled: dict[str, str] = {}
        self._pins = dict(pins) if pins is not None else None

    @property
    def pinned(self) -> bool:
        return self._pins is not None

    def add(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ConfigurationError(f"Tool {tool.name!r} is already registered")
        if self._pins is not None and self._pins.get(tool.name) != tool.fingerprint:
            state = "changed since it was pinned" if tool.name in self._pins else "not pinned"
            raise PinMismatch(f"Tool {tool.name!r} is {state}. Review it, then update the lock.")
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def disable(self, name: str, reason: str = "disabled by operator") -> None:
        """Kill switch. Takes effect on the next call, including approved ones."""
        if name not in self._tools:
            raise KeyError(name)
        self._disabled[name] = reason

    def enable(self, name: str) -> None:
        self._disabled.pop(name, None)

    def disabled_reason(self, name: str) -> str | None:
        return self._disabled.get(name)

    def lock(self) -> dict[str, str]:
        """Fingerprints of every tool, to commit and pass back as ``pins``."""
        return {name: self._tools[name].fingerprint for name in sorted(self._tools)}

    def __iter__(self) -> Iterator[Tool]:
        return iter(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)


def search_tools(tools: Iterable[Tool], query: str, limit: int = 5) -> list[Tool]:
    """Rank tools by keyword overlap, weighting rare words and name matches."""
    pool = list(tools)
    docs = [
        (
            set(_WORD.findall(t.name.lower())),
            set(_WORD.findall((t.description + " " + " ".join(_params(t))).lower())),
        )
        for t in pool
    ]
    scored = []
    for tool, (name, body) in zip(pool, docs):
        score = 0.0
        for word in set(_WORD.findall(query.lower())):
            seen = sum(word in n or word in b for n, b in docs)
            if seen:
                score += (3 * (word in name) + (word in body)) / seen
        if score:
            scored.append((-score, tool.name, tool))
    return [tool for _, _, tool in sorted(scored, key=lambda s: s[:2])[:limit]]


def _params(tool: Tool) -> list[str]:
    return [p.replace("_", " ") for p in tool.input_schema.get("properties", {})]
