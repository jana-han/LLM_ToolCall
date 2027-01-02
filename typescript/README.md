# llm-toolcall

**Let the model propose a tool call. Let ordinary code decide whether it runs.**

One controlled path between your agent and your systems: permissions, validation, approvals, safe
retries, limits and audit in code instead of in prompts. It works with any model or framework. There
is a [Python version](https://github.com/jana-han/LLM_ToolCall#readme) with the same controls.

## Install

```bash
npm install llm-toolcall zod
```

ES modules only, Node.js 22.13 or later.

## Quick start

```ts
import { Gateway, RiskTier } from "llm-toolcall";
import { z } from "zod";

const gateway = new Gateway();

gateway.tool({
  name: "refund_order",
  description: "Refund an order to the customer.",
  tier: RiskTier.IRREVERSIBLE,
  owner: "payments",
  scopes: ["refunds:write"],
  input: z.object({ orderId: z.string(), amountPence: z.int().positive() }),
  run: async ({ orderId, amountPence }, ctx) => {
    // Pass ctx.idempotencyKey to your payment provider, and ctx.signal to fetch.
    return `Refunded ${amountPence} on ${orderId}`;
  },
});

const session = gateway.session({
  principal: { id: "sam", scopes: ["refunds:write"] }, // the signed-in user, from your auth
  agent: { id: "support-bot", scopes: ["refunds:write"] }, // what this agent may do
});

const refund = await session.call("refund_order", { orderId: "A-1", amountPence: 500 });
console.log(refund.status); // "approval_required": nothing has run

await gateway.approve(refund.approvalId!, { id: "alex" });
console.log((await session.resume(refund.approvalId!)).data); // runs those exact arguments
```

## Connect a model

```ts
import { anthropicTools, runAnthropic } from "llm-toolcall/adapters";

const tools = anthropicTools(session.tools()); // only what this user and agent may use
const turn = await runAnthropic(session, response);
if (turn) messages.push(...turn.messages); // after pushing the assistant message
```

`openaiResponsesTools` and `runOpenAIResponses`, and `openaiChatTools` and `runOpenAIChat`, work the
same way. For the Vercel AI SDK, version 6 or later, let it run the loop:

```ts
import { aiSdkTools } from "llm-toolcall/adapters";

await generateText({ model, tools: aiSdkTools(session), stopWhen: isStepCount(20), prompt });
```

For anything else use `tool.definition()` and `session.call(name, args)`.

## Entry points

| Import | Holds | Also install |
| --- | --- | --- |
| `llm-toolcall` | `Gateway`, `RiskTier`, `runSaga`, `JsonlAudit`, `MemoryStore` | |
| `llm-toolcall/adapters` | Anthropic, OpenAI and Vercel AI SDK formats | |
| `llm-toolcall/sqlite` | `SqliteStore`, for one host | |
| `llm-toolcall/postgres` | `PostgresStore`, for several hosts | `pg` |
| `llm-toolcall/schema` | `defineRawTool`, for a raw JSON Schema | `ajv` |
| `llm-toolcall/mcp` | `importMcpTools`, `createMcpServer`, `serveStdio` | `ajv`, `@modelcontextprotocol/server`, and `/client` to import |
| `llm-toolcall/testing` | `checkWrite`, `faultPlan`, `evaluate`, `evaluateSelection` | |

## Tell the gateway what happened

| Your function | Meaning | A write is then |
| --- | --- | --- |
| Throws `TransientError` | Nothing applied, try again | Retried with the same key |
| Throws `ToolError` | Nothing applied, tell the model why | Free to be called again |
| Throws anything else, or times out | It may have been applied | Checked with `checkStatus` |

`checkStatus` asks the target system, normally by `ctx.idempotencyKey`, and returns
`applied(result)`, `NOT_APPLIED`, or `undefined` when it cannot tell. Without an answer the write is
held as `unknown` until someone calls `gateway.resolveUnknown`.

JavaScript cannot stop a running function. Pass `ctx.signal` to your client: a write that ignores it
and runs past `timeoutMs` is held as `unknown`, unless `checkStatus` finds it applied.

## Before production

The defaults suit a first try. For real writes, change these. `doctor(gateway)` returns what is still
missing, so a test can check that it is empty:

- `store: new SqliteStore("state.db")`, or `await PostgresStore.create(new pg.Pool(...))` on several
  hosts. The default is in memory, so a restart forgets approvals and finished writes.
- `audit: new JsonlAudit("audit.jsonl", { key })` or your own sink. The default writes to stderr.
- `digestKey`, a stable secret shared by every host.
- `checkStatus` on every write, and `approverScopes` on irreversible tools. Without them, anyone in
  the tenant can approve.
- `onApproval`, called once for each new request, to tell a person that a call is waiting.
- `checkWrite` from `llm-toolcall/testing` in your tests, to see that `checkStatus` works.
- `pins`: commit the output of `gateway.registry.lock()` and pass it back.
- Network egress limits outside the process.

## Differences from the Python version

- Times are in milliseconds, and `tracer` takes an OpenTelemetry tracer:
  `trace.getTracer("my-app")`.
- There is no command line or tool linter. For agent frameworks there is `aiSdkTools`, and
  Python has `session.functions()`.
- JavaScript numbers decide two edge cases: an integer above 2^53 is refused, and `1.0` counts as `1`.
  Python accepts the first and refuses the second.
- Both can share one PostgreSQL database, with one approval screen for both. Run each task from start
  to finish in one language, because the keys of the same call differ.

The [guide](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/guide.md) explains the concepts
with Python examples, and the
[security model](https://github.com/jana-han/LLM_ToolCall/blob/main/docs/security.md) says what is
left to you. The [examples](https://github.com/jana-han/LLM_ToolCall/tree/main/typescript/examples)
include an offline quick start, an agent loop, a tool selection test and an MCP server.

Apache 2.0
