/**
 * Provider formats in, provider formats out. No provider SDK is imported.
 *
 * Each `run*` function takes the provider's response, runs its tool calls and returns a turn, or
 * `undefined` when the model asked for no tools, which normally means it is finished. Append
 * `turn.messages` to the conversation, after the assistant's own message.
 */
import { ConfigurationError } from "./errors.ts";
import type { ProposedCall, Session } from "./gateway.ts";
import type { JsonSchema, Tool } from "./tool.ts";
import type { ToolResult } from "./types.ts";

/** The model stopped early, so its tool calls may be cut off and were not run. */
export class IncompleteResponse extends Error {
  override readonly name = "IncompleteResponse";
}

export interface ToolTurn<Message> {
  results: ToolResult[];
  /** Results that are waiting for a person's approval. */
  pending: ToolResult[];
  messages: Message[];
}

async function turn<M>(
  session: Session,
  calls: ProposedCall[],
  render: (results: ToolResult[]) => M[],
): Promise<ToolTurn<M>> {
  const results = await session.callMany(calls);
  const pending = results.filter((r) => r.status === "approval_required");
  return { results, pending, messages: render(results) };
}

// -- Anthropic Messages API ------------------------------------------------------------------

export interface AnthropicTool {
  name: string;
  description: string;
  input_schema: JsonSchema;
  strict?: boolean;
  defer_loading?: boolean;
}
export interface AnthropicToolMessage {
  role: "user";
  content: { type: "tool_result"; tool_use_id: string; content: string; is_error: boolean }[];
}

/**
 * Definitions for `client.messages.create({ tools })`. `defer` names tools to load on demand; also
 * add Anthropic's tool-search tool to the list.
 */
export function anthropicTools(
  tools: Iterable<Tool>,
  options: { strict?: boolean; defer?: readonly string[] } = {},
): AnthropicTool[] {
  return [...tools].map((tool) => {
    const { name, description, inputSchema } = tool.definition();
    return {
      name,
      description,
      input_schema: inputSchema,
      ...(options.strict && { strict: true }),
      ...(options.defer?.includes(name) && { defer_loading: true }),
    };
  });
}

interface AnthropicResponse {
  content: readonly object[];
  stop_reason: string | null;
}

/** The `tool_use` blocks of a Messages API response, without running them. */
export function anthropicCalls(message: AnthropicResponse): ProposedCall[] {
  const blocks = (message.content as any[]).filter((b) => b.type === "tool_use");
  if (blocks.length && message.stop_reason !== "tool_use") {
    throw new IncompleteResponse(`stop_reason is ${message.stop_reason}`);
  }
  return blocks.map((b) => ({ name: b.name, args: b.input, callId: b.id }));
}

/** Run the `tool_use` blocks of a Messages API response. */
export async function runAnthropic(
  session: Session,
  message: AnthropicResponse,
): Promise<ToolTurn<AnthropicToolMessage> | undefined> {
  const calls = anthropicCalls(message);
  if (!calls.length) return undefined;
  // All results go back in one user message, which the API needs for parallel calls.
  return turn(session, calls, (results) => [
    {
      role: "user",
      content: results.map((r) => ({
        type: "tool_result",
        tool_use_id: r.callId,
        content: r.toModelText(),
        is_error: r.isError,
      })),
    },
  ]);
}

// -- OpenAI Chat Completions (and compatible servers) ----------------------------------------

export interface OpenAIChatTool {
  type: "function";
  function: { name: string; description: string; parameters: JsonSchema };
}
export interface OpenAIChatToolMessage {
  role: "tool";
  tool_call_id: string;
  content: string;
}

/** Definitions for `client.chat.completions.create({ tools })`. */
export function openaiChatTools(tools: Iterable<Tool>): OpenAIChatTool[] {
  return [...tools].map((tool) => {
    const { name, description, inputSchema } = tool.definition();
    return { type: "function", function: { name, description, parameters: inputSchema } };
  });
}

/** The tool calls in the first choice of a chat completion, without running them. */
export function openaiChatCalls(completion: { choices: readonly object[] }): ProposedCall[] {
  const choice = completion.choices[0] as any;
  const toolCalls: any[] = choice?.message?.tool_calls ?? [];
  // Some compatible servers report "stop" alongside complete tool calls.
  if (toolCalls.length && !["tool_calls", "stop"].includes(choice.finish_reason)) {
    throw new IncompleteResponse(`finish_reason is ${choice.finish_reason}`);
  }
  return toolCalls.map((c) => ({
    name: c.function?.name ?? "",
    args: c.function?.arguments,
    callId: c.id,
  }));
}

/** Run the tool calls in the first choice of a chat completion. */
export async function runOpenAIChat(
  session: Session,
  completion: { choices: readonly object[] },
): Promise<ToolTurn<OpenAIChatToolMessage> | undefined> {
  const calls = openaiChatCalls(completion);
  if (!calls.length) return undefined;
  return turn(session, calls, (results) =>
    results.map((r) => ({ role: "tool", tool_call_id: r.callId, content: r.toModelText() })),
  );
}

// -- OpenAI Responses API --------------------------------------------------------------------

export interface OpenAIResponsesTool {
  type: "function";
  name: string;
  description: string;
  parameters: JsonSchema;
  strict: false;
}
export interface OpenAIFunctionOutput {
  type: "function_call_output";
  call_id: string;
  output: string;
}

/**
 * Definitions for `client.responses.create({ tools })`. `strict` is off because strict mode has no
 * optional parameters. The gateway validates.
 */
export function openaiResponsesTools(tools: Iterable<Tool>): OpenAIResponsesTool[] {
  return [...tools].map((tool) => {
    const { name, description, inputSchema } = tool.definition();
    return { type: "function", name, description, parameters: inputSchema, strict: false };
  });
}

interface OpenAIResponse {
  output: readonly object[];
  status?: string | null;
}

/** The `function_call` items of a Responses API response, without running them. */
export function openaiResponsesCalls(response: OpenAIResponse): ProposedCall[] {
  const items = (response.output as any[]).filter((i) => i.type === "function_call");
  if (items.length && response.status !== "completed") {
    throw new IncompleteResponse(`status is ${response.status}`);
  }
  return items.map((i) => ({ name: i.name, args: i.arguments, callId: i.call_id }));
}

/** Run the `function_call` items of a Responses API response. */
export async function runOpenAIResponses(
  session: Session,
  response: OpenAIResponse,
): Promise<ToolTurn<OpenAIFunctionOutput> | undefined> {
  const calls = openaiResponsesCalls(response);
  if (!calls.length) return undefined;
  return turn(session, calls, (results) =>
    results.map((r) => ({
      type: "function_call_output",
      call_id: r.callId,
      output: r.toModelText(),
    })),
  );
}

// -- Vercel AI SDK ---------------------------------------------------------------------------

export interface AiSdkTool {
  description: string;
  inputSchema: {
    "~standard": {
      version: 1;
      vendor: string;
      validate: (value: unknown) => { value: any };
      jsonSchema: { input: () => JsonSchema; output: () => JsonSchema };
    };
  };
  execute: (input: any, options: { toolCallId: string }) => Promise<string>;
}

/**
 * The session's tools for `generateText({ tools })` and the rest of the Vercel AI SDK, version 6 or
 * later. Each call runs through every control and returns the text for the model. Give names to
 * pick some.
 */
export function aiSdkTools(session: Session, ...names: string[]): Record<string, AiSdkTool> {
  const unknown = names.find((name) => !session.gateway.registry.get(name));
  if (unknown !== undefined) throw new ConfigurationError(`No tool ${unknown}`);
  const picked = session.tools().filter((t) => !names.length || names.includes(t.name));
  return Object.fromEntries(
    picked.map((tool) => {
      const { name, description, inputSchema } = tool.definition();
      const schema = () => inputSchema;
      const standard = {
        version: 1 as const,
        vendor: "llm-toolcall",
        // The gateway validates, so that a refused call is counted and audited.
        validate: (value: unknown) => ({ value }),
        jsonSchema: { input: schema, output: schema },
      };
      const execute: AiSdkTool["execute"] = async (input, { toolCallId }) =>
        (await session.call(name, input, { callId: toolCallId })).toModelText();
      return [name, { description, inputSchema: { "~standard": standard }, execute }];
    }),
  );
}
