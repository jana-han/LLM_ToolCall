/**
 * Serve the support tools to any MCP client over stdio.
 *
 *     {"mcpServers": {"support": {"command": "node", "args": ["examples/mcp-server.ts"]}}}
 */
import { serveStdio } from "../src/mcp.ts";
import { AGENT, gateway, USER } from "./support-tools.ts";

await serveStdio(gateway.session({ principal: USER, agent: AGENT }), { name: "support" });
