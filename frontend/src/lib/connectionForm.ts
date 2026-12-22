// SPDX-License-Identifier: Apache-2.0
// A connection type's config and secret schemas read as a form's fields. Every type's schemas are flat: text, whole
// numbers and choices. Nothing here validates: the server does, and names the fields it refuses.
import { deref, isObject, type Schema } from "./schemaForm";

export interface ConnectionField {
  name: string;
  label: string;
  hint: string | null;
  required: boolean;
  kind: "text" | "integer" | "choice";
  options: string[]; // a choice's values
  initial: string; // the schema's default, as typed text; a required choice starts on its first value
}

export type FormValues = Record<string, string>;

/** The schema's properties: the required ones first, each group in the schema's order (the order a stored schema
 * comes back in isn't the one it was written in). */
export function fieldsOf(schema: unknown): ConnectionField[] {
  const root: Schema = isObject(schema) ? schema : {};
  const properties = isObject(root.properties) ? root.properties : {};
  const required = new Set(Array.isArray(root.required) ? (root.required as unknown[]) : []);
  const fields = Object.entries(properties).map(([name, raw]): ConnectionField => {
    const s = deref(raw, root);
    const options = Array.isArray(s.enum) ? (s.enum as unknown[]).filter((v): v is string => typeof v === "string") : [];
    const kind = options.length > 0 ? "choice" : s.type === "integer" ? "integer" : "text";
    const given = typeof s.default === "string" || typeof s.default === "number" ? String(s.default) : "";
    return {
      name,
      label: typeof s.title === "string" ? s.title : name,
      hint: typeof s.description === "string" ? s.description : null,
      required: required.has(name),
      kind,
      options,
      initial: given || (kind === "choice" && required.has(name) ? (options[0] ?? "") : ""),
    };
  });
  return [...fields.filter((f) => f.required), ...fields.filter((f) => !f.required)];
}

/** What the form starts with: a stored value where there is one, else the field's initial text. */
export function startValues(fields: ConnectionField[], stored: Record<string, unknown> = {}): FormValues {
  return Object.fromEntries(
    fields.map((f) => {
      const value = stored[f.name];
      return [f.name, typeof value === "string" || typeof value === "number" ? String(value) : f.initial];
    }),
  );
}

/** What is sent: each filled field, a whole number as a number; an empty field is left out. */
export function sentValues(fields: ConnectionField[], values: FormValues): Record<string, string | number> {
  const out: Record<string, string | number> = {};
  for (const f of fields) {
    const typed = (values[f.name] ?? "").trim();
    if (typed === "") continue;
    out[f.name] = f.kind === "integer" && /^-?\d+$/.test(typed) ? Number(typed) : typed;
  }
  return out;
}

/** A connection's config in a few words, for its row: its required values, in the schema's order. */
export function summary(fields: ConnectionField[], config: Record<string, unknown>, shown: (field: string, value: string) => string): string {
  return fields
    .filter((f) => f.required && (typeof config[f.name] === "string" || typeof config[f.name] === "number"))
    .map((f) => shown(f.name, String(config[f.name])))
    .join(" · ");
}
