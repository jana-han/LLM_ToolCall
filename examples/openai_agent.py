"""An agent loop on the OpenAI Responses API.

    pip install llm-toolcall openai
    export OPENAI_API_KEY=... OPENAI_MODEL=...
    python examples/openai_agent.py "What is the total of order A-100?"

For Chat Completions, or a compatible server such as vLLM or Ollama, use ``openai_chat_tools``
and ``run_openai_chat`` in the same way.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from openai import AsyncOpenAI
from support_tools import AGENT, USER, gateway

from llm_toolcall.adapters import openai_responses_tools, run_openai_responses


async def main(question: str) -> None:
    client = AsyncOpenAI()
    session = gateway.session(USER, AGENT)
    items: list[Any] = [{"role": "user", "content": question}]
    while True:
        response = await client.responses.create(
            model=os.environ["OPENAI_MODEL"],
            tools=openai_responses_tools(session.tools()),
            input=items,
        )
        items += response.output
        turn = await run_openai_responses(session, response)
        if not turn:
            break
        items += turn.messages
        for waiting in turn.pending:
            print(f"Waiting for approval: {waiting.approval_id}")
    print(response.output_text)


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "What is the total of order A-100?"))
