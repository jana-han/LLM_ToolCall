import { ConfigurationError, PinMismatch } from "./errors.ts";
import type { Tool } from "./tool.ts";

/** Holds tools by name, with pins and kill switches. */
export class Registry implements Iterable<Tool> {
  readonly #tools = new Map<string, Tool>();
  readonly #disabled = new Map<string, string>();
  readonly #pins: ReadonlyMap<string, string> | undefined;

  constructor(pins?: Readonly<Record<string, string>>) {
    this.#pins = pins && new Map(Object.entries(pins));
  }

  get pinned(): boolean {
    return this.#pins !== undefined;
  }

  add(tool: Tool): Tool {
    if (this.#tools.has(tool.name)) {
      throw new ConfigurationError(`Tool ${tool.name} is already registered`);
    }
    if (this.#pins && this.#pins.get(tool.name) !== tool.fingerprint) {
      const state = this.#pins.has(tool.name) ? "changed since it was pinned" : "not pinned";
      throw new PinMismatch(`Tool ${tool.name} is ${state}. Review it, then update the lock.`);
    }
    this.#tools.set(tool.name, tool);
    return tool;
  }

  get(name: string): Tool | undefined {
    return this.#tools.get(name);
  }

  /** Kill switch. Takes effect on the next call, including approved ones. */
  disable(name: string, reason = "disabled by operator"): void {
    if (!this.#tools.has(name)) throw new ConfigurationError(`No tool ${name}`);
    this.#disabled.set(name, reason);
  }

  enable(name: string): void {
    this.#disabled.delete(name);
  }

  disabledReason(name: string): string | undefined {
    return this.#disabled.get(name);
  }

  /** Fingerprints of every tool, to commit and pass back as `pins`. */
  lock(): Record<string, string> {
    return Object.fromEntries(
      [...this].map((t) => [t.name, t.fingerprint] as const).sort(([a], [b]) => (a < b ? -1 : 1)),
    );
  }

  [Symbol.iterator](): Iterator<Tool> {
    return this.#tools.values();
  }
}

const words = (text: string): Set<string> => new Set(text.toLowerCase().match(/[a-z0-9]+/g));

/** Rank tools by keyword overlap, weighting rare words and name matches. */
export function searchTools(tools: Iterable<Tool>, query: string, limit = 5): Tool[] {
  const docs = [...tools].map((tool) => {
    const params = Object.keys((tool.inputSchema.properties as object | undefined) ?? {});
    return {
      tool,
      name: words(tool.name.replaceAll("_", " ")),
      body: words(`${tool.settings.description} ${params.join(" ").replaceAll("_", " ")}`),
    };
  });
  const score = (doc: (typeof docs)[number]) => {
    let total = 0;
    for (const word of words(query)) {
      const seen = docs.filter((d) => d.name.has(word) || d.body.has(word)).length;
      if (seen) total += (3 * Number(doc.name.has(word)) + Number(doc.body.has(word))) / seen;
    }
    return total;
  };
  return docs
    .map((doc) => ({ tool: doc.tool, score: score(doc) }))
    .filter((r) => r.score > 0)
    .sort((a, b) => b.score - a.score || (a.tool.name < b.tool.name ? -1 : 1))
    .slice(0, limit)
    .map((r) => r.tool);
}
