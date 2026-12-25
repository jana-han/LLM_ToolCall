"""An agent loop on the Anthropic Messages API.

pip install llm-toolcall anthropic
export ANTHROPIC_API_KEY=... ANTHROPIC_MODEL=...
python examples/anthropic_agent.py "Refund 25 pounds on order A-100"
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from anthropic import AsyncAnthropic
from support_tools import AGENT, MANAGER, USER, gateway

from llm_toolcall import Session
from llm_toolcall.adapters import anthropic_tools, run_anthropic


async def ask_manager(session: Session, approval_id: str) -> dict[str, Any]:
    """Stand-in for your approval screen. Returns the outcome as a message for the model."""
    request = await gateway.store.get_approval(approval_id)
    assert request is not None
    answer = await asyncio.to_thread(input, f"\nApprove: {request.preview}? [y/N] ")
    if answer.strip().lower() == "y":
        await gateway.approve(approval_id, MANAGER)
    else:
        await gateway.reject(approval_id, MANAGER)
    result = await session.resume(approval_id)
    return {"type": "text", "text": f"Approval {approval_id} result: {result.to_model_text()}"}


async def main(question: str) -> None:
    client = AsyncAnthropic()
    session = gateway.session(USER, AGENT)
    messages: list[Any] = [{"role": "user", "content": question}]
    while True:
        response = await client.messages.create(
            model=os.environ["ANTHROPIC_MODEL"],
            max_tokens=16_000,
            tools=anthropic_tools(session.tools()),
            messages=messages,
        )
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason == "pause_turn":
            continue
        turn = await run_anthropic(session, response)
        if not turn:
            break
        [reply] = turn.messages
        for waiting in turn.pending:
            assert waiting.approval_id is not None
            reply["content"].append(await ask_manager(session, waiting.approval_id))
        messages.append(reply)
    print("".join(block.text for block in response.content if block.type == "text"))
    if response.stop_reason != "end_turn":
        print(f"(stopped early: {response.stop_reason})")


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "What is the total of order A-100?"))
