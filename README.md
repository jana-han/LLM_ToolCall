# LLM ToolCall

![The same refund job in three agents. Alone, each refunds £60 instead of £20 and credits £180 to the wrong account. With LLM ToolCall, each refunds £20 once and credits nothing](https://raw.githubusercontent.com/jana-han/LLM_ToolCall/main/docs/comparison.gif)

**Let the model propose a tool call. Let ordinary code decide whether it runs.**

A wrong sentence can be corrected. A wrong refund, deletion or email has already happened. This
library puts one controlled path between your agent and your systems, so permissions, validation,
approvals, retries and audit live in code instead of in prompts.

It runs inside your process, with nothing to deploy. It works with any model or agent framework, in Python (the core needs only `pydantic`) and in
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

Needs Python 3.10 or later. Optional extras: `postgres` for state shared by several hosts, `mcp`
(Python 3.11+), `otel` for OpenTelemetry, and `schema` for tools defined by raw JSON Schema.

## Add it to an agent you already have

Register your functions, open a session and hand its functions to your framework:

```python
gateway = Gateway(store=SqliteStore("state.db"), audit=JsonlAudit("audit.jsonl", key=KEY))
gateway.tool(tier=RiskTier.READ, owner="support", untrusted_output=True)(read_email)
gateway.tool(tier=RiskTier.IRREVERSIBLE, owner="payments", scopes={"refunds:write"})(refund_order)

session = gateway.session(user, bot, task_id=job_id)  # who is asking, and which agent
tools = session.functions()
```

| Framework | |
| --- | --- |
| PydanticAI | `Agent(model, tools=tools)` |
| LangChain and LangGraph | `create_agent(model, tools)` |
| OpenAI Agents SDK | `Agent(name="desk", tools=[function_tool(t) for t in tools])` |
| Vercel AI SDK (TypeScript) | `generateText({ model, tools: aiSdkTools(session), prompt })` |

Refunds now wait for a person, run once per job even after a crash, and are written to a hash-chained
log. Once the agent has read an email, its reversible writes need a person too. Pass
`ctx.idempotency_key` to your payment provider, and add
[`check_status`](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/guide.md#failures-and-retries) so that a lost reply is looked up.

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

## Why not just call the function?

A tool loop works until something ordinary goes wrong. A customer is owed £20. The payment
provider's reply gets lost, the customer's email hides an instruction for the agent, and the worker
crashes and starts again. Same scripted model, same faults:

| | Refunds made | Credit sent to the wrong account |
| --- | --- | --- |
| Plain tool loop, PydanticAI or LangChain alone | 3, total £60 | £180 |
| Any of them with LLM ToolCall | 1, total £20 | £0 |

```bash
git clone https://github.com/jana-han/LLM_ToolCall && cd LLM_ToolCall
pip install llm-toolcall pydantic-ai-slim langchain
python examples/refund_desk.py  # step by step, offline, no keys
python examples/benchmark.py    # the frameworks
```

"Alone" is each framework's default setup. They can also pause for approval, and you can write the
idempotency yourself. [What the comparison does and does not show](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/why.md#the-demo).

Many agent frameworks can already pause for approval. What this adds is what happens around the
approval: writes that are not repeated, stricter rules once untrusted text arrives, and one audit
trail across frameworks. [How it compares, and when you do not need
it](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/why.md).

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

A native [npm package](https://github.com/jana-han/LLM_ToolCall/tree/main/typescript#readme) has the
same controls:

```bash
npm install llm-toolcall zod
```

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
| **Data leaks** | Once a session has read sensitive data, tools marked `sends_out` need approval. |
| **Limits** | Caps on calls, time, spend, rate and repeated identical calls, for each user or shared by a tenant, everyone or several tools. |
| **Supply chain** | Tool fingerprints can be pinned, so a changed MCP description is refused. |
| **Multi-step work** | `Saga` undoes finished steps on failure, and resumes after a crash or an approval. |
| **Wrong order** | A tool can require earlier steps, such as looking up the same order before a refund. |
| **Wrong answer** | Results can be checked against a type. `session.actions()` shows what really happened, whatever the agent says. |
| **Wrong tool chosen** | A selection test measures how often your model picks the right tool, without running any. |
| **Evidence** | Hash-chained audit log, OpenTelemetry spans, fault injection and pass^k release gates. |

Every failed control stops the call. If the audit log cannot be written, tools above the lowest
tier do not run.

## Before production

The defaults suit a first try. For real writes, run `llm-toolcall doctor app:gateway`. It exits 1 while
any of the first six below is missing, so you can use it in CI:

- [ ] `store=SqliteStore("state.db")` on one host, or `PostgresStore(url)` on several. The default
      store is in memory, so a restart forgets approvals and finished writes.
- [ ] `audit=JsonlAudit("audit.jsonl", key=...)` or your own sink. The default writes to Python
      logging at INFO, which most setups hide.
- [ ] `digest_key=...`, a stable secret.
- [ ] `check_status` on every write, and pass `ctx.idempotency_key` to the target system.
      [`check_write`](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/guide.md#test-your-own-writes)
      tests that both work.
- [ ] `approver_scopes` on irreversible tools. Without them, anyone in the tenant can approve.
- [ ] `llm-toolcall lock app:gateway` committed, passed as `pins`, and `check` run in CI.
- [ ] [`on_approval=...`](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/guide.md#tell-a-person),
      so that a person hears when a call is waiting.
- [ ] Network egress limits outside the process.

## What it does not do

A permitted call can still be the wrong call, and an allowed channel can still leak data. The
gateway limits what a misled model can do; it does not stop a model being misled. It also cannot
control code that calls your functions or systems directly. See the
[security model](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/security.md).

## Learn more

- [Guide](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/guide.md): tools, policy, approvals, failures, sagas, MCP, evaluation, CLI
- [Security model](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/security.md): what is enforced, and what is left to you
- [Why use it](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/why.md): the demo explained, and a comparison with other tools
- [Failure coverage](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/failures.md): 20 ways tool calls go wrong, and which of them this handles
- [Architecture decisions](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/adr/README.md): why it is a library, why code decides, how approvals and run-once writes work, and what each choice costs
- [Roadmap](https://github.com/jana-han/LLM_ToolCall/blob/main/ROADMAP.md): what comes next, and what is not planned
- [Examples](https://github.com/jana-han/LLM_ToolCall/tree/main/examples): `quickstart.py`, `refund_desk.py`,
  `approval_screen.py` and `release_gate.py` run offline
- [Contributing](https://github.com/jana-han/LLM_ToolCall/blob/main/CONTRIBUTING.md) · [Changelog](https://github.com/jana-han/LLM_ToolCall/blob/main/CHANGELOG.md) · [Apache 2.0 licence](https://github.com/jana-han/LLM_ToolCall/blob/main/LICENSE)
