/**
 * Does your model choose the right tool? Exits 1 if it does not do so often enough.
 *
 *     export ANTHROPIC_API_KEY=... ANTHROPIC_MODEL=...
 *     node examples/selection-test.ts
 *
 * It makes 5 model calls for each case, and runs no tools.
 */
import Anthropic from "@anthropic-ai/sdk";
import { anthropicCalls, anthropicTools } from "../src/adapters.ts";
import { evaluateSelection, type SelectionCase } from "../src/testing.ts";
import { AGENT, gateway, USER } from "./support-tools.ts";

const cases: SelectionCase[] = [
  { request: "What did order A-100 cost?", expect: "get_order", args: { orderId: "A-100" } },
  {
    request: "Refund £25 on order A-100.",
    expect: ["refund_order", "get_order"], // looking the order up first is fine too
    args: { orderId: "A-100", amountPence: 2_500 },
  },
  { request: "My parcel is late. Please open a ticket about it.", expect: "create_ticket" },
  { request: "Thanks, that is all!", expect: null },
];

const client = new Anthropic();
const session = gateway.session({ principal: USER, agent: AGENT });
const report = await evaluateSelection(
  cases,
  async (request, tools) => {
    const response = await client.messages.create({
      model: process.env.ANTHROPIC_MODEL!,
      max_tokens: 16_000,
      system: "You are a support assistant for an online shop.", // use your real prompt
      tools: anthropicTools(tools),
      messages: [{ role: "user", content: request }],
    });
    return anthropicCalls(response);
  },
  session.tools(),
  { k: 5 },
);
const problems = report.problems({ minAccuracy: 0.95 });
console.log(report.summary());
console.log(problems.join("\n") || "Selection test passed.");
process.exitCode = problems.length ? 1 : 0;
