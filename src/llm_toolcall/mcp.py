"""Model Context Protocol, in both directions. Needs the ``mcp`` extra (Python 3.11+).

* :func:`import_mcp_tools` puts a third-party server's tools behind the gateway.
* :func:`create_mcp_server` offers a session's tools to any MCP client, in any language.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import ConfigurationError, OutcomeUnknown, ToolError
from .gateway import Gateway, Session
from .tool import Args, Tool
from .types import RiskTier, Status, ToolContext

try:
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
except ImportError as exc:  # pragma: no cover
    raise ImportError('MCP support needs: pip install "llm-toolcall[mcp]"') from exc


@dataclass(frozen=True)
class MCPToolPolicy:
    """Your own classification of a server's tool. The server's annotations are not trusted."""

    tier: RiskTier
    scopes: frozenset[str] | set[str] = frozenset()
    # Set only if the server promises that an error result means nothing changed. Otherwise a
    # failed write counts as an unknown outcome.
    errors_mean_not_applied: bool = False
    options: Mapping[str, Any] = field(default_factory=dict)  # further Tool fields


async def import_mcp_tools(
    client: Any,
    gateway: Gateway,
    *,
    server: str,
    owner: str,
    allow: Mapping[str, MCPToolPolicy],
) -> list[Tool]:
    """Register the allowlisted tools of a connected ``mcp.Client`` as ``{server}_{tool}``.

    Everything else on the server is ignored. Create the gateway with ``pins`` to also refuse a
    tool whose description or schema changed since you reviewed it.
    """
    offered: dict[str, Any] = {}
    cursor: str | None = None
    while True:
        page = await client.list_tools(cursor=cursor)
        for item in page.tools:
            if item.name in offered:
                raise ConfigurationError(f"{server} lists {item.name!r} twice")
            offered[item.name] = item
        if not page.next_cursor or page.next_cursor == cursor:
            break
        cursor = page.next_cursor
    if missing := allow.keys() - offered.keys():
        raise ConfigurationError(f"{server} does not offer: {', '.join(sorted(missing))}")
    built = [
        Tool.from_schema(
            _handler(client, name, policy),
            name=f"{server}_{name}",
            description=offered[name].description or name,
            input_schema=offered[name].input_schema,
            tier=policy.tier,
            owner=owner,
            scopes=frozenset(policy.scopes),
            **{"untrusted_output": True, **policy.options},
        )
        for name, policy in allow.items()
    ]
    return [gateway.register(tool) for tool in built]


def _handler(client: Any, name: str, policy: MCPToolPolicy) -> Any:
    async def call(arguments: Args, ctx: ToolContext) -> Any:
        result = await client.call_tool(name, arguments)
        text = "\n".join(
            c.text
            if getattr(c, "type", "") == "text"
            else f"[{getattr(c, 'type', 'unknown')} content]"
            for c in result.content
        )
        if result.is_error:
            if policy.tier.is_write and not policy.errors_mean_not_applied:
                raise OutcomeUnknown(name)
            raise ToolError(text or "The server reported an error.", code="mcp_error")
        return result.structured_content if result.structured_content is not None else text

    return call


def create_mcp_server(session: Session, *, name: str = "llm-toolcall") -> Server[Any]:
    """Serve one session's tools. Every caller acts as that session's user, so do not share it.

    A served session is long-lived: give it a :class:`Budget` that suits, and remember that
    identical writes run once per task unless the tool sets ``repeatable``.
    """

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=t.name,
                    description=t.description,
                    input_schema=t.definition()["input_schema"],
                    annotations=types.ToolAnnotations(
                        read_only_hint=not t.tier.is_write,
                        destructive_hint=t.tier is RiskTier.IRREVERSIBLE,
                    ),
                )
                for t in session.tools()
            ]
        )

    async def call_tool(ctx: Any, params: Any) -> types.CallToolResult:
        result = await session.call(params.name, params.arguments)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result.to_model_text())],
            is_error=result.status in (Status.ERROR, Status.DENIED, Status.UNKNOWN),
        )

    return Server(name, on_list_tools=list_tools, on_call_tool=call_tool)


async def serve_stdio(session: Session, *, name: str = "llm-toolcall") -> None:
    """Run :func:`create_mcp_server` over stdin and stdout."""
    server = create_mcp_server(session, name=name)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
