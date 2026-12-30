# Architecture decisions

Each record explains one decision that shapes LLM ToolCall: the problem, what was chosen, what was
rejected and what it costs. They are short on purpose. The [guide](../guide.md) says how to use each
feature; these say why it works the way it does.

| # | Decision | Status |
| --- | --- | --- |
| [0001](0001-library-not-service.md) | A library in your process, not a hosted gateway | Accepted |
| [0002](0002-code-decides-model-proposes.md) | The model proposes; deterministic code decides | Accepted |
| [0003](0003-approval-bound-to-exact-call.md) | An approval is bound to the exact call and used once | Accepted |
| [0004](0004-writes-run-once.md) | Writes run once: a gateway-made key, a lease and a status check | Accepted |
| [0005](0005-taint-follows-the-session.md) | Untrusted content raises the controls for the rest of the session | Accepted |
| [0006](0006-fail-closed-and-quiet.md) | Fail closed, and tell the model as little as possible about why | Accepted |
| [0007](0007-hash-chained-audit.md) | An append-only audit log chained by HMAC | Accepted |
| [0008](0008-two-native-implementations.md) | Two native implementations, Python and TypeScript | Accepted |

To propose a change to one of these, open an issue that describes the use case it gets in the way
of. A new record replaces an old one rather than editing it, so the history stays readable.
