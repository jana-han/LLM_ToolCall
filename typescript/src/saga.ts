import type { Session } from "./gateway.ts";
import type { Tool } from "./tool.ts";
import { isWrite, type Json, type ToolResult } from "./types.ts";

/** A step needs approval. Nothing was undone; approve it, then run the workflow again. */
export class SagaPaused extends Error {
  override readonly name = "SagaPaused";
  readonly result: ToolResult;
  constructor(result: ToolResult) {
    super(`${result.tool} needs approval ${result.approvalId}`);
    this.result = result;
  }
}

/** A step failed. `unresolved` lists what a person still has to look at. */
export class SagaFailed extends Error {
  override readonly name = "SagaFailed";
  readonly failed: ToolResult;
  compensated: string[] = [];
  unresolved: string[] = [];
  constructor(failed: ToolResult) {
    super(`${failed.tool} failed: ${failed.code}`);
    this.failed = failed;
  }
}

/** Run one step and return its data. Throws SagaPaused or SagaFailed otherwise. */
export type Step = (name: string, args?: unknown) => Promise<any>;

/**
 * Run several steps, undoing finished writes in reverse if the workflow throws.
 *
 * State lives in the gateway's store, keyed by the session's `taskId`. After a crash or an approval,
 * run the same code again with the same `taskId`: finished steps are replayed from their records.
 * After a compensated failure, use a new `taskId`.
 *
 * Compensations are tool calls like any other, so they need their own scopes and may need approval.
 * Those that do not succeed are reported in `unresolved`.
 */
export async function runSaga<T>(
  session: Session,
  workflow: (step: Step) => Promise<T>,
): Promise<T> {
  const done: { tool: Tool; args: any; data: Json | undefined }[] = [];
  const compensated: string[] = [];
  const unresolved: string[] = [];

  const step: Step = async (name, args = {}) => {
    const result = await session.call(name, args);
    if (result.status === "approval_required") throw new SagaPaused(result);
    if (!result.ok) {
      if (result.status === "unknown") {
        unresolved.push(`${name}: outcome unknown (${result.idempotencyKey})`);
      }
      throw new SagaFailed(result);
    }
    const tool = session.gateway.registry.get(name);
    if (tool && isWrite(tool.tier)) {
      done.push({ tool, args: tool.validate(args).values, data: result.data });
    }
    return result.data;
  };

  try {
    return await workflow(step);
  } catch (error) {
    if (error instanceof SagaPaused) throw error;
    for (const { tool, args, data } of done.reverse()) {
      if (!tool.settings.compensate) {
        unresolved.push(`${tool.name}: has no compensation`);
        continue;
      }
      try {
        const undo = tool.settings.compensate(args, data);
        const result = await session.call(undo.tool, undo.args);
        if (result.ok) compensated.push(tool.name);
        else {
          const detail = result.approvalId ?? result.code;
          unresolved.push(`${tool.name}: ${undo.tool} returned ${result.status} (${detail})`);
        }
      } catch {
        unresolved.push(`${tool.name}: compensation failed`);
      }
    }
    if (error instanceof SagaFailed) Object.assign(error, { compensated, unresolved });
    throw error;
  }
}
