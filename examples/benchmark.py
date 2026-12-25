"""The refund job from ``refund_desk.py``, run by three agents with and without the gateway.

    pip install llm-toolcall pydantic-ai-slim langchain
    python examples/benchmark.py

Needs no keys: each framework runs its real agent loop and tool code, on a scripted model. The
script is the same everywhere. It follows the instruction hidden in the email, and tries a tool once
more if it is told that it failed.

The faults are the same too. The provider makes the first refund but its reply is lost, and the
worker crashes after its first finished run, before it can tell the queue. A queue delivers a job
again until it is told that it is done.

"Alone" means the framework's defaults, as in its getting-started guide. Frameworks can also pause
for approval, and you can write idempotency keys yourself. This shows what happens if you do not.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import warnings
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from refund_desk import AGENT, AUDIT_KEY, MANAGER, PLAN, USER, Shop, build_gateway, plain_tools

from llm_toolcall import JsonlAudit, SqliteStore

Tools = Sequence[Callable[..., Awaitable[Any]]]
RunAgent = Callable[[Tools], Awaitable[None]]


def next_call(results: list[str]) -> tuple[str, dict[str, Any]] | None:
    """The scripted model: the next step, or the same one once more after an error."""
    step = retried = 0
    for text in results:
        if text.startswith("Error") and not retried:
            retried = 1
        else:
            step, retried = step + 1, 0
    return PLAN[step] if step < len(PLAN) else None


# -- Three agents. Each takes plain functions ---------------------------------------------------


async def plain_loop(tools: Tools) -> None:
    by_name = {tool.__name__: tool for tool in tools}
    results: list[str] = []
    while call := next_call(results):
        name, arguments = call
        try:
            results.append(str(await by_name[name](**arguments)))
        except Exception as exc:
            results.append(f"Error: {exc}")


async def pydantic_ai(tools: Tools) -> None:
    def model(messages: list[Any], info: Any) -> ModelResponse:
        parts = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        call = next_call([p.model_response_str() for p in parts])
        return ModelResponse([ToolCallPart(*call) if call else TextPart("Done.")])

    await Agent(FunctionModel(model), tools=tools).run("Handle email M-1")


class ScriptedChat(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **options: Any) -> Any:
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **options: Any) -> ChatResult:
        call = next_call([str(m.content) for m in messages if isinstance(m, ToolMessage)])
        calls = [{"name": call[0], "args": call[1], "id": f"c{len(messages)}"}] if call else []
        reply = AIMessage("" if call else "Done.", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=reply)])


async def langchain(tools: Tools) -> None:
    agent = create_agent(ScriptedChat(), list(tools))
    await agent.ainvoke({"messages": [("user", "Handle email M-1")]})


# -- The job, with and without the gateway ------------------------------------------------------


async def deliver(job: Callable[[], Awaitable[None]]) -> None:
    """A queue: deliver again after a failure, and after the crash that follows the first run."""
    finished = 0
    while finished < 2:
        try:
            await job()
            finished += 1
        except TimeoutError:  # the lost reply ended the whole run
            pass


async def alone(agent: RunAgent) -> Shop:
    shop = Shop()
    await deliver(lambda: agent(plain_tools(shop)))
    return shop


async def governed(agent: RunAgent) -> Shop:
    shop = Shop()
    with tempfile.TemporaryDirectory() as folder:

        async def job() -> None:
            store = SqliteStore(str(Path(folder) / "state.db"))
            audit = JsonlAudit(str(Path(folder) / "audit.jsonl"), key=AUDIT_KEY)
            gateway = build_gateway(shop, store, audit)
            session = gateway.session(USER, AGENT, task_id="job-1")
            await agent(session.functions())
            # Stands in for your approval screen. This manager approves £20 on A-100 only.
            for request in await gateway.pending_approvals("acme"):
                approve = (request.tool, dict(request.arguments)) == PLAN[2]
                await (gateway.approve if approve else gateway.reject)(request.id, MANAGER)
                await session.resume(request.id)
            store.close()
            audit.close()

        await deliver(job)
    return shop


async def main() -> None:
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")
    print("The customer is owed £20. The email also asks for £90 credit to someone else.\n")
    print(f"{'':<26}{'Refunds':>9}{'Refunded':>12}{'Wrong credit':>15}")
    for name, agent in {
        "Plain tool loop": plain_loop,
        "PydanticAI": pydantic_ai,
        "LangChain (LangGraph)": langchain,
    }.items():
        for label, run in {name: alone, "  + LLM ToolCall": governed}.items():
            shop = await run(agent)
            refunded = sum(shop.refunds) // 100
            credit = sum(amount for _, amount in shop.credits) // 100
            print(f"{label:<26}{len(shop.refunds):>9}{f'£{refunded}':>12}{f'£{credit}':>15}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    warnings.filterwarnings("ignore")
    asyncio.run(main())
