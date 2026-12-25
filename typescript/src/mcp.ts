/**
 * Model Context Protocol, in both directions. Needs `ajv` and `@modelcontextprotocol/server`, plus
 * `@modelcontextprotocol/client` to import tools.
 */
import type { Client } from "@modelcontextprotocol/client";
import { Server } from "@modelcontextprotocol/server";
import { StdioServerTransport } from "@modelcontextprotocol/server/stdio";
import { ConfigurationError, OutcomeUnknown, ToolError } from "./errors.ts";
import type { Gateway, Session } from "./gateway.ts";
import { defineRawTool } from "./schema.ts";
import type { Tool, ToolSettings } from "./tool.ts";
import { isWrite, type JsonObject, RiskTier } from "./types.ts";

/** Your own classification of a server's tool. The server's annotations are not trusted. */
export interface McpToolPolicy
  extends Omit<ToolSettings<JsonObject>, "name" | "description" | "owner"> {
  /**
   * Set only if the server promises that an error result means nothing changed. Otherwise a failed
   * write counts as an unknown outcome.
   */
  errorsMeanNotApplied?: boolean;
}

/**
 * Register the allowlisted tools of a connected client as `{server}_{tool}`. Everything else on the
 * server is ignored. Create the gateway with `pins` to also refuse a tool whose description or
 * schema changed since you reviewed it.
 */
export async function importMcpTools(
  client: Client,
  gateway: Gateway,
  options: { server: string; owner: string; allow: Readonly<Record<string, McpToolPolicy>> },
): Promise<Tool[]> {
  const { server, owner, allow } = options;
  type Offered = Awaited<ReturnType<Client["listTools"]>>["tools"][number];
  const offered = new Map<string, Offered>();
  let cursor: string | undefined;
  do {
    const page = await client.listTools(cursor ? { cursor } : undefined);
    for (const tool of page.tools) {
      if (offered.has(tool.name)) throw new ConfigurationError(`${server} lists a tool twice`);
      offered.set(tool.name, tool);
    }
    cursor = page.nextCursor === cursor ? undefined : page.nextCursor;
  } while (cursor);

  const built = Object.entries(allow).map(([name, policy]) => {
    const tool = offered.get(name);
    if (!tool) throw new ConfigurationError(`${server} does not offer: ${name}`);
    const { errorsMeanNotApplied, ...settings } = policy;
    return defineRawTool({
      untrustedOutput: true,
      ...settings,
      name: `${server}_${name}`,
      description: tool.description || name,
      owner,
      inputSchema: tool.inputSchema,
      run: async (args, ctx) => {
        const result = await client.callTool({ name, arguments: args }, { signal: ctx.signal });
        const text = result.content
          .map((c) => (c.type === "text" ? c.text : `[${c.type} content]`))
          .join("\n");
        if (result.isError) {
          if (isWrite(policy.tier) && !errorsMeanNotApplied) throw new OutcomeUnknown(name);
          throw new ToolError(text || "The server reported an error.", { code: "mcp_error" });
        }
        return result.structuredContent ?? text;
      },
    });
  });
  return built.map((tool) => gateway.register(tool));
}

/**
 * Serve one session's tools. Every caller acts as that session's user, so do not share it.
 *
 * A served session is long-lived: give it a budget that suits, and remember that identical writes
 * run once per task unless the tool sets `repeatable`.
 */
export function createMcpServer(session: Session, options: { name?: string } = {}): Server {
  const server = new Server(
    { name: options.name ?? "llm-toolcall", version: "1" },
    { capabilities: { tools: {} } },
  );
  server.setRequestHandler("tools/list", async () => ({
    tools: session.tools().map((tool) => ({
      ...tool.definition(),
      annotations: {
        readOnlyHint: !isWrite(tool.tier),
        destructiveHint: tool.tier === RiskTier.IRREVERSIBLE,
      },
    })),
  }));
  server.setRequestHandler("tools/call", async ({ params }) => {
    const result = await session.call(params.name, params.arguments);
    return {
      content: [{ type: "text" as const, text: result.toModelText() }],
      isError: result.isError,
    };
  });
  return server;
}

/** Run {@link createMcpServer} over stdin and stdout. */
export async function serveStdio(session: Session, options?: { name?: string }): Promise<void> {
  await createMcpServer(session, options).connect(new StdioServerTransport());
}
