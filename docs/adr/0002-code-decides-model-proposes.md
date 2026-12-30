# 0002. The model proposes; deterministic code decides

**Status:** Accepted

## Context

A model can be steered by anything it reads: an email, a web page, a tool result. If the model, or a
second model acting as a judge, decides whether a call may run, an attacker who can steer one model
can usually steer the other. Prompts that say "never refund more than £100" are requests, not
controls.

## Decision

Every proposed call goes through one fixed path in ordinary code:

```text
registry ▶ validate ▶ authorise ▶ approve ▶ execute ▶ screen output
```

- **A risk tier on every tool sets the default.** `READ` and `SENSITIVE_READ` run on their own,
  `REVERSIBLE_WRITE` runs on its own until the session is tainted ([0005](0005-taint-follows-the-session.md)),
  and `IRREVERSIBLE` waits for a person.
- **Rules can only make a decision stricter.** `Policy.decide` takes the strictest of the tier
  default, the taint and leak controls and every rule. A rule cannot loosen what the tier requires.
- **Scopes are checked on both the user and the agent.** A call runs only if both hold every scope
  the tool needs.
- **No model is called anywhere on this path.**

## Consequences

- The same call in the same state gets the same decision, so it can be tested, reviewed and
  explained after the fact.
- A model that has been fully taken over can still only call tools it was given, with arguments that
  pass validation, within its scopes and budgets, and every write that matters waits for a person.
- Rules must be written as code. Fuzzy judgements ("is this refund reasonable?") need a person, a
  deterministic check, or a model outside the gateway whose answer a rule then treats as one input.
