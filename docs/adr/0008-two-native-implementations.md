# 0008. Two native implementations, Python and TypeScript

**Status:** Accepted

## Context

Agents are built in Python (PydanticAI, LangGraph, the OpenAI Agents SDK) and in TypeScript (the
Vercel AI SDK, many MCP servers). A library in one language can reach the other through a sidecar
process or a WebAssembly core, but both bring back the deployment and the process boundary that
[0001](0001-library-not-service.md) avoided, and they make errors and types feel foreign.

## Decision

- Two implementations, each idiomatic in its language: Python depends only on `pydantic`, TypeScript
  only on `zod`.
- They share the same concepts and controls: tiers, scopes, policy, approvals bound to the call,
  idempotency keys and leases, taint, budgets, screening and the audit chain.
- They can share one PostgreSQL database, so one approval screen serves both.
- Differences are listed in the TypeScript [README](../../typescript/README.md#differences-from-the-python-version)
  instead of hidden.

## Consequences

- Users in either language get a native API and native errors.
- Every behaviour has to be built and tested twice, and the two can drift. Each language has its own test
  suite, and both run the same [list of cases](../../conformance/cases.json) for the decisions that
  must match. What is not in that list can still drift.
- Some tools exist only in Python for now: the command line and the tool linter.
- Idempotency keys for the same call differ between the languages, so a task must run from start to
  finish in one of them.
