# Changelog

## Python 0.5.0 and TypeScript 0.4.0

- `on_approval` / `onApproval` runs once when a call starts waiting for approval, so that your code can
  tell a person.

## Python 0.4.0 and TypeScript 0.3.0

- `check_write` / `checkWrite` tests that a write of yours survives a lost request, a lost reply and a
  crash, and says what to fix.
- TypeScript: `aiSdkTools(session)` gives your tools to the Vercel AI SDK, version 6 or later.
- New example: the refund job with a real model, alone and through the gateway.

## Python 0.3.0 and TypeScript 0.2.0

- **Security fix.** `resume` could run a reversible write that nobody had approved, or that a person had
  rejected. It happened when approval was needed only because the session had read untrusted content,
  and `resume` was called on a new session without `tainted=True`. Affects Python 0.1.0 and 0.2.0 and
  TypeScript 0.1.0. Irreversible tools were not affected, unless a policy relaxed them. If you cannot
  update yet, pass `tainted=True` to every session that you resume in.
- `session.functions()` (Python) gives your tools to PydanticAI, LangChain, LangGraph or the OpenAI
  Agents SDK as plain functions.
- `sends_out` marks a tool that passes data outside. It needs approval once the session has read
  sensitive data.
- `llm-toolcall doctor` and `doctor(gateway)` report what is not ready for production.
- `max_invalid_calls` tells the model to stop after three invalid calls in a row to one tool.
- Rate and spend limits can be shared by an agent, a tenant or everyone with
  `per`, and by several tools with `group`. A tool can have several limits. Existing limits work as
  before and keep what was already used.
- `evaluate_selection` / `evaluateSelection` measures how often your model
  chooses the right tool, without running any.
- `anthropic_calls` / `anthropicCalls`, and the same for both OpenAI APIs, read
  the calls from a response without running them.
- `requires` names tools that must have succeeded earlier in the session, with the same arguments if you
  wish.
- `output` checks a result against a type or Zod schema.
- `session.actions()` lists every write asked for and what became of it.
- `lint` (Python) warns about tools that look alike and about steps that can never succeed.
- A call refused for repetition or missing scopes now has its idempotency key in the result and audit
  log.
- New example: the refund job run by PydanticAI and LangChain, with and without the gateway.
- New example: a web page where a person approves or rejects waiting calls.

## Python 0.2.0

- `PostgresStore` shares state between several hosts. Install the `postgres` extra.
- A sync write that runs past its timeout is held as `unknown` unless `check_status` finds it
  applied. Before, `NotApplied` freed it for another try while its thread could still apply it.
- Store tables now start with `llm_toolcall_`. `SqliteStore` moves the state of a 0.1.0 file when it
  opens it, so stop every 0.1.0 process that uses the file first.

## TypeScript 0.1.0

- First version, with the same controls as the Python package. It can share a PostgreSQL database
  with Python 0.2.0.

## Python 0.1.0

First version: gateway with risk tiers, delegated identity, bound approvals, idempotent writes,
limits, output screening, audit and tracing; adapters for Anthropic, OpenAI and MCP; sagas; fault
injection and evaluation; command line.
