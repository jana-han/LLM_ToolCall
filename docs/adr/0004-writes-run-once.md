# 0004. Writes run once: a gateway-made key, a lease and a status check

**Status:** Accepted

## Context

Agents retry. Frameworks retry. Networks drop replies after the work is done. A refund call that
times out may or may not have refunded, and the obvious fix, "retry on timeout", is how one £20
refund becomes three. Asking the model to pass an idempotency key doesn't help: the model makes up a
new one on each attempt.

## Decision

For every write (`REVERSIBLE_WRITE` and `IRREVERSIBLE`):

- **The gateway makes the idempotency key**, a keyed digest of the tenant, user, agent, task, tool and
  canonical arguments. The same call in the same task gets the same key, whatever the model sends.
  Tools marked `repeatable` add the call id, so a deliberate second identical write is possible.
- **A lease on the key** is claimed in the store before approval and execution. A second attempt
  while the first holds the lease is refused as in progress. A key that already succeeded returns the
  stored result without running the tool again.
- **A failure that might have had effects is held, not released.** If the tool times out or raises
  an unexpected error after it may have started, the key is marked unknown. The next attempt first
  calls the tool's `check_status`, if it has one, to find out what happened. Only a tool error that
  says nothing was applied releases the key.
- **Tools receive `ctx.idempotency_key`** to pass to the provider, so the provider can deduplicate
  too.

## Consequences

- A crash, a timeout or a framework retry can't turn one write into two, as long as the tool passes
  the key on or provides `check_status`.
- A write whose outcome is unknown and that has no `check_status` stays blocked until someone looks.
  That is deliberate: stopping is cheaper than paying twice.
- The same call made from Python and from TypeScript gets different keys, so a task must run from
  start to finish in one language ([0008](0008-two-native-implementations.md)).
- Python can't stop a thread, so a synchronous tool that runs out of time keeps running in the
  background. The gateway treats its outcome as unknown.
