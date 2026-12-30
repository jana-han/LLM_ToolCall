# 0001. A library in your process, not a hosted gateway

**Status:** Accepted

## Context

Controls on tool calls (permissions, approvals, retries, audit) could live in a separate service that
every agent calls over the network, or in a library that runs inside the agent's own process.

A service gives one place to enforce rules across many teams. It also adds a deployment, a network
hop on every call, an outage that stops every agent, and a second identity system to keep in step
with your own. Most teams adopting agents have one or two agents and want controls this week.

## Decision

LLM ToolCall is a library. `Gateway` runs in the same process as the agent and calls your tool
functions directly. State that must be shared between hosts (idempotency keys, approvals, limits)
goes in a store you provide: SQLite on one machine, PostgreSQL for several.

A hosted service is listed under "Not planned" in the [roadmap](../../ROADMAP.md).

## Consequences

- Nothing to deploy, no extra network hop, and the gateway works with any model or agent framework.
- Code in the same process can call a decorated function directly and skip every control. Neither
  Python nor Node.js isolates code inside a process, so model-written code must run in a sandbox that
  reaches your systems only through the gateway. [security.md](../security.md) says this plainly.
- Rules are shared by sharing code and a store, not by a central admin screen. An organisation that
  needs central enforcement has to build it around the library.
