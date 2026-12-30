# 0006. Fail closed, and tell the model as little as possible about why

**Status:** Accepted

## Context

Every step can fail: a policy rule throws, the store is down, a tool raises an exception full of
stack trace and connection strings. A gateway that lets the call through when it can't decide is no
control at all. A gateway that hands the raw exception to the model leaks internals, and sometimes
secrets, into a context that may be logged or sent to a third-party model provider.

## Decision

- **Fail closed.** A rule that raises or returns something that isn't a decision denies the call. A
  missing scope, a failed validation or an exhausted budget refuses it.
- **The model gets a status and a short message, not the exception.** Tools say what the model may
  learn by raising `ToolError` with a message and an optional fix, or `TransientError` to be retried.
  Any other exception becomes a generic failure; its text goes to your logs, not the model.
- **Messages are capped and screened.** Known secret formats are redacted, arguments marked
  `Sensitive` are hidden, and messages are cut to a fixed length.
- **Every outcome, refusals included, leaves an audit record** ([0007](0007-hash-chained-audit.md)).

## Consequences

- An outage or a bug in a rule stops calls instead of letting them through. Availability is traded
  for safety on purpose.
- The model sometimes knows less than it would need to recover on its own. Tool authors fix that by
  raising `ToolError` with a useful message, which is an explicit decision about what to reveal.
- Debugging uses the audit log and your logs, not the model's transcript.
