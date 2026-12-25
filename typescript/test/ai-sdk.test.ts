import assert from "node:assert/strict";
import { test } from "node:test";
import { generateText, isStepCount, type ToolSet } from "ai";
import { MockLanguageModelV4 } from "ai/test";
import { aiSdkTools } from "../src/adapters.ts";
import { RiskTier } from "../src/index.ts";
import { addRead, addWrite, session, setup } from "./helpers.ts";

const usage = {
  inputTokens: { total: 1, noCache: 1, cacheRead: 0, cacheWrite: 0 },
  outputTokens: { total: 1, text: 1, reasoning: 0 },
};

/** Calls each tool in turn, then says that it is done. */
function scripted(calls: [string, object][]) {
  let step = 0;
  return new MockLanguageModelV4({
    doGenerate: async () => {
      const call = calls[step++];
      const content = call
        ? [
            {
              type: "tool-call" as const,
              toolCallId: `c${step}`,
              toolName: call[0],
              input: JSON.stringify(call[1]),
            },
          ]
        : [{ type: "text" as const, text: "Done." }];
      const unified = call ? ("tool-calls" as const) : ("stop" as const);
      return { content, finishReason: { unified, raw: undefined }, usage, warnings: [] };
    },
  });
}

test("the Vercel AI SDK runs tools through the gateway", async () => {
  const { gateway, outcomes } = setup();
  addRead(gateway);
  const done = addWrite(gateway, { tier: RiskTier.IRREVERSIBLE });
  const tools: ToolSet = aiSdkTools(session(gateway));
  const model = scripted([
    ["get_customer", { id: "1" }],
    ["create_ticket", { title: 5 }],
    ["create_ticket", { title: "a" }],
  ]);
  const result = await generateText({ model, tools, prompt: "Hi", stopWhen: isStepCount(9) });
  assert.equal(result.text, "Done.");
  const outputs = result.steps.flatMap((s) => s.toolResults).map((r) => String(r.output));
  assert.match(outputs[0]!, /Ada/);
  assert.match(outputs[1]!, /invalid_arguments/);
  assert.match(outputs[2]!, /approval_required/);
  assert.deepEqual(done, []);
  assert.deepEqual(
    outcomes().map((e) => e.call_id),
    ["c1", "c2", "c3"],
  );
  const offered = model.doGenerateCalls[0]!.tools!.find((t) => t.name === "create_ticket") as any;
  assert.equal(offered.description, "Create a support ticket.");
  assert.deepEqual(offered.inputSchema.required, ["title"]);
});

test("tools for the AI SDK can be picked", () => {
  const { gateway } = setup();
  addRead(gateway);
  addWrite(gateway);
  assert.deepEqual(Object.keys(aiSdkTools(session(gateway), "get_customer")), ["get_customer"]);
  assert.throws(() => aiSdkTools(session(gateway), "nope"), /No tool nope/);
});
