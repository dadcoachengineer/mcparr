// Turns a kind's options JSON Schema (from pydantic) into form fields, and the form's text back
// into option values, so adding a service kind needs no interface code (PRD section 7).

import type { JsonSchema } from "./api";

export type FieldType = "string" | "integer" | "number" | "boolean" | "enum" | "json";

export interface Field {
  name: string;
  label: string;
  description: string | null;
  type: FieldType;
  required: boolean;
  nullable: boolean;
  choices: unknown[];
  fallback: unknown;
}

export type FieldValue = string | boolean;

function resolve(schema: JsonSchema, root: JsonSchema): { schema: JsonSchema; nullable: boolean } {
  let current = schema;
  let nullable = false;
  for (let depth = 0; depth < 8; depth += 1) {
    if (current.$ref !== undefined) {
      const name = current.$ref.replace(/^#\/\$defs\//, "");
      const target = root.$defs?.[name];
      if (target === undefined) {
        break;
      }
      current = { ...target, ...withoutRef(current) };
    } else if (current.anyOf !== undefined) {
      const branches = current.anyOf.filter((branch) => branch.type !== "null");
      nullable = nullable || branches.length < current.anyOf.length;
      if (branches.length !== 1 || branches[0] === undefined) {
        break;
      }
      current = { ...branches[0], ...withoutCombinators(current) };
    } else if (current.allOf?.length === 1 && current.allOf[0] !== undefined) {
      current = { ...current.allOf[0], ...withoutCombinators(current) };
    } else {
      break;
    }
  }
  return { schema: current, nullable };
}

function withoutRef(schema: JsonSchema): JsonSchema {
  const { $ref: _ref, ...rest } = schema;
  return rest;
}

function withoutCombinators(schema: JsonSchema): JsonSchema {
  const { anyOf: _any, allOf: _all, ...rest } = schema;
  return rest;
}

function typeOf(schema: JsonSchema): FieldType {
  if (schema.enum !== undefined) {
    return "enum";
  }
  switch (schema.type) {
    case "string":
    case "integer":
    case "number":
    case "boolean":
      return schema.type;
    default:
      return "json";
  }
}

export function fieldsOf(root: JsonSchema): Field[] {
  const required = new Set(root.required ?? []);
  return Object.entries(root.properties ?? {}).map(([name, raw]) => {
    const { schema, nullable } = resolve(raw, root);
    return {
      name,
      label: schema.title ?? raw.title ?? name,
      description: schema.description ?? raw.description ?? null,
      type: typeOf(schema),
      required: required.has(name),
      nullable,
      choices: schema.enum ?? [],
      fallback: raw.default ?? schema.default ?? null,
    };
  });
}

// The form's starting text for a field: the instance's value, else the schema's default.
export function initialValue(field: Field, value: unknown): FieldValue {
  const source = value === undefined ? field.fallback : value;
  switch (field.type) {
    case "boolean":
      return source === true;
    case "json":
      return source === null || source === undefined ? "" : JSON.stringify(source, null, 2);
    case "enum":
      return String(Math.max(0, field.choices.findIndex((choice) => choice === source)));
    default:
      return source === null || source === undefined ? "" : String(source);
  }
}

export class FieldError extends Error {}

// The option values to send; an empty optional field is left out, so its default applies.
export function optionValues(
  fields: Field[],
  values: Record<string, FieldValue>,
): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const field of fields) {
    const value = values[field.name];
    if (typeof value === "boolean") {
      result[field.name] = value;
      continue;
    }
    const text = value ?? "";
    if (field.type === "enum") {
      result[field.name] = field.choices[Number(text)] ?? field.choices[0];
      continue;
    }
    if (text.trim() === "") {
      if (field.required && field.type !== "string") {
        throw new FieldError(`${field.label} is required`);
      }
      if (field.type === "string" && !field.nullable) {
        result[field.name] = text;
      } else if (field.nullable && field.required) {
        result[field.name] = null;
      }
      continue;
    }
    if (field.type === "integer" || field.type === "number") {
      const number = Number(text);
      if (!Number.isFinite(number) || (field.type === "integer" && !Number.isInteger(number))) {
        const kind = field.type === "integer" ? "whole number" : "number";
        throw new FieldError(`${field.label} must be a ${kind}`);
      }
      result[field.name] = number;
    } else if (field.type === "json") {
      try {
        result[field.name] = JSON.parse(text) as unknown;
      } catch {
        throw new FieldError(`${field.label} is not valid JSON`);
      }
    } else {
      result[field.name] = text;
    }
  }
  return result;
}
