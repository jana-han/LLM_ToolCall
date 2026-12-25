/**
 * The tool failed and **nothing was applied**. The message and `fix` are shown to the model, so say
 * how to correct the call and leave out secrets. If a write may have taken effect, throw
 * {@link OutcomeUnknown} instead.
 */
export class ToolError extends Error {
  readonly fix: string;
  readonly code: string;
  constructor(message: string, options: { fix?: string; code?: string } = {}) {
    super(message);
    this.name = new.target.name;
    this.fix = options.fix ?? "";
    this.code = options.code ?? "tool_error";
  }
}

/** A temporary failure where nothing was applied. The gateway retries it with backoff. */
export class TransientError extends ToolError {
  readonly retryAfterMs: number | undefined;
  constructor(
    message: string,
    options: { fix?: string; code?: string; retryAfterMs?: number } = {},
  ) {
    super(message, { code: "transient", ...options });
    this.retryAfterMs = options.retryAfterMs;
  }
}

/** A write may or may not have been applied. It will not be repeated until resolved. */
export class OutcomeUnknown extends Error {
  override readonly name = "OutcomeUnknown";
}

/** A tool or gateway is set up in a way that cannot be made safe. */
export class ConfigurationError extends Error {
  override readonly name: string = "ConfigurationError";
}

/** A tool no longer matches its pinned fingerprint. */
export class PinMismatch extends ConfigurationError {
  override readonly name = "PinMismatch";
}

/** The caller may not do this, or the thing does not exist for them. */
export class NotPermitted extends Error {
  override readonly name = "NotPermitted";
}
