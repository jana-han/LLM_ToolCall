# Roadmap

The order is a plan, not a promise, and there are no dates. If you need something here, or something
that is missing, [open an issue](https://github.com/jana-han/LLM_ToolCall/issues) that describes your
use case. Real use decides what moves up.

## Now: make it easy to adopt

- **Adapters for agent frameworks**, starting with LangChain and the OpenAI Agents SDK. Today the
  adapters cover the raw Anthropic and OpenAI APIs, so framework users have to connect tools
  themselves.
- **An example approval screen.** A small web page that lists waiting calls and approves or rejects
  them. Today you build this from `pending_approvals`, `approve` and `reject`.
- **Live-model results.** Run the tool selection test and the refund demo against real models, often
  enough to publish pass^k. So far they have only run against scripted ones.
- **The refund demo in TypeScript.**

## Next: easier to run in production

- **Remember untrusted content per task.** The flag lives on the `Session` object, so you must pass
  `tainted=True` when you continue a conversation in a new session. The store should hold it.
- **Approval notifications.** A hook when a call starts waiting, for Slack, email or a webhook.
- **Clean-up of old records.** Finished writes are kept until you delete them yourself.
- **Encryption of stored arguments and results**, with a key you supply.
- **Command line and tool linter for TypeScript.** Only Python has them.

## Later: 1.0

- A stable API, store schema and audit format, with a written upgrade policy.
- Published measurements of the time the gateway adds to a call.
- An outside security review.

## Under consideration

- Letting an approver change arguments. The approval would have to bind to the new arguments and
  record both versions.
- Approval by two people for the highest-risk calls.
- More stores, if someone needs one.

## Not planned

- **An agent framework or model loop.** The gateway should work with the one you have.
- **A prompt-injection classifier.** The gateway limits what a misled model can do. Detection can
  sit in front of it.
- **A code sandbox.** Use one that can reach your systems only through the gateway.
- **A hosted service.**
