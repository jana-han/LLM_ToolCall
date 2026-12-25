import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { join } from "node:path";
import { test } from "node:test";
import { Client } from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";

const example = (name: string) => join(import.meta.dirname, "..", "examples", name);

test("quickstart runs", () => {
  const out = execFileSync(process.execPath, [example("quickstart.ts")], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "ignore"],
  });
  assert.match(out, /Approver sees: Refund £25\.00 on order A-100/);
  assert.match(out, /"refundedPence":2500/);
});

test("the MCP server answers over stdio", async () => {
  const client = new Client({ name: "test", version: "1" });
  const args = [example("mcp-server.ts")];
  await client.connect(
    new StdioClientTransport({ command: process.execPath, args, stderr: "ignore" }),
  );
  const call = { name: "get_order", arguments: { orderId: "A-100" } };
  const result = await client.callTool(call);
  assert.match((result.content[0] as { text: string }).text, /4500/);
  await client.close();
});
