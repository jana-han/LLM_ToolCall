# What it does about each failure

Tool calling can fail at every stage: choosing a tool, calling it, running it, reading the result and
recovering. This page lists 20 common failures and what the library does about each.

- **Handled**: the gateway deals with it, given the setup named in the row.
- **Partly**: it limits or measures the problem, and the rest is left to you.
- **Not yet**: a gap.

The pattern is that the gateway can enforce what code can check. It cannot know what the user meant.

## Choosing a tool

| Failure | | What happens |
| --- | --- | --- |
| Wrong tool | Partly | The model only sees tools that the user and agent may use, and irreversible ones wait for a person. An allowed wrong read or reversible write runs. The [selection test](guide.md#test-tool-selection) measures how often that happens |
| Ambiguous tools | Partly | The selection test shows which tools get mixed up. `lint` flags short descriptions, but does not compare tools with each other |
| Misread intent | Partly | The selection test covers the requests you give it. Nothing checks intent at run time |
| Tool that does not exist | Handled | Refused, with the nearest real name |

## Calling it

| Failure | | What happens |
| --- | --- | --- |
| Missing or invalid arguments | Handled | Refused before anything runs, with the fields to correct. For a valid but wrong value, add `checks` or a policy rule |
| Missing context | Partly | A missing required argument is refused. A value that the model guessed is not noticed |
| Wrong order | Partly | A `Saga` follows the order in your code. When the model chooses the order, nothing enforces it |
| Dependency not finished | Partly | As above. Writes in one turn run one after another, but a later one still runs when an earlier one failed |
| Unsafe action without confirmation | Handled | Irreversible tools wait for approval of the exact arguments, and reversible writes do after untrusted content |

## Running it

| Failure | | What happens |
| --- | --- | --- |
| Expired token, missing permission | Handled | Scopes are checked on user and agent, and tokens for audience and lifetime, before the tool runs |
| API errors and rate limits | Handled | Your tool raises `TransientError` for errors worth another try, and they are retried with growing waits. It raises `ToolError` for the others |
| Timeouts | Handled | Every call has a time limit. A write is checked with `check_status`, or held as `unknown` |
| Duplicate execution | Handled | Identical writes run once per task. Use a durable store and pass on the idempotency key |
| Endless retries | Handled | Caps on identical calls, all calls, time and spend |

## Reading the result

| Failure | | What happens |
| --- | --- | --- |
| Result in an unexpected format | Not yet | Results are cleaned, cut to size and screened, but not checked against a schema |
| Model misreads the result | Partly | Every result has a plain status, and untrusted data is labelled. The model can still misread it |
| Model reports success after a failure | Partly | Failed, refused and unknown calls are marked as errors for the model, and the audit log has the truth. Nothing compares the final answer with it, so show users the recorded status for actions that matter |

## Recovering

| Failure | | What happens |
| --- | --- | --- |
| Workflow stops halfway | Handled | `Saga` undoes finished steps that have a `compensate` hook, or carries on after a crash. It lists what a person must look at |
| Agent loses track of state | Partly | With a durable store and the same `task_id`, finished writes and approvals are remembered. The conversation is yours to save |
| No alternative after a failure | Partly | The model learns what to fix and whether a retry can help. There is no automatic fallback to another tool |

The gaps are on the [roadmap](../ROADMAP.md).
