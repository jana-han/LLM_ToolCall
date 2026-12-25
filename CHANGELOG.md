# Changelog

## Python 0.3.0 and TypeScript 0.2.0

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
