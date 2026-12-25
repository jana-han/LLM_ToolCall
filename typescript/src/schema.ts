/** Tools defined by a raw JSON Schema. Needs the `ajv` package. */
import { Ajv2020 } from "ajv/dist/2020.js";
import { ConfigurationError } from "./errors.ts";
import {
  invalidArguments,
  type JsonSchema,
  jsonObject,
  Tool,
  type ToolSettings,
  type Validated,
} from "./tool.ts";
import type { JsonObject, ToolContext } from "./types.ts";

export function defineRawTool(
  options: ToolSettings<JsonObject> & {
    inputSchema: Record<string, unknown>;
    run: (args: JsonObject, ctx: ToolContext) => unknown;
  },
): Tool {
  const { inputSchema, run, ...settings } = options;
  const { $schema: _, $id: __, ...schema } = structuredClone(inputSchema);
  if (schema.type !== "object") {
    throw new ConfigurationError(`${settings.name}: the input schema must be an object`);
  }
  if (refs(schema).some((ref) => !ref.startsWith("#"))) {
    throw new ConfigurationError(`${settings.name}: external $ref is not allowed`);
  }
  const ajv = new Ajv2020({ strict: false, allErrors: false, validateFormats: false });
  let matches: ReturnType<typeof ajv.compile>;
  try {
    matches = ajv.compile(schema);
  } catch {
    throw new ConfigurationError(`${settings.name}: invalid schema`);
  }
  const validate = (raw: unknown): Validated => {
    const canonical = jsonObject(raw);
    if (!matches(canonical)) {
      throw invalidArguments(
        (matches.errors ?? []).map(
          (e) => `${e.instancePath.slice(1).replaceAll("/", ".") || "arguments"}: ${e.message}`,
        ),
      );
    }
    return { canonical, values: structuredClone(canonical) };
  };
  return new Tool(settings, schema as JsonSchema, validate, run);
}

function refs(node: unknown): string[] {
  if (Array.isArray(node)) return node.flatMap(refs);
  if (typeof node !== "object" || node === null) return [];
  return Object.entries(node).flatMap(([key, value]) =>
    (key === "$ref" || key === "$dynamicRef") && typeof value === "string" ? [value] : refs(value),
  );
}
