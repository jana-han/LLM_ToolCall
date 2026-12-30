# 0007. An append-only audit log chained by HMAC

**Status:** Accepted

## Context

After an incident, someone asks what the agent did, who approved it and what came back. A plain log
file answers that only if nobody has edited it. A full tamper-proof ledger needs infrastructure most
teams don't have on day one.

## Decision

- `JsonlAudit` writes one JSON line per event, creates the file readable only by its owner and
  syncs each line to disk. Each line holds the event and the seal of the line before it, and is
  sealed over both: with an HMAC when you supply a key, or a plain SHA-256 hash when you don't.
- `verify-audit` walks the file and reports the first line where the chain breaks.
- Events record the call, the user, agent and task, the decision and its reason, the approval and
  approver, the idempotency key and the outcome. Arguments marked
  `Sensitive` and known secret formats are redacted before they are written.
- `AuditSink` is a small interface, so events can also go to your own system.

## Consequences

- With a key, editing, inserting or deleting a line in the middle is detected by anyone who holds
  the key. Without one, the chain catches accidental damage but not someone who recomputes the
  hashes, so production use needs a key.
- Removing the newest lines can't be detected from the file alone. [security.md](../security.md) says
  to ship events to separate storage as well.
- The key must be kept apart from the log. Anyone who has both can rewrite the whole chain.
