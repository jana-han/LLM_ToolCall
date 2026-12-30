# 0003. An approval is bound to the exact call and used once

**Status:** Accepted

## Context

A person approves "refund £20 for order 1234". If the approval is tied only to the tool name or the
task, the model can change the amount after approval, or reuse one approval for a second refund.
If it never expires, a forgotten approval can be picked up days later.

## Decision

- When a call needs approval, the gateway computes a binding: a keyed digest of the tenant, user,
  agent, task, the tool's fingerprint and the canonical form of the validated arguments.
- The approval is stored with that binding and an expiry (`approval_ttl_s`, one hour by default).
- When execution starts, the store marks the approval as used in one update that also checks the
  binding, the status and the expiry. If any of them don't match, the call is refused with
  `approval_expired`.
- The tool's fingerprint covers its description, schema, tier, scopes, audience and egress, so an
  approval does not carry over to a tool that has changed since.
- Optionally, `require_second_person` makes someone other than the requesting user approve.

## Consequences

- Changing one argument, the user, the agent or the tool after approval invalidates the approval.
- An approval can't be used twice, even by two hosts at the same moment, because using it is a single
  conditional update in the shared store.
- Approvers can't edit arguments. Letting them would mean binding to the new arguments and recording
  both versions; it is under consideration in the [roadmap](../../ROADMAP.md).
- The approver's identity is yours to authenticate. The gateway records who approved, not whether
  they are who they say.
