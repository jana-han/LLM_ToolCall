/**
 * An agent loop on the Anthropic Messages API.
 *
 *     export ANTHROPIC_API_KEY=... ANTHROPIC_MODEL=...
 *     node examples/anthropic-agent.ts "Refund 25 pounds on order A-100"
 */
import { createInterface } from "node:readline/promises";
import Anthropic from "@anthropic-ai/sdk";
import { anthropicTools, runAnthropic } from "../src/adapters.ts";
import { AGENT, gateway, MANAGER, USER } from "./support-tools.ts";

const client = new Anthropic();
const session = gateway.session({ principal: USER, agent: AGENT });

/** Stand-in for your approval screen. Returns the outcome as a message for the model. */
async function askManager(approvalId: string): Promise<Anthropic.TextBlockParam> {
  const request = await gateway.store.getApproval(approvalId);
  const terminal = createInterface({ input: process.stdin, output: process.stdout });
  const answer = await terminal.question(`\nApprove: ${request?.preview}? [y/N] `);
  terminal.close();
  if (answer.trim().toLowerCase() === "y") await gateway.approve(approvalId, MANAGER);
  else await gateway.reject(approvalId, MANAGER);
  const result = await session.resume(approvalId);
  return { type: "text", text: `Approval ${approvalId} result: ${result.toModelText()}` };
}

const question = process.argv.slice(2).join(" ") || "What is the total of order A-100?";
const messages: Anthropic.MessageParam[] = [{ role: "user", content: question }];
while (true) {
  const response = await client.messages.create({
    model: process.env.ANTHROPIC_MODEL!,
    max_tokens: 16_000,
    tools: anthropicTools(session.tools()),
    messages,
  });
  messages.push({ role: "assistant", content: response.content });
  if (response.stop_reason === "pause_turn") continue;
  const turn = await runAnthropic(session, response);
  if (!turn) {
    for (const block of response.content) if (block.type === "text") console.log(block.text);
    if (response.stop_reason !== "end_turn") {
      console.log(`(stopped early: ${response.stop_reason})`);
    }
    break;
  }
  const content: Anthropic.ContentBlockParam[] = turn.messages.flatMap((m) => m.content);
  for (const { approvalId } of turn.pending) content.push(await askManager(approvalId!));
  messages.push({ role: "user", content });
}
