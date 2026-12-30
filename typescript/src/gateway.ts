import type { z } from "zod";
import { type AuditSink, ConsoleAudit } from "./audit.ts";
import {
  ConfigurationError,
  NotPermitted,
  OutcomeUnknown,
  ToolError,
  TransientError,
} from "./errors.ts";
import { type Budget, Control, type Decision, decide, type Policy } from "./policy.ts";
import { Registry, searchTools } from "./registry.ts";
import { Screener } from "./screening.ts";
import { type Approval, MemoryStore, type Store } from "./store.ts";
import {
  Applied,
  defineTool,
  type LimitScope,
  NotApplied,
  type Tool,
  type ToolOptions,
  type Validated,
  type WriteStatus,
} from "./tool.ts";
import {
  type Agent,
  canonicalJson,
  digest,
  fromUnits,
  isWrite,
  type Json,
  type JsonObject,
  nameOf,
  newId,
  type Principal,
  RiskTier,
  type Token,
  ToolContext,
  ToolResult,
  type ToolResultFields,
  toUnits,
} from "./types.ts";

const BACKOFF_CAP_MS = 8_000;
const HOOK_TIMEOUT_MS = 10_000;
const ABORT_GRACE_MS = 100;
const MESSAGE_CAP = 2_000;
const DEFAULT_BUDGET = {
  maxCalls: 50,
  maxMs: 900_000,
  maxSpend: null,
  maxIdenticalCalls: 3,
  maxInvalidCalls: 3,
};

/** Exchanges the user's identity for a short-lived token bound to one audience. */
export type TokenProvider = (request: {
  principal: Principal;
  agent: Agent;
  audience: string;
  scopes: readonly string[];
}) => Promise<Token>;

export type Invoke = (tool: Tool, args: any, ctx: ToolContext) => Promise<unknown>;
/** Wraps each tool invocation. Used for fault injection. */
export type Middleware = (
  tool: Tool,
  args: any,
  ctx: ToolContext,
  next: Invoke,
) => Promise<unknown>;

/** The part of an OpenTelemetry `Tracer` the gateway uses. */
export interface TracerLike {
  startSpan(
    name: string,
    options: { attributes: Record<string, string> },
  ): {
    setAttributes(attributes: Record<string, string | number>): unknown;
    setStatus(status: { code: number }): unknown;
    end(): void;
  };
}

export interface GatewayOptions {
  policy?: Policy;
  /**
   * Idempotency, approval and usage state. The default is in memory and does **not** survive a
   * restart; use `SqliteStore` or `PostgresStore` for real writes.
   */
  store?: Store;
  /** Where audit events go. If it throws, tools above tier READ do not run. */
  audit?: AuditSink;
  screener?: Screener;
  /** Supplies delegated tokens for tools that set `audience`. */
  tokenProvider?: TokenProvider;
  /** Fingerprints from `registry.lock()`. Unpinned or changed tools are refused. */
  pins?: Readonly<Record<string, string>>;
  /**
   * Secret that keys idempotency digests, so that logged keys do not let anyone test guesses about
   * arguments. Keep it stable across processes sharing a store.
   */
  digestKey?: string | Uint8Array;
  middleware?: Middleware;
  /**
   * Called once with each new approval request, so that you can tell a person. If it fails or takes
   * over 10 seconds, `onError` hears of it and the call still waits.
   */
  onApproval?: (approval: Approval) => unknown;
  /** For example `trace.getTracer("my-app")` from `@opentelemetry/api`. */
  tracer?: TracerLike;
  /** Receives internal failures. Error text can hold arguments, so treat it as sensitive. */
  onError?: (message: string, error: unknown) => void;
  clock?: () => number;
  /** First retry delay. */
  backoffMs?: number;
}

/** A write that was asked for in a session, and what became of it. */
export interface Action {
  tool: string;
  /** Sensitive ones are redacted. */
  arguments: JsonObject;
  /** The change was made only if `result.ok`. */
  result: ToolResult;
}

/** Stops the pipeline with a result for the model. */
class Refusal extends Error {
  readonly fields: Omit<ToolResultFields, "tool" | "callId">;
  constructor(
    status: ToolResultFields["status"],
    code: string,
    message: string,
    extra: { fix?: string; retryable?: boolean; approvalId?: string } = {},
  ) {
    super(code);
    this.fields = { status, code, message, ...extra };
  }
}

class Timeout extends Error {
  /** The function ignored the abort signal, so it may still act. */
  stillRunning = false;
}

/** What the audit record will say about a call. */
interface Trail {
  callId: string;
  tool?: Tool;
  arguments?: JsonObject;
  canonical?: JsonObject;
  decision?: Decision;
  approval?: Approval;
  key?: string;
  attempts: number;
}

interface Lease {
  key: string;
  token: string;
  started: boolean;
  effectsPossible: boolean;
}

/** Owns tools and policy. Create one per application and a {@link Session} per task. */
export class Gateway {
  readonly registry: Registry;
  readonly policy: Policy;
  readonly audit: AuditSink;
  readonly screener: Screener;
  readonly tokenProvider: TokenProvider | undefined;
  readonly digestKey: string | Uint8Array | undefined;
  readonly tracer: TracerLike | undefined;
  readonly onApproval: GatewayOptions["onApproval"];
  readonly onError: (message: string, error: unknown) => void;
  readonly clock: () => number;
  readonly backoffMs: number;
  store: Store;
  middleware: Middleware | undefined;

  constructor(options: GatewayOptions = {}) {
    this.clock = options.clock ?? Date.now;
    this.policy = options.policy ?? {};
    this.store = options.store ?? new MemoryStore({ clock: this.clock });
    this.audit = options.audit ?? new ConsoleAudit();
    this.screener = options.screener ?? new Screener();
    this.registry = new Registry(options.pins);
    this.tokenProvider = options.tokenProvider;
    this.digestKey = options.digestKey;
    this.middleware = options.middleware;
    this.tracer = options.tracer;
    this.onApproval = options.onApproval;
    this.onError =
      options.onError ??
      ((message, error) =>
        console.error(`llm-toolcall: ${message} (${error instanceof Error ? error.name : "?"})`));
    this.backoffMs = options.backoffMs ?? 250;
  }

  /** Define and register a tool. */
  tool<S extends z.ZodObject>(options: ToolOptions<S>): Tool {
    return this.register(defineTool(options));
  }

  register(tool: Tool): Tool {
    if (tool.settings.audience && !this.tokenProvider) {
      throw new ConfigurationError(`${tool.name}: audience is set but there is no tokenProvider`);
    }
    return this.registry.add(tool);
  }

  /**
   * Start or continue a task. Reuse a `taskId` to resume after a crash: finished writes are
   * replayed, not repeated. Pass `tainted: true` when the conversation already holds untrusted
   * content, and `sawSensitive: true` when it already holds sensitive data.
   */
  session(options: {
    principal: Principal;
    agent: Agent;
    taskId?: string;
    budget?: Budget;
    tainted?: boolean;
    sawSensitive?: boolean;
  }): Session {
    return new Session(this, options);
  }

  pendingApprovals(tenant = ""): Promise<Approval[]> {
    return this.store.pendingApprovals(tenant);
  }

  /** Approve one exact call. Then run it with {@link Session.resume}. */
  approve(approvalId: string, approver: Principal, note = ""): Promise<void> {
    return this.#decide(approvalId, approver, true, note);
  }

  reject(approvalId: string, approver: Principal, note = ""): Promise<void> {
    return this.#decide(approvalId, approver, false, note);
  }

  async #decide(id: string, approver: Principal, ok: boolean, note: string): Promise<void> {
    checkScopes(approver.scopes);
    const tenant = approver.tenant ?? "";
    const request = await this.store.getApproval(id);
    if (request?.tenant !== tenant) throw new NotPermitted("No such approval request");
    const tool = this.registry.get(request.tool);
    const needed = tool?.settings.approverScopes ?? [];
    if (!tool || !needed.every((s) => approver.scopes?.includes(s))) {
      throw new NotPermitted("Not allowed to decide this request");
    }
    if (ok && this.policy.requireSecondPerson && approver.id === request.principal) {
      throw new NotPermitted("Someone other than the requester must approve");
    }
    await this.audit.write({
      type: "approval.decision",
      time: this.clock(),
      approval_id: id,
      tool: request.tool,
      approved: ok,
      approver: approver.id,
      tenant,
    });
    if (!(await this.store.decideApproval(id, ok, approver.id, note))) {
      throw new Error("This request was already decided or has expired");
    }
  }

  /**
   * Settle a write whose outcome was unknown, after someone checked the target system. This is an
   * operator action: confirm that `operator` may do it before calling.
   */
  async resolveUnknown(
    idempotencyKey: string,
    outcome: { applied: boolean; operator: Principal; result?: unknown },
  ): Promise<void> {
    await this.audit.write({
      type: "write.resolved",
      time: this.clock(),
      idempotency_key: idempotencyKey,
      applied: outcome.applied,
      operator: outcome.operator.id,
      tenant: outcome.operator.tenant ?? "",
    });
    const { data } = this.screener.screen(outcome.result);
    if (!(await this.store.resolve(idempotencyKey, outcome.applied, data))) {
      throw new Error("That write is not in an unknown state");
    }
  }
}

export interface ProposedCall {
  name: string;
  /** An object, or the raw JSON string from a provider. */
  args?: unknown;
  callId?: string;
}

/** One task: a user, an agent, a budget and a taint flag. Create it with `gateway.session`. */
export class Session {
  readonly gateway: Gateway;
  readonly principal: Principal;
  readonly agent: Agent;
  readonly taskId: string;
  readonly budget: Required<Budget>;
  /** True once untrusted content has entered the session. */
  tainted: boolean;
  /** True once a SENSITIVE_READ tool has run. */
  sawSensitive: boolean;
  readonly #invalid = new Map<string, number>();
  #spent = 0n;
  #calls = 0;
  readonly #seen = new Map<string, number>();
  readonly #started = performance.now();
  readonly #done: { tool: string; args: JsonObject }[] = [];
  readonly #actions = new Map<string, Action>();

  constructor(gateway: Gateway, options: Parameters<Gateway["session"]>[0]) {
    this.gateway = gateway;
    this.principal = options.principal;
    this.agent = options.agent;
    checkScopes(options.principal.scopes);
    checkScopes(options.agent.scopes);
    this.taskId = options.taskId ?? newId("task");
    this.budget = { ...DEFAULT_BUDGET };
    for (const [key, cap] of Object.entries(options.budget ?? {})) {
      if (cap === undefined) continue; // keep the default instead of removing the cap
      if (cap !== null) toUnits(cap); // throws on NaN and negatives, which would never be reached
      Object.assign(this.budget, { [key]: cap });
    }
    this.tainted = options.tainted ?? false;
    this.sawSensitive = options.sawSensitive ?? false;
  }

  /** What this task has spent so far, as a decimal string. */
  get spent(): string {
    return fromUnits(this.#spent);
  }

  /**
   * Every write asked for in this session, with its latest outcome. Compare it with what the agent
   * tells the user. A call whose arguments were not valid is not listed. The list belongs to this
   * object; the audit log is the lasting record.
   */
  actions(): Action[] {
    return [...this.#actions.values()];
  }

  /** Tools this user and agent may use. Only offer these to the model. */
  tools(): Tool[] {
    const { registry } = this.gateway;
    return [...registry].filter(
      (t) => registry.disabledReason(t.name) === undefined && !this.#missingScopes(t).length,
    );
  }

  /** Find permitted tools by keyword, to load definitions on demand. */
  searchTools(query: string, limit = 5): Tool[] {
    return searchTools(this.tools(), query, limit);
  }

  /**
   * Run a proposed call through every control. Expected failures come back as a result, never as
   * an exception. `args` may be the raw JSON string from a provider.
   */
  call(name: string, args?: unknown, options: { callId?: string } = {}): Promise<ToolResult> {
    return this.#call(name, args, options.callId || newId("call"), false);
  }

  /** Run a call that a person approved, with exactly the arguments they saw. */
  async resume(approvalId: string): Promise<ToolResult> {
    const a = await this.gateway.store.getApproval(approvalId);
    if (
      a?.principal !== this.principal.id ||
      a.tenant !== (this.principal.tenant ?? "") ||
      a.agent !== this.agent.id ||
      a.taskId !== this.taskId
    ) {
      throw new NotPermitted("No such approval request in this task");
    }
    return this.#call(a.tool, a.arguments, a.callId, true);
  }

  /** Run several calls, returning results in order. Neighbouring reads run together. */
  async callMany(calls: Iterable<ProposedCall>): Promise<ToolResult[]> {
    const results: ToolResult[] = [];
    let reads: Promise<ToolResult>[] = [];
    for (const { name, args, callId } of calls) {
      const run = () => this.call(name, args, callId ? { callId } : {});
      const tool = this.gateway.registry.get(name);
      if (!tool || !isWrite(tool.tier)) {
        reads.push(run());
        continue;
      }
      results.push(...(await Promise.all(reads)));
      reads = [];
      results.push(await run());
    }
    return [...results, ...(await Promise.all(reads))];
  }

  // -- pipeline ------------------------------------------------------------------------------

  async #call(name: string, raw: unknown, callId: string, resumed: boolean): Promise<ToolResult> {
    const { gateway: gw } = this;
    const trail: Trail = { callId, attempts: 0 };
    const started = performance.now();
    // A model can invent any name, so only known ones become span names.
    const known = gw.registry.get(name) ? name : "unknown_tool";
    const span = gw.tracer?.startSpan(`execute_tool ${known}`, {
      attributes: {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": known,
        "gen_ai.tool.call.id": callId,
        "gen_ai.tool.type": "function",
        "gen_ai.agent.name": this.agent.id,
        "gen_ai.conversation.id": this.taskId,
      },
    });
    let fields: ToolResultFields;
    try {
      fields = await this.#pipeline(name, raw, trail, resumed);
    } catch (error) {
      let refusal: Refusal;
      if (error instanceof Refusal) {
        refusal = error;
      } else {
        // A control failed (store, policy, audit...). Nothing runs without its controls.
        gw.onError(`gateway failure for tool ${known}`, error);
        refusal =
          trail.attempts && trail.tool && isWrite(trail.tool.tier)
            ? unknownOutcome() // too late to promise that nothing happened
            : new Refusal(
                "error",
                "gateway_error",
                "The tool could not be run safely, so no result is available.",
              );
      }
      fields = { ...refusal.fields, tool: name, callId };
    }
    const ran = trail.attempts > 0 || fields.status === "dry_run";
    if (ran && trail.tool?.settings.untrustedOutput) {
      // Error text from an untrusted source can carry instructions too.
      fields.untrusted = true;
    }
    if (fields.untrusted) this.tainted = true;
    if (ran && trail.tool?.tier === RiskTier.SENSITIVE_READ) this.sawSensitive = true;
    const clean = (text = "") => gw.screener.redactText(text).slice(0, MESSAGE_CAP);
    const result = new ToolResult({
      ...fields,
      message: clean(fields.message),
      fix: clean(fields.fix),
      idempotencyKey: trail.key,
    });
    this.#remember(result, trail);

    try {
      await gw.audit.write({
        ...this.#event("tool.outcome", name, trail),
        status: result.status,
        code: result.code,
        attempts: trail.attempts,
        replayed: result.replayed,
        duration_ms: Math.round(performance.now() - started),
      });
    } catch (error) {
      // The call is over, so hiding its result would only make things worse.
      gw.onError("could not write an audit outcome", error);
    }
    if (span) {
      const attributes: Record<string, string | number> = {
        "llm_toolcall.status": result.status,
        "llm_toolcall.attempts": trail.attempts,
      };
      if (trail.tool) attributes["llm_toolcall.tool.version"] = trail.tool.version;
      if (trail.decision) {
        attributes["llm_toolcall.decision"] = nameOf(Control, trail.decision.control);
      }
      if (trail.approval) attributes["llm_toolcall.approval_id"] = trail.approval.id;
      if (!result.ok && result.status !== "dry_run") {
        attributes["error.type"] = result.code;
        span.setStatus({ code: 2 }); // SpanStatusCode.ERROR
      }
      span.setAttributes(attributes);
      span.end();
    }
    return result;
  }

  #remember(result: ToolResult, trail: Trail): void {
    const { tool, key } = trail;
    if (!tool || !key) return;
    if (result.ok) this.#done.push({ tool: tool.name, args: trail.canonical! });
    if (!isWrite(tool.tier)) return;
    const before = this.#actions.get(key)?.result;
    // A later refusal of the same call does not undo what an earlier attempt did.
    const settled = before?.ok || (before?.status === "unknown" && !trail.attempts);
    if (result.ok || !settled) {
      this.#actions.set(key, { tool: tool.name, arguments: trail.arguments!, result });
    }
  }

  async #pipeline(
    name: string,
    raw: unknown,
    trail: Trail,
    resumed: boolean,
  ): Promise<ToolResultFields> {
    const { gateway: gw, principal, agent } = this;

    // 1. Registry
    this.#spendCall(resumed);
    const tool = this.#resolve(name);
    trail.tool = tool;

    // 2. Validate
    const args = this.#validate(tool, raw);
    trail.arguments = this.#redacted(tool, args.canonical);
    trail.canonical = args.canonical;
    const key = this.#idempotencyKey(tool, args, trail.callId);
    trail.key = key;
    if (!resumed) this.#stopLoops(tool, args);

    // 3. Authorise
    const missing = this.#missingScopes(tool);
    if (missing.length) {
      throw new Refusal(
        "denied",
        "insufficient_scope",
        `Not permitted: requires ${missing.join(", ")}.`,
        { fix: "Do not retry. Tell the user they lack access." },
      );
    }
    const cost = this.#cost(tool, args);
    let decision = decide(gw.policy, {
      tool,
      arguments: structuredClone(args.canonical),
      principal,
      agent,
      tainted: this.tainted,
      cost: cost === undefined ? undefined : fromUnits(cost),
      sawSensitive: this.sawSensitive,
    });
    if (resumed && decision.control < Control.APPROVE) {
      // What called for approval may be unknown to this session, but a person was asked.
      decision = { control: Control.APPROVE, reason: "approval was requested for this call" };
    }
    trail.decision = decision;
    const ctx = new ToolContext({
      principal,
      agent,
      taskId: this.taskId,
      callId: trail.callId,
      idempotencyKey: key,
      attempt: 1,
      signal: new AbortController().signal, // replaced for each run
      egress: tool.settings.egress ?? [],
    });
    if (decision.control === Control.DENY) {
      throw new Refusal("denied", "policy_denied", `Blocked by policy: ${decision.reason}.`);
    }
    if (!resumed) this.#requireSteps(tool, args); // checked before the approval was asked for
    if (decision.control === Control.DRY_RUN) {
      const preview = await this.#preview(tool, args, ctx);
      return {
        status: "dry_run",
        tool: name,
        callId: trail.callId,
        data: { would_call: name, arguments: args.canonical, preview },
        message: `Dry run only; nothing was changed (${decision.reason}).`,
      };
    }

    const lease: Lease = { key, token: "", started: false, effectsPossible: false };
    if (!isWrite(tool.tier)) return this.#approveAndRun(tool, args, ctx, trail, cost, lease);

    // 4-5. A write holds a lease on its idempotency key while it is approved and executed.
    const leaseMs = (tool.retries + 1) * (tool.timeoutMs + BACKOFF_CAP_MS) + 6 * HOOK_TIMEOUT_MS;
    const claim = await gw.store.claim(key, leaseMs);
    if (claim.state === "succeeded") return this.#success(tool, trail, claim.result, true);
    if (claim.state === "in_progress") {
      throw new Refusal("error", "in_progress", "This exact call is already running.", {
        fix: "Wait for it to finish instead of repeating it.",
      });
    }
    lease.token = claim.token;
    try {
      if (claim.state === "unknown") {
        lease.effectsPossible = true;
        const outcome = await this.#checkStatus(tool, args, ctx);
        if (outcome instanceof Applied) {
          return await this.#finishWrite(tool, trail, lease, outcome.result);
        }
        if (outcome === undefined) throw unknownOutcome();
        lease.effectsPossible = false;
      }
      return await this.#approveAndRun(tool, args, ctx, trail, cost, lease);
    } catch (error) {
      // Release only when nothing can have happened; otherwise hold for a status check.
      if (lease.effectsPossible) await gw.store.markUnknown(key, lease.token);
      else await gw.store.release(key, lease.token);
      throw error;
    }
  }

  async #approveAndRun(
    tool: Tool,
    args: Validated,
    ctx: ToolContext,
    trail: Trail,
    cost: bigint | undefined,
    lease: Lease,
  ): Promise<ToolResultFields> {
    const { gateway: gw } = this;

    // 4. Approve
    const binding = this.#binding(tool, args);
    const approval =
      trail.decision?.control === Control.APPROVE
        ? await this.#requireApproval(tool, args, ctx, trail, binding)
        : undefined;

    const held = await this.#reserve(tool, cost);
    let data: unknown;
    try {
      if (tool.settings.audience) ctx = ctx.with({ token: await this.#token(tool) });
      if (tool.tier > RiskTier.READ) {
        await gw.audit.write(this.#event("tool.intent", tool.name, trail));
      }
      if (approval && !(await gw.store.consumeApproval(approval.id, binding))) {
        throw new Refusal(
          "denied",
          "approval_expired",
          "The approval was already used or expired.",
        );
      }

      // 5. Execute
      data = await this.#execute(tool, args, ctx, trail, lease);
    } catch (error) {
      // Attempts count against the rate limit. Money is given back only if none was spent.
      if (!lease.started || (isWrite(tool.tier) && !lease.effectsPossible)) {
        this.#spent -= cost ?? 0n;
        for (const { kind, id } of held) {
          if (kind === "spend" || !lease.started) await gw.store.unreserve(id);
        }
      }
      throw error;
    }
    if (isWrite(tool.tier)) return this.#finishWrite(tool, trail, lease, data);
    if (this.#unexpected(tool, data)) {
      throw new Refusal(
        "error",
        "unexpected_output",
        "The tool answered in an unexpected format, so its answer is withheld.",
        { fix: "Do not guess the answer. Tell the user that this tool is not working." },
      );
    }
    return this.#success(tool, trail, this.#screen(tool, data), false);
  }

  #requireSteps(tool: Tool, args: Validated): void {
    for (const step of tool.requires) {
      const matches = (earlier: JsonObject) =>
        step.same.every(
          (key) =>
            Object.hasOwn(earlier, key) &&
            canonicalJson(earlier[key]) === canonicalJson(args.canonical[key] ?? null),
        );
      if (this.#done.some((d) => d.tool === step.tool && matches(d.args))) continue;
      const detail = step.same.length ? ` with the same ${step.same.toSorted().join(", ")}` : "";
      throw new Refusal(
        "error",
        "step_required",
        `${step.tool} must succeed first${detail}. Nothing was changed.`,
        { fix: `Call ${step.tool}${detail}, check its result, then call this again.` },
      );
    }
  }

  #unexpected(tool: Tool, data: unknown): boolean {
    const problem = tool.outputProblem(data);
    if (problem === undefined) return false;
    this.gateway.onError(`${tool.name} returned an unexpected result`, problem);
    return true;
  }

  async #execute(
    tool: Tool,
    args: Validated,
    ctx: ToolContext,
    trail: Trail,
    lease: Lease,
  ): Promise<unknown> {
    const { gateway: gw } = this;
    const write = isWrite(tool.tier);
    lease.started = true;
    for (let attempt = 1; ; attempt++) {
      trail.attempts = attempt;
      const last = attempt > tool.retries;
      let delay = Math.min(BACKOFF_CAP_MS, gw.backoffMs * 2 ** attempt);
      delay *= 0.5 + Math.random() / 2;
      // Fresh values each time, so a tool cannot change what a retry sends.
      const { values } = tool.validate(args.canonical);
      lease.effectsPossible = write;
      try {
        return await withTimeout(tool.timeoutMs, async (signal) => {
          const now = ctx.with({ attempt, signal });
          return gw.middleware
            ? gw.middleware(tool, values, now, invoke)
            : invoke(tool, values, now);
        });
      } catch (error) {
        if (error instanceof TransientError) {
          lease.effectsPossible = false;
          if (last) {
            throw new Refusal("error", error.code, error.message, {
              fix: error.fix,
              retryable: true,
            });
          }
          delay = Math.min(BACKOFF_CAP_MS, Math.max(delay, error.retryAfterMs ?? 0));
        } else if (error instanceof ToolError) {
          lease.effectsPossible = false;
          throw new Refusal("error", error.code, error.message, { fix: error.fix });
        } else {
          const timedOut = isTimeout(error);
          // The text may hold secrets or internals, so the model only learns it failed.
          if (!timedOut && !(error instanceof OutcomeUnknown)) {
            gw.onError(`tool ${tool.name} failed`, error);
          }
          if (write) {
            const stillRunning = error instanceof Timeout && error.stillRunning;
            return this.#afterUnknown(tool, args, ctx, lease, stillRunning);
          }
          if (!timedOut) {
            throw new Refusal("error", "tool_crashed", "The tool failed unexpectedly.");
          }
          if (last) {
            throw new Refusal("error", "timeout", `No answer within ${tool.timeoutMs} ms.`, {
              fix: "Try a narrower request.",
              retryable: true,
            });
          }
        }
      }
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
  }

  /** Never repeat a write blindly: ask the target system what happened. */
  async #afterUnknown(
    tool: Tool,
    args: Validated,
    ctx: ToolContext,
    lease: Lease,
    stillRunning: boolean,
  ): Promise<unknown> {
    const outcome = await this.#checkStatus(tool, args, ctx);
    if (outcome instanceof Applied) return outcome.result;
    // "Not applied" proves nothing while the function can still apply it.
    if (outcome === undefined || stillRunning) throw unknownOutcome();
    lease.effectsPossible = false;
    throw new Refusal(
      "error",
      "not_applied",
      "The call failed, and a status check confirmed nothing was changed.",
      { retryable: true },
    );
  }

  async #checkStatus(tool: Tool, args: Validated, ctx: ToolContext): Promise<WriteStatus> {
    try {
      const outcome = await this.#hook(tool, tool.settings.checkStatus, args, ctx);
      return outcome instanceof Applied || outcome instanceof NotApplied ? outcome : undefined;
    } catch (error) {
      this.gateway.onError(`status check for ${tool.name} failed`, error);
      return undefined;
    }
  }

  async #hook(
    tool: Tool,
    hook: ((args: any, ctx: ToolContext) => unknown) | undefined,
    args: Validated,
    ctx: ToolContext,
  ): Promise<unknown> {
    if (!hook) return undefined;
    const token = tool.settings.audience ? { token: await this.#token(tool) } : {};
    const { values } = tool.validate(args.canonical);
    return withTimeout(HOOK_TIMEOUT_MS, async (signal) =>
      hook(values, ctx.with({ ...token, signal })),
    );
  }

  // -- steps ---------------------------------------------------------------------------------

  #spendCall(resumed: boolean): void {
    const { maxCalls, maxMs } = this.budget;
    const fix = "Stop calling tools and report progress to the user.";
    if (maxCalls !== null && ++this.#calls > maxCalls) {
      throw new Refusal(
        "denied",
        "budget_calls",
        `This task reached its limit of ${maxCalls} tool calls.`,
        { fix },
      );
    }
    // Waiting for a person should not use up the task's time.
    if (!resumed && maxMs !== null && performance.now() - this.#started > maxMs) {
      throw new Refusal("denied", "budget_time", "This task ran out of time.", { fix });
    }
  }

  #resolve(name: string): Tool {
    const { registry } = this.gateway;
    const tool = registry.get(name);
    if (!tool) {
      const close = searchTools(this.tools(), name.replaceAll(/[_-]/g, " "), 3).map((t) => t.name);
      throw new Refusal("error", "unknown_tool", "No such tool.", {
        fix: close.length ? `Did you mean: ${close.join(", ")}?` : "Use a listed tool.",
      });
    }
    const reason = registry.disabledReason(name);
    if (reason !== undefined) {
      throw new Refusal("denied", "tool_disabled", `This tool is switched off: ${reason}.`);
    }
    return tool;
  }

  #validate(tool: Tool, raw: unknown): Validated {
    const bad = (message: string, fix: string) =>
      new ToolError(message, { fix, code: "invalid_arguments" });
    try {
      if (typeof raw === "string") {
        try {
          raw = JSON.parse(raw || "{}");
        } catch {
          throw bad(
            "Arguments are not valid JSON.",
            "Send them again as one complete JSON object.",
          );
        }
      }
      const args = tool.validate(raw ?? {});
      for (const check of tool.settings.checks ?? []) {
        const problem = check(tool.validate(args.canonical).values);
        if (problem) throw bad(problem, "Correct the arguments and call again.");
      }
      this.#invalid.delete(tool.name);
      return args;
    } catch (error) {
      if (!(error instanceof ToolError)) throw error;
      const count = (this.#invalid.get(tool.name) ?? 0) + 1;
      this.#invalid.set(tool.name, count);
      const cap = this.budget.maxInvalidCalls;
      if (cap !== null && count > cap) {
        throw new Refusal("denied", "repeated_invalid", error.message, {
          fix: "Stop calling this tool. Tell the user what information is missing.",
        });
      }
      throw new Refusal("error", error.code, error.message, { fix: error.fix });
    }
  }

  #stopLoops(tool: Tool, args: Validated): void {
    const cap = this.budget.maxIdenticalCalls;
    if (cap === null) return;
    const mark = digest([tool.name, args.canonical]);
    const count = (this.#seen.get(mark) ?? 0) + 1;
    this.#seen.set(mark, count);
    if (count > cap) {
      throw new Refusal(
        "denied",
        "repeated_call",
        `The same call was already made ${cap} times in this task.`,
        { fix: "Use the earlier result or try a different approach." },
      );
    }
  }

  #missingScopes(tool: Tool): string[] {
    return tool.scopes.filter(
      (s) => !this.principal.scopes?.includes(s) || !this.agent.scopes?.includes(s),
    );
  }

  #cost(tool: Tool, args: Validated): bigint | undefined {
    const { cost, maxCostPerCall } = tool.settings;
    if (!cost) return undefined;
    let units: bigint;
    try {
      units = toUnits(cost(tool.validate(args.canonical).values));
    } catch {
      throw new Refusal("denied", "invalid_cost", "The cost could not be determined.");
    }
    if (maxCostPerCall !== undefined && units > toUnits(maxCostPerCall)) {
      throw new Refusal(
        "denied",
        "over_call_limit",
        `The amount is above the limit of ${maxCostPerCall} per call.`,
      );
    }
    return units;
  }

  async #reserve(tool: Tool, cost: bigint | undefined): Promise<{ kind: string; id: string }[]> {
    const { store } = this.gateway;
    const { rateLimits, spendLimits } = tool;
    const { maxSpend } = this.budget;
    const held: { kind: string; id: string }[] = [];
    const take = async (
      kind: string,
      units: bigint,
      most: bigint,
      limit: LimitScope,
      alone: boolean,
    ) => {
      const key = this.#limitKey(kind, tool, limit, alone);
      const id = await store.reserve(key, units, most, limit.windowMs);
      if (id === undefined) {
        for (const h of held) await store.unreserve(h.id);
        throw new Refusal(
          "denied",
          `${kind}_limit`,
          `The ${kind} limit for this tool is used up for now.`,
          { fix: "Do not retry straight away. Tell the user." },
        );
      }
      held.push({ kind, id });
    };
    if (cost && maxSpend !== null && this.#spent + cost > toUnits(maxSpend)) {
      throw new Refusal("denied", "budget_spend", "This task would exceed its spend limit.");
    }
    // Taken before the first await, so parallel calls cannot both fit.
    this.#spent += cost ?? 0n;
    try {
      for (const rate of rateLimits) {
        await take("rate", toUnits(1), toUnits(rate.calls), rate, rateLimits.length === 1);
      }
      for (const spend of cost ? spendLimits : []) {
        await take("spend", cost!, toUnits(spend.amount), spend, spendLimits.length === 1);
      }
    } catch (error) {
      this.#spent -= cost ?? 0n;
      throw error;
    }
    return held;
  }

  /** Names the count that a limit draws on. The Python package builds the same keys. */
  #limitKey(kind: string, tool: Tool, limit: LimitScope, alone: boolean): string {
    const { id: user, tenant = "" } = this.principal;
    const { per = "user", group } = limit;
    // The key that 0.1.0 used, so an upgrade does not reset what was already used.
    if (alone && per === "user" && group === undefined) {
      return canonicalJson([kind, tenant, user, tool.name]);
    }
    const who = {
      user: [tenant, user],
      agent: [tenant, this.agent.id],
      tenant: [tenant],
      everyone: [],
    }[per];
    const what = group === undefined ? ["tool", tool.name] : ["group", group];
    return canonicalJson([kind, per, what, Math.round(limit.windowMs), who]);
  }

  async #token(tool: Tool): Promise<Token> {
    const { gateway: gw, principal, agent } = this;
    const audience = tool.settings.audience!;
    const refusal = new Refusal(
      "denied",
      "no_token",
      "Access for this user could not be obtained.",
    );
    let token: Token;
    try {
      token = await withTimeout(HOOK_TIMEOUT_MS, () =>
        gw.tokenProvider!({ principal, agent, audience, scopes: tool.scopes }),
      );
    } catch (error) {
      gw.onError(`token provider failed for ${tool.name}`, error);
      throw refusal;
    }
    const life = token.expiresAt - gw.clock();
    const longest = gw.policy.maxTokenTtlMs ?? 900_000;
    if (token.audience !== audience || !(life > 0 && life <= longest)) {
      gw.onError(`unsuitable token for ${tool.name}`, new Error("wrong audience or lifetime"));
      throw refusal;
    }
    return token;
  }

  async #requireApproval(
    tool: Tool,
    args: Validated,
    ctx: ToolContext,
    trail: Trail,
    binding: string,
  ): Promise<Approval> {
    const { store, policy } = this.gateway;
    const now = this.gateway.clock();
    let approval = await store.findApproval(binding);
    if (!approval) {
      const id = newId("apr");
      approval = await store.requestApproval({
        id,
        binding,
        tool: tool.name,
        arguments: args.canonical,
        principal: this.principal.id,
        tenant: this.principal.tenant ?? "",
        agent: this.agent.id,
        taskId: this.taskId,
        callId: trail.callId,
        reason: trail.decision!.reason,
        preview: await this.#preview(tool, args, ctx),
        createdAt: now,
        expiresAt: now + (policy.approvalTtlMs ?? 3_600_000),
        status: "pending",
        approver: "",
        note: "",
      });
      if (approval.id === id) await this.#notify(approval); // or another process asked first
    }
    trail.approval = approval;
    const approvalId = approval.id;
    if (approval.status === "denied") {
      const note = approval.note ? ` Note: ${approval.note}` : "";
      throw new Refusal("denied", "approval_rejected", `A person rejected this action.${note}`, {
        fix: "Do not repeat it.",
        approvalId,
      });
    }
    if (approval.status !== "approved") {
      throw new Refusal(
        "approval_required",
        "approval_required",
        "This action is waiting for a person to approve these exact arguments.",
        { fix: "Tell the user it needs approval. Do not call it again meanwhile.", approvalId },
      );
    }
    return approval;
  }

  async #notify(approval: Approval): Promise<void> {
    const { onApproval, onError } = this.gateway;
    if (!onApproval) return;
    try {
      await withTimeout(HOOK_TIMEOUT_MS, async () => onApproval(structuredClone(approval)));
    } catch (error) {
      onError(`onApproval failed for ${approval.id}`, error);
    }
  }

  async #preview(tool: Tool, args: Validated, ctx: ToolContext): Promise<Json> {
    try {
      const preview = await this.#hook(tool, tool.settings.preview, args, ctx);
      return this.gateway.screener.screen(preview).data;
    } catch (error) {
      this.gateway.onError(`preview for ${tool.name} failed`, error);
      return "Preview unavailable.";
    }
  }

  // -- outcomes ------------------------------------------------------------------------------

  async #finishWrite(
    tool: Tool,
    trail: Trail,
    lease: Lease,
    data: unknown,
  ): Promise<ToolResultFields> {
    const screened = this.#screen(tool, data);
    if (this.#unexpected(tool, data)) {
      // The change was made, so this must not look like a failure.
      (screened.warnings as string[]).push(
        "The change was made, but this result is not in the expected format. " +
          "Do not rely on its details.",
      );
    }
    try {
      await this.gateway.store.complete(lease.key, lease.token, screened);
    } catch (error) {
      // The write happened. The lease will expire into "unknown", which is still safe.
      this.gateway.onError("could not record a completed write", error);
    }
    return this.#success(tool, trail, screened, false);
  }

  #screen(tool: Tool, value: unknown): JsonObject {
    const { data, warnings, suspicious } = this.gateway.screener.screen(value);
    return { data, warnings, untrusted: Boolean(tool.settings.untrustedOutput) || suspicious };
  }

  #success(tool: Tool, trail: Trail, stored: Json, replayed: boolean): ToolResultFields {
    const recorded =
      stored !== null &&
      typeof stored === "object" &&
      Object.keys(stored).toSorted().join() === "data,untrusted,warnings";
    // Anything else was settled by hand.
    const screened = (recorded ? stored : this.#screen(tool, stored)) as {
      data: Json;
      warnings: string[];
      untrusted: boolean;
    };
    return { status: "ok", tool: tool.name, callId: trail.callId, replayed, ...screened };
  }

  // -- identity and audit --------------------------------------------------------------------

  #idempotencyKey(tool: Tool, args: Validated, callId: string): string {
    const parts = [
      this.principal.tenant ?? "",
      this.principal.id,
      this.agent.id,
      this.taskId,
      tool.name,
      args.canonical,
      tool.settings.repeatable ? callId : null,
    ];
    return `ltc_${digest(parts, this.gateway.digestKey)}`;
  }

  #binding(tool: Tool, args: Validated): string {
    const who = [this.principal.tenant ?? "", this.principal.id, this.agent.id, this.taskId];
    return digest([...who, tool.fingerprint, args.canonical], this.gateway.digestKey);
  }

  #redacted(tool: Tool, args: JsonObject): JsonObject {
    const hidden: readonly string[] = tool.settings.sensitive ?? [];
    const entries = Object.entries(args).map(([k, v]) => [
      k,
      hidden.includes(k) ? "[redacted]" : v,
    ]);
    return this.gateway.screener.redact(Object.fromEntries(entries)) as JsonObject;
  }

  #event(type: string, name: string, trail: Trail): JsonObject {
    const { tool, decision, approval } = trail;
    return {
      type,
      time: this.gateway.clock(),
      tool: String(name).slice(0, 128),
      tool_version: tool?.version ?? null,
      tier: tool ? nameOf(RiskTier, tool.tier) : null,
      owner: tool?.settings.owner ?? null,
      arguments: trail.arguments ?? null,
      principal: this.principal.id,
      tenant: this.principal.tenant ?? "",
      agent: this.agent.id,
      task_id: this.taskId,
      call_id: trail.callId,
      decision: decision ? nameOf(Control, decision.control) : null,
      decision_reason: decision?.reason ?? null,
      approval_id: approval?.id ?? null,
      approver: approval?.approver || null,
      idempotency_key: trail.key ?? null,
    };
  }
}

function checkScopes(scopes: unknown): void {
  // "a:b".includes("a") is true, so a string here would grant too much.
  if (scopes !== undefined && !Array.isArray(scopes)) {
    throw new ConfigurationError("scopes must be an array of strings");
  }
}

const invoke: Invoke = async (tool, args, ctx) => tool.run(args, ctx);

function unknownOutcome(): Refusal {
  return new Refusal(
    "unknown",
    "outcome_unknown",
    "It is not known whether this change was applied.",
    { fix: "Do not repeat it. Tell the user that someone must check the target system." },
  );
}

/** A tool that passes `ctx.signal` or `AbortSignal.timeout` to `fetch` fails with these names. */
function isTimeout(error: unknown): boolean {
  if (error instanceof Timeout) return true;
  return error instanceof Error && ["TimeoutError", "AbortError"].includes(error.name);
}

async function withTimeout<T>(ms: number, work: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController();
  let settled = false;
  let timer: NodeJS.Timeout | undefined;
  const expired = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      const timeout = new Timeout();
      controller.abort();
      // JavaScript cannot stop a function, so give it a moment to notice the signal.
      timer = setTimeout(() => {
        timeout.stillRunning = !settled;
        reject(timeout);
      }, ABORT_GRACE_MS);
    }, ms);
  });
  const running = work(controller.signal).finally(() => {
    settled = true;
  });
  try {
    return await Promise.race([running, expired]);
  } finally {
    clearTimeout(timer);
  }
}
