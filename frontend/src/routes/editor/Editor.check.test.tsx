// SPDX-License-Identifier: Apache-2.0
// The draft's check and its problems.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { idKey } from "../../lib/graph";
import { BASE, WORKFLOW, addTransform, answers, confirmPublish, draftWith, invalid, json, sent, show, steps, valid, setUp } from "./editorHarness";

let role = "editor";
beforeEach(() => {
  role = "editor";
});
setUp(() => role);

const checks = () => sent.filter((r) => r.path.endsWith("/validate")).length;

it("says it's checking before the first answer, never No problems", async () => {
  let answer: ((r: Response) => void) | undefined;
  answers.set(`POST ${BASE}/validate`, () => new Promise<Response>((r) => (answer = r)));
  await show();
  expect(screen.getByRole("button", { name: "Checking…" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "No problems" })).toBeNull();
  await vi.waitFor(() => expect(answer).toBeDefined());
  answer!(json(valid(1)));
  expect(await screen.findByRole("button", { name: "No problems" })).toBeTruthy();
});

it("checks the saved revision once a save settles, and counts its problems on the steps", async () => {
  answers.set(`POST ${BASE}/validate`, () => json(invalid(2, "x")));
  await show();
  await addTransform();
  expect(await screen.findByRole("button", { name: "Problems · 1" }, { timeout: 3000 })).toBeTruthy();
  expect(steps().dataset.problems).toBe("1");
});

it("calls an answer for an older revision stale, and never paints it on the steps", async () => {
  answers.set(`POST ${BASE}/validate`, () => json(invalid(1, "x"))); // even after the save made revision 2
  await show();
  await screen.findByRole("button", { name: "Problems · 1" }); // revision 1, on the screen: current
  expect(steps().dataset.problems).toBe("1");
  await addTransform();
  await screen.findByText("Saved · not published", {}, { timeout: 3000 });
  await vi.waitFor(() => expect(checks()).toBe(2));
  expect(screen.getByRole("button", { name: "Problems · 1, before your edits" })).toBeTruthy();
  expect(steps().dataset.problems).toBe("0");
});

it("says when a check failed, and checks again when asked", async () => {
  answers.set(`POST ${BASE}/validate`, () => json({ error: "http_error" }, 500));
  await show();
  await userEvent.click(await screen.findByRole("button", { name: "Check failed" }));
  answers.set(`POST ${BASE}/validate`, () => json(valid(1)));
  const panel = screen.getByRole("complementary", { name: "Problems" });
  await userEvent.click(within(panel).getByRole("button", { name: "Check again" }));
  expect(await screen.findByRole("button", { name: "No problems" })).toBeTruthy();
});

it("offers a viewer no checks", async () => {
  role = "viewer";
  await show();
  expect(screen.queryByRole("button", { name: /Problems|Check|Not checked/ })).toBeNull();
  expect(checks()).toBe(0);
});

it("finds a step whose id the draft spells otherwise by the server's canonical id (the owner's review of M3)", async () => {
  const UPPER = "0B6C2F1E-1D1E-4C1E-8E1E-1E1E1E1E1E0A";
  const draft = { graph_format: 1, nodes: [{ id: UPPER, key: "transform", type: "flow.transform@1", position: { x: 0, y: 140 } }], edges: [] };
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft }));
  answers.set(`POST ${BASE}/validate`, () => json(invalid(1, UPPER.toLowerCase())));
  await show();
  await screen.findByRole("button", { name: "Problems · 1" });
  expect(steps().dataset.problemSteps).toBe(UPPER.toLowerCase()); // keyed as the canvas looks it up (`idKey`)
  await userEvent.click(screen.getByRole("button", { name: "transform" })); // its panel lists the problem
  const panel = screen.getByRole("complementary", { name: "transform" });
  expect(panel.textContent).toContain("fields needs at least one entry");
  await userEvent.click(screen.getByRole("button", { name: "Problems · 1" }));
  expect(within(screen.getByRole("complementary", { name: "Problems" })).getByRole("button", { name: "Go to transform" })).toBeTruthy();
});

it("shows what only publish checks, in the problems panel, marked", async () => {
  answers.set(`POST ${BASE}/publish`, () =>
    json({ error: "invalid", diagnostics: [{ code: "connection.unknown", message: "That connection doesn't exist.", node: null, field: null, fix: null, severity: "error" }] }, 422));
  await show();
  await confirmPublish(1);
  const panel = await screen.findByRole("complementary", { name: "Problems" });
  expect(within(panel).getByRole("region", { name: "Found at publish" }).textContent).toContain("That connection doesn't exist.");
});

it("keeps an older draft's publish findings out of the current problems", async () => {
  // The owner's case: a clean check of revision 2 must not show revision 1's publish errors as current.
  answers.set(`POST ${BASE}/publish`, () =>
    json({ error: "invalid", diagnostics: [{ code: "connection.unknown", message: "That connection doesn't exist.", node: "x", field: null, fix: null, severity: "error" }] }, 422));
  await show();
  await confirmPublish(1);
  expect(await screen.findByRole("button", { name: "Problems · 1" })).toBeTruthy(); // current: revision 1, no edits
  expect(steps().dataset.problems).toBe("1");
  answers.set(`POST ${BASE}/validate`, () => json(valid(2)));
  await addTransform();
  expect(screen.getByRole("button", { name: "Not checked since your edits" })).toBeTruthy(); // pending: revision 1 still
  expect(steps().dataset.problems).toBe("0");
  expect(await screen.findByRole("button", { name: "No problems" }, { timeout: 3000 })).toBeTruthy();
  const panel = screen.getByRole("complementary", { name: "Problems" });
  expect(within(panel).getByRole("region", { name: "Found at publish" }).textContent).toContain("before your latest edits");
});

// The steps a check says may not run.
it("tells the canvas the steps the current check says may not run", async () => {
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: draftWith("a", "b") }));
  answers.set(`POST ${BASE}/validate`, () =>
    json({ draft_revision: 1, valid: true, diagnostics: [], expressions: [], conditional_steps: ["id-b"] }));
  await show();
  const canvas = await screen.findByRole("group", { name: "Workflow steps" });
  await vi.waitFor(() => expect(canvas.dataset.conditional).toBe(idKey("id-b")));
});
