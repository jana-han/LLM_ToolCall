"""Provider formats in, provider formats out. No provider SDK is imported.

Each ``run_*`` function takes the provider's response (SDK object or plain dict), runs its tool
calls and returns a :class:`ToolTurn`. Append ``turn.messages`` to the conversation, after the
assistant's own message.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from .gateway import Session
from .tool import Tool
from .types import Status, ToolResult


class IncompleteResponse(Exception):
    """The model stopped early, so its tool calls may be cut off and were not run."""


@dataclass
class ToolTurn:
    """Falsy when the model asked for no tools, which normally means it is finished."""

    results: list[ToolResult] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.results)

    @property
    def pending(self) -> list[ToolResult]:
        """Results that are waiting for a person's approval."""
        return [r for r in self.results if r.status is Status.APPROVAL_REQUIRED]


Call = tuple[str, Any, str]
"""A proposed call, not run yet: tool name, arguments and call ID."""


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


# -- Anthropic Messages API --------------------------------------------------------------------


def anthropic_tools(
    tools: Iterable[Tool], *, strict: bool = False, defer: Collection[str] = ()
) -> list[dict[str, Any]]:
    """Definitions for ``client.messages.create(tools=...)``.

    ``defer`` names tools to load on demand; also add Anthropic's tool-search tool to the list.
    """
    out = []
    for tool in tools:
        definition = tool.definition()
        if strict:
            definition["strict"] = True
        if tool.name in defer:
            definition["defer_loading"] = True
        out.append(definition)
    return out


def anthropic_calls(message: Any) -> list[Call]:
    """The ``tool_use`` blocks of a Messages API response, without running them."""
    blocks = [b for b in _get(message, "content") or [] if _get(b, "type") == "tool_use"]
    if blocks and (reason := _get(message, "stop_reason")) != "tool_use":
        raise IncompleteResponse(f"stop_reason is {reason!r}")
    return [(_get(b, "name"), _get(b, "input"), _get(b, "id")) for b in blocks]


async def run_anthropic(session: Session, message: Any) -> ToolTurn:
    """Run the ``tool_use`` blocks of a Messages API response."""
    if not (calls := anthropic_calls(message)):
        return ToolTurn()
    results = await session.call_many(calls)
    content = [
        {
            "type": "tool_result",
            "tool_use_id": r.call_id,
            "content": r.to_model_text(),
            "is_error": r.status in (Status.ERROR, Status.DENIED, Status.UNKNOWN),
        }
        for r in results
    ]
    # All results go back in one user message, which the API needs for parallel calls.
    return ToolTurn(results, [{"role": "user", "content": content}])


# -- OpenAI Chat Completions (and compatible servers) -------------------------------------------


def openai_chat_tools(tools: Iterable[Tool]) -> list[dict[str, Any]]:
    """Definitions for ``client.chat.completions.create(tools=...)``."""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.definition()["input_schema"],
            },
        }
        for t in tools
    ]


def openai_chat_calls(completion: Any) -> list[Call]:
    """The tool calls in the first choice of a chat completion, without running them."""
    choice = (_get(completion, "choices") or [None])[0]
    calls = _get(_get(choice, "message"), "tool_calls") or []
    # Some compatible servers report "stop" alongside complete tool calls.
    if calls and (reason := _get(choice, "finish_reason")) not in ("tool_calls", "stop"):
        raise IncompleteResponse(f"finish_reason is {reason!r}")
    return [
        (
            _get(_get(c, "function"), "name", ""),
            _get(_get(c, "function"), "arguments"),
            _get(c, "id"),
        )
        for c in calls
    ]


async def run_openai_chat(session: Session, completion: Any) -> ToolTurn:
    """Run the tool calls in the first choice of a chat completion."""
    if not (calls := openai_chat_calls(completion)):
        return ToolTurn()
    results = await session.call_many(calls)
    return ToolTurn(
        results,
        [
            {"role": "tool", "tool_call_id": r.call_id, "content": r.to_model_text()}
            for r in results
        ],
    )


# -- OpenAI Responses API ----------------------------------------------------------------------


def openai_responses_tools(tools: Iterable[Tool]) -> list[dict[str, Any]]:
    """Definitions for ``client.responses.create(tools=...)``.

    ``strict`` is off because strict mode has no optional parameters. The gateway validates.
    """
    return [
        {
            "type": "function",
            "name": t.name,
            "description": t.description,
            "parameters": t.definition()["input_schema"],
            "strict": False,
        }
        for t in tools
    ]


def openai_responses_calls(response: Any) -> list[Call]:
    """The ``function_call`` items of a Responses API response, without running them."""
    calls = [i for i in _get(response, "output") or [] if _get(i, "type") == "function_call"]
    if calls and (status := _get(response, "status")) != "completed":
        raise IncompleteResponse(f"status is {status!r}")
    return [(_get(c, "name"), _get(c, "arguments"), _get(c, "call_id")) for c in calls]


async def run_openai_responses(session: Session, response: Any) -> ToolTurn:
    """Run the ``function_call`` items of a Responses API response."""
    if not (calls := openai_responses_calls(response)):
        return ToolTurn()
    results = await session.call_many(calls)
    return ToolTurn(
        results,
        [
            {"type": "function_call_output", "call_id": r.call_id, "output": r.to_model_text()}
            for r in results
        ],
    )
