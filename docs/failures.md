# What it does about each failure

Tool calling can fail at every stage: choosing a tool, calling it, running it, reading the result and
recovering. This page lists 20 common failures and what the library does about each.

- **Handled**: the gateway deals with it, given the setup named in the row.
- **Partly**: it limits or measures the problem, and the rest is left to you.

The pattern is that the gateway can enforce what code can check. It cannot know what the user meant.

## Choosing a tool

| Failure | | What happens |
| --- | --- | --- |
| Wrong tool | Partly | The model only sees tools that the user and agent may use, and irreversible ones wait for a person. An allowed wrong read or reversible write runs. The [selection test](guide.md#test-tool-selection) measures how often that happens |
| Ambiguous tools | Partly | `lint` (Python) warns about tools that look alike and descriptions that are too short. The selection test shows which ones your model mixes up |
| Misread intent | Partly | The selection test covers the requests you give it. Nothing checks intent at run time |
| Tool that does not exist | Handled | Refused, with the nearest real name |

## Calling it

| Failure | | What happens |
| --- | --- | --- |
| Missing or invalid arguments | Handled | Refused before anything runs, with the fields to correct. After three in a row the model is told to stop and ask. For a valid but wrong value, add `checks` or a policy rule |
| Missing context | Partly | A missing required argument is refused. A guessed value is noticed only if the tool [requires](guide.md#steps-that-must-come-first) an earlier step with the same value |
| Wrong order | Handled | A tool with `requires` is refused until the named steps have succeeded. A `Saga` follows the order in your code |
| Dependency not finished | Handled | As above. A step that failed, or still waits for approval, does not count |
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
| Result in an unexpected format | Handled | With `output` set, an unexpected read is withheld, and an unexpected write is marked. Every result is cleaned, cut to size and screened |
| Model misreads the result | Partly | Every result has a plain status, and untrusted data is labelled. The model can still misread it |
| Model reports success after a failure | Partly | Failed, refused and unknown calls are marked as errors for the model, and [`session.actions()`](guide.md#what-really-happened) lists what became of every write. Comparing it with the final answer is up to your application |

## Recovering

| Failure | | What happens |
| --- | --- | --- |
| Workflow stops halfway | Handled | `Saga` undoes finished steps that have a `compensate` hook, or carries on after a crash. It lists what a person must look at |
| Agent loses track of state | Partly | With a durable store and the same `task_id`, finished writes and approvals are remembered. The conversation is yours to save |
| No alternative after a failure | Partly | The model learns what to fix and whether a retry can help. There is no automatic fallback to another tool |

Many rows need something from you, such as `requires`, `output` or `check_status`. Without them the
gateway cannot know the right order or what a good answer looks like.
