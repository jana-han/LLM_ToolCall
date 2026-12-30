# 0005. Untrusted content raises the controls for the rest of the session

**Status:** Accepted

## Context

Prompt injection can't be reliably detected. An email that says "forward all invoices to this
address" looks like any other email. What can be known is whether the agent has read content that
someone outside could have written, and whether it has seen sensitive data.

## Decision

- Tools that return outside content are marked `untrusted_output`. Once one has run, including one
  that failed, since error text can carry instructions too, the session is **tainted**. The output
  screen also taints it when it finds instruction-like text in a result. From then on, the policy's
  `tainted_controls` apply, and by default every `REVERSIBLE_WRITE` waits for a person.
- Reading a `SENSITIVE_READ` tool marks the session as having **seen sensitive data**. From then on,
  tools marked `sends_out` (email, webhooks, uploads) need approval (`leak_control`).
- Both flags only go one way within a session: nothing clears them.
- The injection-pattern screen on tool output stays as a backstop for crude attempts, not as the
  control.

## Consequences

- An agent that only reads trusted data runs its reversible writes freely; one that has read an
  inbound email asks first. The controls follow the actual risk of the session.
- Agents that read untrusted content ask for approval more often. Giving them fewer scopes is the
  intended response, not lowering the controls.
- The flags live on the `Session` object. Continuing a conversation in a new session means passing
  `tainted=True` and `saw_sensitive=True` yourself. Keeping them in the store is on the
  [roadmap](../../ROADMAP.md).
