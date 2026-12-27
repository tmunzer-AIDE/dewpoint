// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import { canEdit, canPublish, notPortable, portableHint, since } from "./workflows";

it("lets editors and above edit and publish, as the API's role sets do", () => {
  for (const role of ["owner", "admin", "editor"]) expect([canEdit(role), canPublish(role)]).toEqual([true, true]);
  for (const role of ["operator", "viewer", null, undefined]) expect([canEdit(role), canPublish(role)]).toEqual([false, false]);
});

it("says how long ago, in words, then as a date", () => {
  const now = Date.parse("2026-10-06T12:00:00Z");
  expect(since("2026-10-06T11:59:40Z", now)).toBe("just now");
  expect(since("2026-10-06T11:48:00Z", now)).toBe("12 min ago");
  expect(since("2026-10-06T09:00:00Z", now)).toBe("3 h ago");
  expect(since("2026-10-05T09:00:00Z", now)).toBe("yesterday");
  expect(since("2026-09-30T09:00:00Z", now)).toMatch(/30 Sept?/);
});

it("says why a workflow isn't portable, naming its steps when it can", () => {
  const problems = [
    { reason: "unknown_type", binding: null, node: "n1", field: null },
    { reason: "unexpected_value", binding: null, node: "n2", field: "/connection" },
    { reason: "unexpected_value", binding: null, node: null, field: "/settings/failure_handler" },
  ];
  expect(notPortable(problems)).toBe(
    "it has steps of a type this server doesn't know, and something other than an id where a connection or workflow goes",
  );
  expect(notPortable(problems, (id) => ({ n1: "odd", n2: "call" })[id] ?? id)).toBe(
    "it has steps of a type this server doesn't know (odd), and something other than an id where a connection or workflow goes (call, the failure handler)",
  );
});

it("says when a workflow holds a sensitive value written into it, never the value (ledger M25)", () => {
  const problems = [{ reason: "sensitive_literal", binding: null, node: "n1", field: "/token" }];
  expect(notPortable(problems)).toBe("it has a sensitive value written into a step");
  expect(notPortable(problems, () => "send")).toBe("it has a sensitive value written into a step (send)");
});

it("says when a workflow couldn't be looked through for sensitive values, naming the place", () => {
  const at = (node: string | null, field: string) => [{ reason: "sensitive_unchecked", binding: null, node, field }];
  const text = "it has values that couldn't be checked for sensitive fields";
  expect(notPortable(at("n1", "/assignments"))).toBe(text);
  expect(notPortable(at("n1", "/assignments"), () => "set")).toBe(`${text} (set)`);
  expect(notPortable(at(null, "/settings/vars_schema"), (id) => id)).toBe(`${text} (the variables' schema)`);
  expect(notPortable(at(null, "/settings/input_schema"), (id) => id)).toBe(`${text} (the input schema)`);
});

it("names an output, a CSV column and the failure handler as what they are", () => {
  const said = (field: string | null) => notPortable([{ reason: "sensitive_literal", binding: null, node: null, field }], (id) => id);
  const named = (what: string) => `it has a sensitive value written into a step (${what})`;
  expect(said("/settings/outputs/total")).toBe(named("the workflow's output total"));
  expect(said("/settings/outputs/a~1b~0c/deeper/0")).toBe(named("the workflow's output a/b~c"));
  // The field counts columns from 0, a person from 1.
  expect(said("/settings/csv/columns/0/default")).toBe(named("the CSV column 1"));
  expect(said("/settings/csv/columns/11")).toBe(named("the CSV column 12"));
  expect(said("/settings/failure_handler")).toBe(named("the failure handler"));
});

it("still says something of a reason it doesn't know, and leaves it out beside one it does", () => {
  const unknown = { reason: "brand_new", binding: null, node: "n1", field: null };
  expect(notPortable([unknown])).toBe("it can't be exported as it is");
  expect(notPortable([unknown], (id) => id)).toBe("it can't be exported as it is");
  expect(notPortable([unknown, { ...unknown, reason: "duplicate_node" }])).toBe("it has two steps sharing an id");
});

it("says a start form's field's name is too long to carry its connection, and how long a name exports (#142)", () => {
  const name = "n".repeat(138);
  const problems = [{ reason: "name_too_long", binding: null, node: null, field: `/settings/input_schema/properties/${name}/x-dewpoint-picker/connection` }];
  expect(notPortable(problems)).toBe("it has a field whose name is too long to carry its connection");
  expect(notPortable(problems, (id) => id)).toBe(`it has a field whose name is too long to carry its connection (the start form's field ${name})`);
  expect(portableHint(problems)).toBe("A name of 137 characters or fewer exports.");
  expect(portableHint([{ reason: "unknown_type", binding: null, node: "n1", field: null }])).toBeNull();
});

it("names a start form's field for a picker's site, the failure handler for the settings' other (the 4f-3 design §5.9)", () => {
  const problems = [
    { reason: "unexpected_value", binding: null, node: null, field: "/settings/input_schema/properties/site/x-dewpoint-picker/connection" },
    { reason: "unexpected_value", binding: null, node: null, field: "/settings/failure_handler" },
  ];
  expect(notPortable(problems, (id) => id)).toBe(
    "it has something other than an id where a connection or workflow goes (the start form's field site, the failure handler)",
  );
});
