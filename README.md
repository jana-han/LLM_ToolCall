# LLM ToolCall

![Terminal demo: the quickstart, where a refund waits for approval before it runs](https://raw.githubusercontent.com/jana-han/LLM_ToolCall/main/docs/demo.gif)

**Let the model propose a tool call. Let ordinary code decide whether it runs.**

A wrong sentence can be corrected. A wrong refund, deletion or email has already happened. This
library puts one controlled path between your agent and your systems, so permissions, validation,
approvals, retries and audit live in code instead of in prompts.

It works with any model or agent framework, in Python (the core needs only `pydantic`) and in
[TypeScript](#typescript) (only `zod`).

```text
 model proposes          the gateway decides                                    your systems
┌──────────────┐   ┌───────────────────────────────────────────────────────┐   ┌───────────┐
│  tool call   │──▶│ registry ▶ validate ▶ authorise ▶ approve ▶ execute   │──▶│ API, DB,  │
│              │   │                                                       │   │ MCP server│
│  safe result │◀──│ screen output ◀───────────────────────────────────────│◀──│           │
└──────────────┘   └──────────────── audit record + trace ─────────────────┘   └───────────┘
```

## Install

```bash
pip install llm-toolcall
```

Until the first release is on PyPI, install from source instead:

```bash
pip install "llm-toolcall @ git+https://github.com/jana-han/LLM_ToolCall"
```

Needs Python 3.10 or later. Optional extras: `postgres` for state shared by several hosts, `mcp`
(Python 3.11+), `otel` for OpenTelemetry, and `schema` for tools defined by raw JSON Schema.

## Quick start

```python
import asyncio
from llm_toolcall import Agent, Gateway, Principal, RiskTier, ToolContext

gateway = Gateway()


@gateway.tool(tier=RiskTier.READ, owner="docs")
async def search_docs(query: str) -> list[str]:
    """Search the product documentation."""
    return [f"Result for {query}"]


@gateway.tool(tier=RiskTier.IRREVERSIBLE, owner="payments", scopes={"refunds:write"})
async def refund_order(order_id: str, amount_pence: int, ctx: ToolContext) -> str:
    """Refund an order to the customer."""
    # Pass ctx.idempotency_key to your payment provider here.
    return f"Refunded {amount_pence} on {order_id}"


async def main():
    session = gateway.session(
        Principal("sam", {"refunds:write"}),  # the signed-in user, from your auth
        Agent("support-bot", {"refunds:write"}),  # what this agent may do
    )
    print((await session.call("search_docs", {"query": "returns"})).data)

    refund = await session.call("refund_order", {"order_id": "A-1", "amount_pence": 500})
    print(refund.status)  # Status.APPROVAL_REQUIRED: nothing has run

    await gateway.approve(refund.approval_id, Principal("alex"))
    print((await session.resume(refund.approval_id)).data)  # runs those exact arguments


asyncio.run(main())
```

## Connect a model

The adapters read the provider's response and return messages ready to append. They import no SDK.

```python
from llm_toolcall.adapters import anthropic_tools, run_anthropic

tools = anthropic_tools(session.tools())  # only what this user and agent may use
turn = await run_anthropic(session, response)
messages += turn.messages  # after appending the assistant message
```

| You use | Definitions | Run the calls |
| --- | --- | --- |
| Anthropic Messages API | `anthropic_tools` | `run_anthropic` |
| OpenAI Responses API | `openai_responses_tools` | `run_openai_responses` |
| OpenAI Chat Completions and compatible servers | `openai_chat_tools` | `run_openai_chat` |
| MCP client, in any language | `serve_stdio(session)` | handled for you |
| Anything else | `tool.definition()` | `session.call(name, arguments)` |

## TypeScript

The [`typescript`](https://github.com/jana-han/LLM_ToolCall/tree/main/typescript#readme) folder holds a native package with the same controls:

```ts
gateway.tool({
  name: "refund_order",
  description: "Refund an order to the customer.",
  tier: RiskTier.IRREVERSIBLE,
  owner: "payments",
  scopes: ["refunds:write"],
  input: z.object({ orderId: z.string(), amountPence: z.int().positive() }),
  run: async ({ orderId, amountPence }, ctx) => payments.refund(orderId, amountPence, ctx.idempotencyKey),
});
```

Services in both languages can share one PostgreSQL database, so one approval screen serves both.
Other languages can use governed tools through MCP.

## What you get

| Concern | What the gateway does |
| --- | --- |
| **Risk tiers** | Reads run; irreversible actions wait for a person. Your rules can only make this stricter. |
| **Identity** | A scope must be held by both the user and the agent. Tokens are short-lived and bound to one audience. |
| **Approvals** | Bound to the exact arguments, user, task and tool version. Single use, and they expire. |
| **Safe retries** | The gateway creates the idempotency key. A write with an unclear outcome is checked, never blindly repeated. |
| **Prompt injection** | Once untrusted content enters a session, its reversible writes need approval too. |
| **Limits** | Caps on calls, time, spend, rate and repeated identical calls. |
| **Supply chain** | Tool fingerprints can be pinned, so a changed MCP description is refused. |
| **Multi-step work** | `Saga` undoes finished steps on failure, and resumes after a crash or an approval. |
| **Evidence** | Hash-chained audit log, OpenTelemetry spans, fault injection and pass^k release gates. |

Every failed control stops the call. If the audit log cannot be written, tools above the lowest
tier do not run.

## Before production

The defaults suit a first try. For real writes, change these:

- [ ] `store=SqliteStore("state.db")` on one host, or `PostgresStore(url)` on several. The default
      store is in memory, so a restart forgets approvals and finished writes.
- [ ] `audit=JsonlAudit("audit.jsonl", key=...)` or your own sink. The default writes to Python
      logging at INFO, which most setups hide.
- [ ] `digest_key=...`, a stable secret.
- [ ] `check_status` on every write, and pass `ctx.idempotency_key` to the target system.
- [ ] `approver_scopes` on irreversible tools. Without them, anyone in the tenant can approve.
- [ ] `llm-toolcall lock app:gateway` committed, passed as `pins`, and `check` run in CI.
- [ ] Network egress limits outside the process.

## What it does not do

A permitted call can still be the wrong call, and an allowed channel can still leak data. The
gateway limits what a misled model can do; it does not stop a model being misled. It also cannot
control code that calls your functions or systems directly. See the
[security model](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/security.md).

## Learn more

- [Guide](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/guide.md): tools, policy, approvals, failures, sagas, MCP, evaluation, CLI
- [Security model](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/security.md): what is enforced, and what is left to you
- [Examples](https://github.com/jana-han/LLM_ToolCall/tree/main/examples): `quickstart.py` and `release_gate.py` run offline
- [Contributing](https://github.com/jana-han/LLM_ToolCall/blob/main/CONTRIBUTING.md) · [Changelog](https://github.com/jana-han/LLM_ToolCall/blob/main/CHANGELOG.md) · [Apache 2.0 licence](https://github.com/jana-han/LLM_ToolCall/blob/main/LICENSE)
