"""Offer the governed tools to any MCP client, in any language, over stdio.

pip install "llm-toolcall[mcp]"
Client command: python examples/mcp_server.py
"""

from __future__ import annotations

import asyncio

from support_tools import AGENT, USER, gateway

from llm_toolcall import Budget
from llm_toolcall.mcp import serve_stdio

# One process serves one user. It is long-lived, so the time and call caps are lifted.
session = gateway.session(USER, AGENT, budget=Budget(max_calls=None, max_seconds=None))

if __name__ == "__main__":
    asyncio.run(serve_stdio(session))
