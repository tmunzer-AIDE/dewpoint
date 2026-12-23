// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import { detailRows, shortId, target, who } from "./audit";

it("names who did it: their email, System when nobody did, the start of an id whose account is gone", () => {
  expect(who({ actor_id: "6a1f6c34-6e8e-4b35-9a4c-1f0b8f1f2c11", actor_email: "ana@example.com" })).toBe("ana@example.com");
  expect(who({ actor_id: null, actor_email: null })).toBe("System");
  expect(who({ actor_id: "6a1f6c34-6e8e-4b35-9a4c-1f0b8f1f2c11", actor_email: null })).toBe("6a1f6c34…");
});

it("says what it was done to: the type and the start of the id, a short id whole, a dash for neither", () => {
  expect(target({ target_type: "workflow", target_id: "6a1f6c34-6e8e-4b35-9a4c-1f0b8f1f2c11" })).toBe("workflow 6a1f6c34…");
  expect(target({ target_type: "tenant", target_id: "acme" })).toBe("tenant acme");
  expect(target({ target_type: "", target_id: "" })).toBe("—");
  expect(shortId("123456789012")).toBe("123456789012");
});

it("turns details into rows of text by key: a string as it is, anything else as JSON", () => {
  expect(detailRows({ was: 30, role: "viewer", fields: ["name", "enabled"], nested: { a: null } })).toEqual([
    ["fields", '["name","enabled"]'],
    ["nested", '{"a":null}'],
    ["role", "viewer"],
    ["was", "30"],
  ]);
  expect(detailRows({})).toEqual([]);
});
