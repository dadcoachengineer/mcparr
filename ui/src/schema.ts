// Turns a kind's options JSON Schema (from pydantic) into form fields, and the form back into
// option values, so adding a service kind needs no interface code (PRD section 7).
//
// A field the administrator does not touch is sent exactly as the instance has it (or left out if
// it has none), and so are option keys the form does not know: saving an instance unchanged sends
// back what it had, and never pins today's defaults into config.yaml. A field the instance does
// not set starts empty, its default shown as a hint.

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

// Every field's form value is text; "" means not set. Booleans are "true" or "false"; a choice is
// its index in ``choices``. NONE is an explicit null, for a nullable field whose default is not.
export type FieldValue = string;
export const UNSET = "";
export const NONE = "\u0000none";

// A nullable field whose default is a value can also be set to null, apart from "default".
export function offersNone(field: Field): boolean {
  return field.nullable && field.fallback !== null && field.fallback !== undefined;
}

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

function humanize(name: string): string {
  const words = name.replace(/_/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function fieldsOf(root: JsonSchema): Field[] {
  const required = new Set(root.required ?? []);
  return Object.entries(root.properties ?? {}).map(([name, raw]) => {
    const { schema, nullable } = resolve(raw, root);
    return {
      name,
      // The property's own title; a referenced definition's title names the type, not the field.
      label: raw.title ?? humanize(name),
      description: raw.description ?? schema.description ?? null,
      type: typeOf(schema),
      required: required.has(name),
      nullable,
      choices: schema.enum ?? [],
      fallback: "default" in raw ? raw.default : (schema.default ?? null),
    };
  });
}

function show(field: Field, value: unknown): string {
  if (field.type === "enum") {
    const index = field.choices.findIndex((choice) => choice === value);
    return index < 0 ? UNSET : String(index);
  }
  if (field.type === "boolean") {
    return value === true ? "true" : value === false ? "false" : UNSET;
  }
  if (field.type === "json") {
    return JSON.stringify(value, null, 2);
  }
  return String(value);
}

// The form's starting value: what the instance sets, else not set.
export function initialValue(field: Field, options: Record<string, unknown>): FieldValue {
  if (!(field.name in options)) {
    return UNSET;
  }
  if (options[field.name] === null) {
    return offersNone(field) ? NONE : UNSET;
  }
  return show(field, options[field.name]);
}

// What applies when a field is not set, for the form to show.
export function defaultText(field: Field): string {
  if (field.fallback === null || field.fallback === undefined) {
    return field.nullable ? "not set" : "none";
  }
  if (field.type === "boolean") {
    return field.fallback === true ? "on" : "off";
  }
  return typeof field.fallback === "string" ? field.fallback : JSON.stringify(field.fallback);
}

const INTEGER_TEXT = /^\s*-?\d+\s*$/;
const NUMBER_TEXT = /^\s*-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?\s*$/;

// A value of the form that cannot be sent: ``field`` is the option it is in.
export class FieldError extends Error {
  readonly field: string;

  constructor(message: string, field: string) {
    super(message);
    this.field = field;
  }
}

// Every value of the form that cannot be sent, found in one pass, so that all are marked at once.
export class FieldErrors extends Error {
  readonly errors: FieldError[];

  constructor(errors: FieldError[]) {
    super(errors.map((error) => error.message).join(" "));
    this.errors = errors;
  }
}

// The option values to send: what the instance had for every field left alone, the form's value
// for every field changed; a required field must have one.
export function optionValues(
  fields: Field[],
  values: Record<string, FieldValue>,
  original: Record<string, unknown> = {},
  touched: ReadonlySet<string> = new Set(),
): Record<string, unknown> {
  const known = new Set(fields.map((field) => field.name));
  const result: Record<string, unknown> = Object.fromEntries(
    Object.entries(original).filter(([name]) => !known.has(name)),
  );
  const wrong: FieldError[] = [];
  for (const field of fields) {
    if (!touched.has(field.name) && field.name in original) {
      result[field.name] = original[field.name];
      continue;
    }
    const text = values[field.name] ?? UNSET;
    if (field.type === "string" && text === UNSET && field.required && !field.nullable) {
      if (touched.has(field.name)) {
        // A required text field the administrator emptied is an empty string, not "unset".
        result[field.name] = text;
        continue;
      }
    }
    if (text === NONE) {
      result[field.name] = null;
      continue;
    }
    if (text === UNSET || (field.type !== "string" && text.trim() === "")) {
      if (field.required && field.nullable) {
        result[field.name] = null;
      } else if (field.required) {
        wrong.push(new FieldError(`${field.label} is required`, field.name));
      }
      continue;
    }
    switch (field.type) {
      case "boolean":
        result[field.name] = text === "true";
        break;
      case "enum":
        result[field.name] = field.choices[Number(text)];
        break;
      case "integer":
      case "number": {
        // Decimal text only: Number() also reads "0x10" as 16 and "1e3" as a whole number (#27).
        const integer = field.type === "integer";
        const number = Number(text);
        if (
          !(integer ? INTEGER_TEXT : NUMBER_TEXT).test(text) ||
          !Number.isFinite(number)
        ) {
          wrong.push(
            new FieldError(
              `${field.label} must be a ${integer ? "whole number" : "number"}`,
              field.name,
            ),
          );
          break;
        }
        if (integer && !Number.isSafeInteger(number)) {
          // Past 2^53 a whole number is rounded, so the value sent would not be the one typed.
          wrong.push(new FieldError(`${field.label} is too large to send exactly`, field.name));
          break;
        }
        result[field.name] = number;
        break;
      }
      case "json":
        try {
          result[field.name] = JSON.parse(text) as unknown;
        } catch {
          wrong.push(new FieldError(`${field.label} is not valid JSON`, field.name));
        }
        break;
      default:
        result[field.name] = text;
    }
  }
  if (wrong.length > 0) {
    throw new FieldErrors(wrong);
  }
  return result;
}
