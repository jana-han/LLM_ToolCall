# Guide

- [Define a tool](#define-a-tool)
- [Results](#results)
- [Policy](#policy)
- [Approvals](#approvals)
- [Failures and retries](#failures-and-retries)
- [Steps that must come first](#steps-that-must-come-first)
- [Check what comes back](#check-what-comes-back)
- [What really happened](#what-really-happened)
- [Limits](#limits)
- [Delegated tokens](#delegated-tokens)
- [Multi-step work](#multi-step-work)
- [Agent frameworks](#agent-frameworks)
- [MCP](#mcp)
- [Load tools on demand](#load-tools-on-demand)
- [Test and evaluate](#test-and-evaluate)
- [Test your own writes](#test-your-own-writes)
- [Test tool selection](#test-tool-selection)
- [Command line](#command-line)

## Define a tool

Design tools around business tasks rather than existing endpoints. One `schedule_event` beats
separate calls to list and create.

```python
@gateway.tool(
    tier=RiskTier.REVERSIBLE_WRITE,
    owner="support",
    scopes={"tickets:write"},
)
async def create_ticket(
    subject: Annotated[str, Field(max_length=200, description="One-line summary")],
    ctx: ToolContext,
) -> dict[str, str]:
    """Open a support ticket for the current user."""
```

- The schema comes from the type hints. Descriptions come from `Field` or a Google-style `Args:`
  section.
- Validation is strict: `"5"` is not accepted for an `int`, and unknown fields are rejected.
- A `ToolContext` parameter receives the user, agent, idempotency key and token. The model never
  sees it.
- `Annotated[str, Sensitive()]` hides an argument from the audit log. Approvers still see it.
- Functions may be sync or async. Sync ones run in a thread, which Python cannot stop: after a
  timeout the thread runs on, so also set a timeout in your HTTP or database client. A sync write
  that runs out of time is held as `unknown` unless `check_status` finds it applied.

| Tier | Use for | Default |
| --- | --- | --- |
| `READ` | Non-sensitive reads | Runs |
| `SENSITIVE_READ` | Personal or confidential data | Runs, needs scopes |
| `REVERSIBLE_WRITE` | Creating a ticket, drafting an email | Runs, needs scopes |
| `IRREVERSIBLE` | Refunds, deletions, sending externally | Waits for approval, needs scopes |

Other options are the fields of [`Tool`](../src/llm_toolcall/tool.py). Hooks such as `preview` and
`check_status` take `(args, ctx)`; `cost` and `checks` take `(args)`; `compensate` takes
`(args, result)`.

For a tool you only have a JSON Schema for, use `gateway.register(Tool.from_schema(...))`.

## Results

`session.call` returns a `ToolResult` for every expected failure and does not raise.
`result.to_model_text()` is what the model should see.

| Status | Meaning |
| --- | --- |
| `ok` | It ran, or was replayed from an earlier identical write (`replayed`) |
| `error` | It failed and nothing was changed. `fix` says what to do, `retryable` whether to retry |
| `denied` | A control refused it |
| `approval_required` | It waits for a person; see `approval_id` |
| `dry_run` | Policy allows only a preview |
| `unknown` | A write may or may not have happened; a person must check |

## Policy

```python
def no_refunds_at_night(request: PolicyRequest) -> Decision | None:
    if request.tool.name == "refund_order" and is_night():
        return Decision(Control.DENY, "refunds are closed at night")
    return None


Gateway(
    policy=Policy(
        controls={RiskTier.SENSITIVE_READ: Control.APPROVE},
        rules=[no_refunds_at_night],
    )
)
```

The strictest answer wins: `AUTO < APPROVE < DRY_RUN < DENY`. A rule cannot relax a tier, and a rule
that raises denies the call. To relax a tier, change `controls`.

### Keep sensitive data in

A search query or an email can carry data out. Mark every tool that passes its arguments outside your
systems:

```python
@gateway.tool(tier=RiskTier.READ, owner="web", sends_out=True)
async def web_search(query: str) -> list[str]: ...
```

Once a `SENSITIVE_READ` tool has run in the session, such a tool needs approval, so a person sees what
would leave. `Policy(leak_control=Control.DENY)` blocks it instead. The gateway cannot tell which tools
send data out, and data that reaches the session another way does not count: pass
`saw_sensitive=True` for a conversation that already holds some.

## Approvals

```python
result = await session.call("refund_order", {...})  # approval_required
for request in await gateway.pending_approvals(tenant):  # show request.preview and .arguments
    ...
await gateway.approve(result.approval_id, approver)  # or gateway.reject(...)
result = await session.resume(result.approval_id)
```

`approver` is a `Principal` from your own login system. Never let the model, or anything it can
call, reach `approve`. To resume in another process, use a shared store and open the session with the
same user, agent and `task_id`. `resume` never runs a call without its approval.

[`examples/approval_screen.py`](../examples/approval_screen.py) is a small web page for this. Copy it and
connect your own login. Every value on an approval page may come from the model, so escape it.

An approval is used up when execution starts. If the tool then fails, the next attempt needs a new
one.

### Tell a person

`on_approval` runs once when a call starts waiting, so nobody has to poll. Post to Slack, send an email
or call a webhook:

```python
async def tell_support(request):  # an Approval
    text = f"{request.tool} is waiting for you: https://admin.example.com/approvals/{request.id}"
    async with httpx.AsyncClient(timeout=5) as client:
        (await client.post(SLACK_WEBHOOK_URL, json={"text": text})).raise_for_status()


gateway = Gateway(..., on_approval=tell_support)
```

- Send a link, not the details. `request.arguments` holds the real values, personal data included, and
  the model chose them.
- The link should open a page where the person logs in and then decides. Opening it must not approve
  anything, because chat apps and mail scanners open links by themselves.
- A message can get lost. If the hook fails or takes over 10 seconds, that is logged, the call still
  waits, and the hook is not run again for it. Keep a page that lists `pending_approvals`.
- The agent waits for the hook, so keep it quick.

In TypeScript it is `onApproval`, and failures go to `onError`.

## Failures and retries

What your function raises tells the gateway what happened:

| Raise | Meaning | A write is then |
| --- | --- | --- |
| `TransientError` | Nothing applied, try again | Retried with the same key |
| `ToolError` | Nothing applied, tell the model why | Free to be called again |
| `OutcomeUnknown`, a timeout, or anything else | It may have been applied | Checked with `check_status` |

`check_status` asks the target system, normally by idempotency key. It returns `Applied(result)`,
`NotApplied`, or `None` when it cannot tell:

```python
async def refund_status(args, ctx):
    refund = await payments.find(ctx.idempotency_key)
    return Applied(refund) if refund else NotApplied
```

Without an answer the call is held as `unknown` until someone settles it with
`gateway.resolve_unknown(result.idempotency_key, applied=..., operator=...)`.

A request can still be in flight when you check it. Passing the key to the target system closes that
gap, because the late request and any new one then count as the same write.

Identical writes run once per task. For a tool that should repeat, such as adding a log line, set
`repeatable=True`; each provider call ID then counts as a new write.

## Steps that must come first

A model can call tools in the wrong order, or act on an order number it made up. `requires` names what
must have succeeded earlier in the session:

```python
@gateway.tool(..., requires=[Requires("get_order", same={"order_id"})])
async def refund_order(order_id: str, amount_pence: int) -> Refund: ...
```

`same` means that both calls had the same value, so looking up one order does not allow a refund on
another. Without it, a name is enough: `requires=["log_in"]`.

- A call that comes too early gets `step_required`, which tells the model what to call first. No
  approval is asked for.
- Calls in one turn count, if the earlier step is listed first and the later one is a write.
- The session object remembers the steps. After a restart the model has to repeat them, but `resume` on
  an approved call does not check again.
- This checks that the step succeeded, not what it returned. Check facts, such as who owns the order,
  inside the tool.

## Check what comes back

An API can change its answer without telling you. Give the type you expect as `output`: a Pydantic
model, a `TypedDict` or a type such as `list[str]`. In TypeScript, give a Zod schema.

```python
@gateway.tool(..., output=Order)
async def get_order(order_id: str) -> dict: ...
```

| Unexpected result of | What the model gets |
| --- | --- |
| A read | `unexpected_output`, without the data |
| A write | `ok` with a warning, because the change was made. The data stays, as an undo step may need it |

The log names the fields that differ, and not their values. In Python the check is strict: `"5"` is not
an `int`. Fields that the type does not mention are allowed unless it forbids them.

## What really happened

An agent can say "I have refunded you" when the refund failed or still waits. `session.actions()` lists
every write it asked for with its latest outcome, so your application can tell the user the truth:

```python
for action in session.actions():
    if not action.ok:
        show(f"{action.tool}: {action.result.status.value}. {action.result.message}")
```

You can also send that list to the model before it answers, and ask it to correct itself. If a reply
speaks of a refund and the list has none, no valid call for it was made.

The list belongs to one `Session` object. For the lasting record, use the audit log.

## Limits

```python
gateway.session(user, agent, budget=Budget(max_calls=30, max_seconds=600, max_spend=100))

@gateway.tool(..., rate_limit=RateLimit(10, per_seconds=60),
              cost=lambda a: a["amount"], max_cost_per_call=50, spend_limit=SpendLimit(500))
```

Budgets belong to one `Session` object. Rate and spend limits live in the store, and count each user
of a tool separately unless you say otherwise. By default a session stops after 50 calls, 15 minutes,
or 3 identical calls. After 3 invalid calls in a row to one tool (`max_invalid_calls`), the model is told
to stop and say what is missing. A valid call always gets through.

### Shared limits

A provider that allows 100 calls a minute does not care which user made them. `per` says who shares a
limit, and tools that name the same `group` share one count:

```python
STRIPE = RateLimit(100, per_seconds=60, per="everyone", group="stripe")

@gateway.tool(..., rate_limit=[RateLimit(10, per_seconds=60), STRIPE])  # 10 per user, 100 in all
async def refund_order(...): ...

@gateway.tool(..., rate_limit=STRIPE)
async def find_payment(...): ...
```

| `per` | One count for |
| --- | --- |
| `"user"` (default) | Each user in a tenant |
| `"agent"` | Each agent in a tenant, whoever it acts for |
| `"tenant"` | Each tenant |
| `"everyone"` | All tenants together |

- `SpendLimit` takes the same two options, so a tenant can have a daily total for all refunds.
- When you give several limits, all must have room. A call refused by one uses up none of the others.
- Several hosts share counts only through a shared store, such as `PostgresStore`. Python and
  TypeScript services then share them too.
- The gateway counts calls, not attempts: a call with 2 retries can reach the provider 3 times. Set
  the limit below the provider's own, or set `retries=0`.
- One busy user can use up a shared limit. Keep a limit per user beside it.
- Changing `per`, `group` or `per_seconds` starts a new count.

## Shared state

Idempotency records, approvals and limits live in the store.

| Store | Use for |
| --- | --- |
| `SqliteStore()` | Tests. In memory, lost on restart |
| `SqliteStore("state.db")` | One host, any number of processes |
| `PostgresStore(url)` | Several hosts |

```python
# pip install "llm-toolcall[postgres]" "psycopg[binary]"
from llm_toolcall.postgres import PostgresStore

gateway = Gateway(store=PostgresStore("postgresql://app@db/agents"), digest_key=KEY)
```

It creates three `llm_toolcall_` tables. If the role may not do that, run `llm_toolcall.store.SCHEMA`
in your migrations and pass `create_tables=False`. Every operation is a short transaction under an
advisory lock, so a pooler in transaction mode is fine. Use the same `digest_key` on every host.

Finished writes are kept for as long as you keep them: deleting rows from `llm_toolcall_writes` lets
those writes run again if their task is resumed.

## Delegated tokens

Set `audience` on a tool and give the gateway a `token_provider` that exchanges the user's identity
for a token. The gateway refuses tokens for another audience or that live longer than 15 minutes
(`Policy.max_token_ttl_s`). The tool reads `ctx.token.value`.

## Multi-step work

```python
async with Saga(gateway.session(user, agent, task_id="trip-42")) as saga:
    hotel = await saga.call("book_hotel", {"city": "Oslo"})
    await saga.call("book_flight", {"city": "Oslo"})
```

- If a step fails, finished writes are undone in reverse using each tool's `compensate` hook.
  `SagaFailed.unresolved` lists what a person still needs to look at.
- If a step needs approval, `SagaPaused` is raised and nothing is undone. Approve it, then run the
  same code with the same `task_id`; finished steps are replayed.
- After a crash, do the same. This needs a durable store.
- After a failure that was undone, start again with a **new** `task_id`.

## Agent frameworks

`session.functions()` returns your tools as plain async functions, with your names, parameters and
docstrings. Each call goes through the gateway and returns the text for the model. Give names to pick
some: `session.functions("get_order", "refund_order")`.

- When a call waits for approval, the model is told so and the run goes on. Afterwards look at
  `gateway.pending_approvals(tenant)`, decide, and call `session.resume(id)`.
- Use one session per job, with the job's ID as `task_id`, so a second delivery repeats nothing.
- Run the agent with its async method, such as `ainvoke` in LangChain.
- In TypeScript, `aiSdkTools(session)` from `llm-toolcall/adapters` does this for the Vercel AI SDK.
- Tools from MCP or a raw JSON Schema have no typed Python function. Use `tool.definition()` and
  `session.call` for those.

## MCP

Put a third-party server behind the gateway. Only listed tools are imported, and you set the risk
tier, since the server's own annotations are not trusted:

```python
from mcp import Client
from llm_toolcall.mcp import MCPToolPolicy, import_mcp_tools

async with Client("https://mcp.example.com/mcp") as client:
    await import_mcp_tools(
        client,
        gateway,
        server="tracker",
        owner="it",
        allow={
            "read_issue": MCPToolPolicy(RiskTier.READ),
            "close_issue": MCPToolPolicy(RiskTier.REVERSIBLE_WRITE, {"issues:write"}),
        },
    )
```

Their output counts as untrusted, so later writes in that session need approval.

To use governed tools from a language other than Python or TypeScript, serve them over MCP. See
[`examples/mcp_server.py`](../examples/mcp_server.py).

## Load tools on demand

Definitions use up context. `llm-toolcall inspect` estimates how much. Above roughly 10,000 tokens,
offer fewer tools: `session.search_tools("refund an order")` finds permitted tools by keyword, and
`anthropic_tools(tools, defer={...})` marks tools for Anthropic's own tool search.

## Test and evaluate

One successful run does not show reliability. Run each scenario several times from a fresh state and
judge what changed in the system:

```python
from llm_toolcall.testing import Fault, FaultPlan, ReleaseGate, Scenario, Trial, evaluate

gateway = Gateway(middleware=FaultPlan({"create_ticket": [Fault.TIMEOUT_AFTER]}))
report = await evaluate([Scenario("late delivery", run)], k=8)
problems = report.problems(ReleaseGate(min_pass_k=0.9))
```

`pass_k` is the share of scenarios that passed all `k` trials. Forbidden actions, successful
injections and duplicate writes always fail the gate. Re-run it when the model, prompt, tools or
policy change. See [`examples/release_gate.py`](../examples/release_gate.py).

## Test your own writes

The gateway repeats a write safely only if your tool passes on the idempotency key and `check_status`
answers correctly. `check_write` tests both on your real function, against a **test system**:

```python
from llm_toolcall.testing import check_write

problems = await check_write(
    gateway,
    "refund_order",
    {"order_id": "A-1", "amount_pence": 100},
    count=lambda: len(sandbox.refunds),
)
assert problems == []
```

It makes the change, sends the same key again as a crashed worker would, loses a reply and loses a
request. After each it counts what really changed, and says what to fix:

```text
Same key sent twice: applied 2 times. Pass ctx.idempotency_key to the target system.
Lost reply: check_status did not find a change that was made, so a retry could make it again.
```

- It makes the change three times or more, and skips approvals, policy rules and `requires`. Your
  gateway, store and audit log are not touched.
- `count` must read the target system. If the same change cannot be made more than once, restore the
  system with `reset`.
- If the target system cannot recognise a repeated key, pass `deduplicates=False`. Then everything
  depends on `check_status`.
- It is meant for writes that add something, such as a payment or an email. Setting the same value
  twice does no harm.

In TypeScript: `checkWrite(gateway, name, args, { count })` from `llm-toolcall/testing`.

## Test tool selection

The gateway refuses a call that is not allowed. It cannot tell that an allowed call was the wrong
one. This test measures how often your model chooses the right tool. It runs no tools:

```python
from llm_toolcall.adapters import anthropic_calls, anthropic_tools
from llm_toolcall.testing import SelectionCase, evaluate_selection

cases = [
    SelectionCase("What did order A-100 cost?", "get_order", {"order_id": "A-100"}),
    SelectionCase("Refund £25 on A-100", {"refund_order", "get_order"}, {"amount_pence": 2_500}),
    SelectionCase("Thanks, that is all!", None),  # no tool should be called
]


async def choose(request, tools):  # use your real model and system prompt
    response = await client.messages.create(
        tools=anthropic_tools(tools), messages=[{"role": "user", "content": request}], ...
    )
    return anthropic_calls(response)


report = await evaluate_selection(cases, choose, session.tools(), k=5)
print(report.summary())
problems = report.problems(min_accuracy=0.95)
```

The summary shows what the model did instead, such as `2x called create_ticket, expected
refund_order`.

- Only the model's first turn is judged. If looking something up first is fine, list both tools.
- Every call in that turn must be acceptable and have valid arguments. List only the argument values
  that matter, and leave out free text.
- Choosing a write that the case does not accept always fails the gate, whatever the accuracy.
- For OpenAI, use `openai_responses_calls` or `openai_chat_calls`.

Cases taken from real requests, above all from past mistakes, tell you most. When a case fails, look
at the descriptions of the two tools first. Re-run it when the model, prompt or tools change. See
[`examples/selection_test.py`](../examples/selection_test.py).

## Command line

```bash
llm-toolcall inspect app.tools:gateway       # tools, tiers, owners, context cost
llm-toolcall doctor app.tools:gateway        # exit 1 if the setup is not ready for production
llm-toolcall lint app.tools:gateway          # advice on tool design
llm-toolcall lock app.tools:gateway          # write tools.lock.json
llm-toolcall check app.tools:gateway         # exit 1 if a tool changed
llm-toolcall serve app.tools:session         # serve over MCP stdio
llm-toolcall verify-audit audit.jsonl --key-env AUDIT_KEY
```

These commands import your module, so run them only on code you trust.
