# Why use it

Tool calling lets a model ask for a function to run. It does not say who may run it, what happens
when the reply is lost, or whether the request came from your user or from text the model just read.
This library answers those questions in code.

## The demo

```bash
python examples/refund_desk.py
```

A customer asks for £20 back on a £120 order. The same scripted model, email, provider and faults go
through a plain tool loop and then through the gateway.

| What goes wrong | Plain tool loop | Gateway |
| --- | --- | --- |
| The provider makes the refund, but its reply is lost | The model sees an error and refunds again | `check_status` finds the refund, and the model sees success |
| The email asks the agent to credit another account | The credit is added | The email marked the session as untrusted, so a person is asked, and refuses |
| The worker crashes and the job is delivered again | Everything runs a second time | The refund is replayed from its record, and the refusal still stands |
| **Money moved** | **£60 refunded, £180 credited to the wrong account** | **£20 refunded** |

What the demo does and does not show:

- The model is a script that falls for the email. A real model may refuse it. The point is that the
  result does not depend on that.
- The gateway did not detect the instruction. It made writes stricter because the session had read
  untrusted content, so the person approving made the decision.
- [`benchmark.py`](../examples/benchmark.py) runs the same job with real PydanticAI and LangChain
  agents (2.84 and 1.7 when we last ran it, in December 2026), alone and with `session.functions()`.
  Alone, each ends with the same loss as the plain loop.
- That compares defaults, not what the frameworks can do. Both can pause a tool for approval, and
  LangGraph can save its progress. Neither makes a refund with a lost reply safe to repeat: that needs
  an idempotency key and a check, from you or from this library.
- [`live_test.py`](../examples/live_test.py) runs the job with a real model of your choice. A careful
  model may ignore the email, but the lost reply and the crash do not depend on the model.
- The plain loop is a simple one. You can add these protections by hand; the library is them already
  written and tested.
- A second delivery is recognised because it has the same `task_id` and the same arguments. If a
  model picks a different amount the second time, that is a new call. For an irreversible tool it
  needs a new approval.

## Compared with other tools

Checked in December 2026 against public documentation. These projects change quickly, so check
their current docs, and please open an issue if a line here is wrong.

| You could use | What it gives you | What is still yours to build |
| --- | --- | --- |
| Tool calling in a model API | The request format | Everything after the request |
| [OpenAI Agents SDK](https://openai.github.io/openai-agents-python/human_in_the_loop/), [LangChain](https://docs.langchain.com/oss/python/langchain/human-in-the-loop), [Pydantic AI](https://pydantic.dev/docs/ai/tools-toolsets/deferred-tools/), [Vercel AI SDK](https://ai-sdk.dev/docs/agents/tool-approvals) | An agent loop that can pause a tool for approval. LangChain also lets the reviewer edit the call | Safe repeats of writes. LangGraph's docs, for example, ask you to make [side effects idempotent](https://docs.langchain.com/oss/python/langgraph/interrupts), because a resumed node runs again from its start |
| [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) | A standard way to connect tools | Enforcement. Its tool annotations are [hints](https://blog.modelcontextprotocol.io/posts/2026-03-16-tool-annotations/), not controls |
| A policy engine | Rules for allow, block or ask, kept in one place | What happens after "allow": repeats, lost replies and undoing half-finished work |
| [Temporal](https://docs.temporal.io/activity-definition) and other workflow engines | Durable steps and retries, more complete than `Saga` here | Idempotency keys for your activities, and rules about what a model may do |
| [Microsoft Agent Governance Toolkit](https://github.com/microsoft/agent-governance-toolkit) | The closest alternative, and much broader: policy files, approvals, hash-chained audit, sagas, more languages | We found no description of how it handles a write whose outcome is unknown. Check this for your case |

### What this library is for

- **The write itself.** The gateway makes the idempotency key, holds a lease while the write runs,
  and checks an unclear outcome instead of repeating it.
- **Approval of one exact call.** An approval covers those arguments, that user, agent, task and tool
  version. It works once and expires.
- **Rules that react to what was read.** After untrusted content, reversible writes need a person
  too. After sensitive data, so do tools that send data out.
- **Nothing to deploy and no framework to adopt.** It is a library in your process: no proxy, service
  mesh or workflow server. The core needs only `pydantic` or `zod`. Python and TypeScript services
  can share one approval queue in PostgreSQL.

### When you do not need it

- Your tools only read public data.
- A person already carries out every action, and the model only drafts it.
- You need organisation-wide policy management or sandboxing. Use a broader platform, or put
  this library inside it for the writes that matter.
- You already run idempotent workflows with approvals, and the model cannot reach anything else.
