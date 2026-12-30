# Security model

The gateway assumes the model can be steered by anything it reads. It limits what a steered model
can do.

## Trusted and untrusted

| Trusted | Untrusted |
| --- | --- |
| Your application code and tool functions | Everything the model produces, including tool names and arguments |
| `Principal` and `Agent`, which you build | Output and error text of tools marked `untrusted_output` |
| The store, audit sink and token provider | MCP servers: descriptions, schemas, annotations and results |

## What is enforced

| Threat | Control |
| --- | --- |
| Model calls something it should not | Scopes on both user and agent, default controls per tier, kill switch |
| Arguments change after approval | Approval bound to a digest of the exact arguments, user, agent, task and tool fingerprint |
| Approval reused | Used up atomically when execution starts, and expires |
| Write repeated after a timeout or crash | Gateway-made key, a lease, and a status check before any repeat |
| Injected instructions trigger a write | Session is marked tainted, and reversible writes then need approval |
| Sensitive data sent out by an allowed tool | Tools marked `sends_out` need approval once the session has read sensitive data |
| A tool or MCP server changes quietly | Fingerprint pins over description, schema, tier, scopes, audience and egress |
| Runaway loops and spend | Budgets, rate and spend limits, identical-call cap |
| Stolen or over-broad tokens | Audience and lifetime checks; token values are hidden from `repr` |
| Secrets in logs or model context | Known secret formats redacted, `Sensitive` arguments hidden, exception text withheld |
| Edited audit log | HMAC chain, checked with `verify-audit` |

## What is left to you

- **Direct calls.** Decorated functions remain ordinary functions. Calling one directly, or giving
  the agent a shell, bypasses everything here.
- **Same-process code.** Neither Python nor Node.js isolates code inside a process. Run model-written code in a
  sandbox that can reach your systems only through the gateway.
- **Network egress.** `ctx.check_egress(url)` helps honest tool code and does not cover redirects or
  DNS. Enforce destinations on the network as well.
- **Taint tracking.** The flags live on the `Session` object. When you continue a conversation in a
  new session, pass `tainted=True` if it already holds untrusted content, and `saw_sensitive=True` if
  it holds sensitive data.
- **Injection detection.** The patterns catch crude attempts only. Rely on scopes and approvals.
- **Reads can leak.** After a sensitive read, tools with `sends_out` need approval. A tool you did not
  mark, or an approver who does not look closely, can still let data out. Give agents that read
  untrusted content few scopes.
- **Approver identity and fatigue.** Authenticate approvers yourself, and keep approval for actions
  that matter.
- **Data at rest.** The store holds arguments, including sensitive ones, and results. `SqliteStore`
  creates its file readable only by its owner and does not encrypt it. For `PostgresStore`, give the
  tables to the gateway's role alone: whoever can write to them can approve calls.
- **Audit completeness.** Removing the newest lines of a file cannot be detected. Ship events
  elsewhere as well.

Why each control works the way it does, and what it costs, is in the
[architecture decisions](adr/README.md).
