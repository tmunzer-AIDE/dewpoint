// SPDX-License-Identifier: Apache-2.0
// The canvas, its keys and a step's panel: adding, deleting, placing, undo and redo.
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import type { GraphDoc } from "../../lib/workflows";
import { typeWith } from "../../test/madeUpTypes";
import { DELAY } from "../../test/nodeTypes";
import { BASE, ROUTER, TYPES, WORKFLOW, addTransform, answers, at, drawn, json, oneStep, routed, show, stepConfig, steps, version, withTwoSteps, setUp } from "./editorHarness";

let role = "editor";
beforeEach(() => {
  role = "editor";
});
setUp(() => role);

it("heads the editor with the way back and the workflow's name", async () => {
  await show();
  expect(screen.getByRole("link", { name: "Workflows" })).toBeTruthy();
  expect(screen.getByRole("heading", { level: 1, name: "Nightly" })).toBeTruthy();
});

it("adds a first step from the start card, then one after it, through the picker", async () => {
  await show();
  await userEvent.click(screen.getByRole("button", { name: "Add the first step" }));
  await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
  await userEvent.click(await screen.findByRole("button", { name: "after transform" }));
  await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
  expect(screen.getByRole("button", { name: "transform_2" })).toBeTruthy();
});

it("lays the toolbar out as 1c: the state beside the name, Add step first among the actions, Publish last", async () => {
  await show();
  await screen.findByRole("button", { name: "Publish v1" });
  const follows = (a: Node, b: Node) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
  const name = screen.getByRole("heading", { level: 1, name: "Nightly" });
  const state = screen.getByText(/^Saved/);
  const buttons = [...name.parentElement!.querySelectorAll("button")];
  expect(follows(name, state) && follows(state, buttons[0]!)).toBe(true);
  expect(buttons[0]!.textContent).toMatch(/Add step/);
  expect(buttons.at(-1)!.textContent).toBe("Publish v1");
});

it("offers a viewer no Add step", async () => {
  role = "viewer";
  await show();
  expect(screen.queryByRole("button", { name: /Add step/ })).toBeNull();
});

it("deletes the focused step with Delete, after asking, and heals the chain in words", async () => {
  await withTwoSteps();
  screen.getByRole("button", { name: "transform" }).focus();
  await userEvent.keyboard("{Delete}");
  const ask = screen.getByRole("dialog", { name: "Delete a step" });
  expect(ask.textContent).toContain("transform and its edges are deleted.");
  await userEvent.click(within(ask).getByRole("button", { name: "Delete" }));
  expect(screen.queryByRole("button", { name: "transform" })).toBeNull();
  expect(screen.getByRole("button", { name: "transform_2" })).toBeTruthy();
});

it("opens the picker after the focused step with A, and undoes and redoes", async () => {
  await withTwoSteps();
  screen.getByRole("button", { name: "transform_2" }).focus();
  await userEvent.keyboard("a");
  expect(screen.getByRole("dialog", { name: "Add a step" })).toBeTruthy();
  await userEvent.keyboard("{Escape}");
  screen.getByRole("button", { name: "transform_2" }).focus();
  await userEvent.keyboard("{Control>}z{/Control}");
  expect(screen.queryByRole("button", { name: "transform_2" })).toBeNull();
  // Focus moved to the step before it by itself (the owner's review of M3): redo is heard without repairing it.
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "transform" })));
  await userEvent.keyboard("{Control>}{Shift>}z{/Shift}{/Control}");
  expect(screen.getByRole("button", { name: "transform_2" })).toBeTruthy();
});

it("opens a step's panel on Enter, its heading focused, and Escape gives focus back to the step", async () => {
  await withTwoSteps();
  const step = screen.getByRole("button", { name: "transform_2" });
  step.focus();
  await userEvent.keyboard("{Enter}");
  const panel = screen.getByRole("complementary", { name: "transform_2" });
  expect(document.activeElement).toBe(within(panel).getByRole("heading", { name: "transform_2" }));
  expect(panel.textContent).toContain("Transform · flow.transform@1");
  await userEvent.keyboard("{Escape}");
  expect(screen.queryByRole("complementary")).toBeNull();
  expect(document.activeElement).toBe(step);
});

it("places a step where a single pointer clicks, never by dragging (WCAG 2.5.7)", async () => {
  await withTwoSteps();
  await userEvent.click(screen.getByRole("button", { name: "transform" })); // its panel
  await userEvent.click(screen.getByRole("button", { name: "Place on the canvas…" }));
  expect(screen.getByText("Click an empty place on the canvas to put transform there.")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "place here" }));
  expect(at("transform")).toEqual({ x: 400 - 130, y: 300 - 32 }); // centred on the click
  expect(screen.queryByText(/Click an empty place/)).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "transform" }));
});

it("stops placing on Escape, leaving the step where it was", async () => {
  await withTwoSteps();
  const before = at("transform");
  await userEvent.click(screen.getByRole("button", { name: "transform" }));
  await userEvent.click(screen.getByRole("button", { name: "Place on the canvas…" }));
  await userEvent.keyboard("{Escape}");
  expect(screen.queryByText(/Click an empty place/)).toBeNull();
  expect(screen.queryByRole("button", { name: "place here" })).toBeNull();
  expect(at("transform")).toEqual(before);
});

it("moves a step 20 px a click from its panel", async () => {
  await withTwoSteps();
  const before = at("transform")!;
  await userEvent.click(screen.getByRole("button", { name: "transform" }));
  await userEvent.click(screen.getByRole("button", { name: "Move transform right" }));
  await userEvent.click(screen.getByRole("button", { name: "Move transform down" }));
  expect(at("transform")).toEqual({ x: before.x! + 20, y: before.y! + 20 });
});

it("keeps focus in the editor through undo and redo, never repairing it by hand (the owner's review of M3)", async () => {
  await withTwoSteps();
  const second = screen.getByRole("button", { name: "transform_2" });
  await vi.waitFor(() => expect(document.activeElement).toBe(second)); // the step just added has focus
  await userEvent.keyboard("{Control>}z{/Control}"); // its addition undone: its card is gone
  expect(screen.queryByRole("button", { name: "transform_2" })).toBeNull();
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "transform" })));
  await userEvent.keyboard("{Control>}z{/Control}"); // and the first: focus falls back to the start card
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Start" })));
  await userEvent.keyboard("{Control>}{Shift>}z{/Shift}{/Control}");
  await userEvent.keyboard("{Control>}{Shift>}z{/Shift}{/Control}"); // both redone, the keys still heard
  expect(screen.getByRole("button", { name: "transform_2" })).toBeTruthy();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Start" })); // it survived: focus stays
});

it("closes a step's panel when undo removes its step, and gives focus to what remains", async () => {
  await withTwoSteps();
  await userEvent.click(screen.getByRole("button", { name: "transform_2" })); // its panel, its heading focused
  await userEvent.keyboard("{Control>}z{/Control}");
  expect(screen.queryByRole("complementary")).toBeNull();
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "transform" })));
});

it("offers each of a step's + in its panel, at full size, opening the picker as the + does (WCAG 2.5.8)", async () => {
  await withTwoSteps();
  await userEvent.click(screen.getByRole("button", { name: "transform" }));
  const adds = () => within(screen.getByRole("complementary", { name: "transform" })).getByRole("group", { name: "Add a step" });
  expect(within(adds()).getAllByRole("button").map((b) => b.textContent)).toEqual([
    "Insert a step before transform",
    "Insert a step between transform and transform_2",
  ]);
  await userEvent.click(within(adds()).getByRole("button", { name: "Insert a step between transform and transform_2" }));
  await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
  const doc = drawn.at(-1)!.doc;
  const keyOf = (id: string) => doc.nodes!.find((n) => n.id === id)!.key;
  expect(doc.edges!.map((e) => `${keyOf(e.from.node)}->${keyOf(e.to.node)}`).sort()).toEqual(["transform->transform_3", "transform_3->transform_2"]);
  await userEvent.click(screen.getByRole("button", { name: "transform_2" }));
  expect(within(screen.getByRole("complementary", { name: "transform_2" })).getByRole("group", { name: "Add a step" }).textContent).toBe("Add a step after transform_2");
});

it("leaves focus in a step's panel when undo keeps its step", async () => {
  await withTwoSteps();
  await userEvent.click(screen.getByRole("button", { name: "transform" })); // the first step's panel
  const heading = within(screen.getByRole("complementary", { name: "transform" })).getByRole("heading", { name: "transform" });
  await vi.waitFor(() => expect(document.activeElement).toBe(heading));
  await userEvent.keyboard("{Control>}z{/Control}"); // the second step's addition undone; transform stays
  expect(screen.getByRole("complementary", { name: "transform" })).toBeTruthy();
  expect(document.activeElement).toBe(heading);
});

it("makes a field's typing one undo step", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", {}) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  const drawer = screen.getByRole("complementary", { name: "wait" });
  expect(within(drawer).getByRole("tab", { name: "Setup" }).getAttribute("aria-selected")).toBe("true");
  await userEvent.type(within(drawer).getByLabelText("Duration, in seconds"), "120");
  expect(stepConfig("wait")).toEqual({ duration_s: 120 });
  await userEvent.click(within(drawer).getByRole("heading", { name: "wait" })); // focus leaves the field
  await userEvent.keyboard("{Control>}z{/Control}");
  expect(stepConfig("wait")).toEqual({}); // the whole field's typing, in one step
});

it("keeps an unknown type's settings as they are", async () => {
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.thing@1", { secret: "s3cr3t" }, "x") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "x" }));
  const drawer = screen.getByRole("complementary", { name: "x" });
  expect(drawer.textContent).toContain("This server doesn't know this step's type, so its settings can't be shown. They're kept as they are.");
  expect(drawer.textContent).not.toContain("s3cr3t");
  expect(stepConfig("x")).toEqual({ secret: "s3cr3t" });
});

it("shows a step's settings read only to a viewer", async () => {
  role = "viewer";
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  expect(screen.getByLabelText<HTMLInputElement>("Duration, in seconds").disabled).toBe(true);
});

it("opens on Options when the type requires nothing", async () => {
  const note = typeWith({ type: "object", properties: { note: { type: "string", title: "Note" } } }, { ref: "acme.note@1", type: "acme.note", title: "Note" });
  answers.set("GET /api/v1/node-types", () => json([...TYPES, note]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.note@1", {}, "n") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "n" }));
  expect(screen.getByRole("tab", { name: "Options" }).getAttribute("aria-selected")).toBe("true");
  expect(screen.getByLabelText("Note")).toBeTruthy();
});

async function dropRouteB() {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, ROUTER]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: routed() }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "route" }));
  const routes = screen.getByLabelText("Routes");
  await userEvent.clear(routes);
  await userEvent.paste('[{"port": "a"}]');
  await userEvent.tab(); // JSON applies when focus leaves
  return screen.getByRole("dialog", { name: "Remove a port" });
}

it("asks before an edit takes a port with edges away", async () => {
  const dialog = await dropRouteB();
  expect(dialog.textContent).toContain("The port b goes with this change, and its edge to transform is deleted.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(drawn.at(-1)!.doc.edges).toHaveLength(1);
  expect(stepConfig("route")).toEqual({ routes: [{ port: "a" }, { port: "b" }] });
  // Canceled, the edit stays the person's: unapplied, its reason at its control (ruling 18).
  expect(JSON.parse(screen.getByLabelText<HTMLTextAreaElement>("Routes").value)).toEqual([{ port: "a" }]);
  expect(screen.getByText("Not applied: it removes the port b and its edge to transform.")).toBeTruthy();
});

it("keeps an unapplied edit when the tab changes or the drawer closes", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", {}) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "1x");
  await userEvent.click(screen.getByRole("tab", { name: "Options" }));
  await userEvent.click(screen.getByRole("tab", { name: "Setup" }));
  expect(screen.getByLabelText<HTMLInputElement>("Duration, in seconds").value).toBe("1x");
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  expect(screen.getByLabelText<HTMLInputElement>("Duration, in seconds").value).toBe("1x");
  expect(screen.getByText("A whole number, like 42.")).toBeTruthy();
  expect(stepConfig("wait")).toEqual({ duration_s: 1 }); // "1" was a number; "1x" never reached the draft
});

it("undoes the edit and its edges together", async () => {
  const dialog = await dropRouteB();
  await userEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
  expect(drawn.at(-1)!.doc.edges).toEqual([]);
  expect(stepConfig("route")).toEqual({ routes: [{ port: "a" }] });
  await vi.waitFor(() => expect(document.activeElement?.id).toBe("step-drawer-title"));
  await userEvent.keyboard("{Control>}z{/Control}");
  expect(drawn.at(-1)!.doc.edges).toHaveLength(1);
  expect(stepConfig("route")).toEqual({ routes: [{ port: "a" }, { port: "b" }] });
});

it("stays open, with its edits, when the step types fail to refresh", async () => {
  const { qc } = await show();
  await addTransform();
  answers.set("GET /api/v1/node-types", () => json({ error: "http_error" }, 500));
  await act(() => qc.refetchQueries({ queryKey: ["node-types"] }));
  expect(await screen.findByText(/The step types couldn't be refreshed/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "transform" })).toBeTruthy();
  expect(screen.getByRole("group", { name: "Workflow steps" })).toBeTruthy();
});

/** a → b, c; b → d, e; c → d, f (the owner's review of revision 2): d is joined from b and from c. */
function joins(): GraphDoc {
  const at = { a: [0, 0], b: [0, 140], c: [300, 140], d: [0, 280], e: [300, 280], f: [600, 280] } as const;
  const keys = Object.keys(at) as (keyof typeof at)[];
  const link = (from: string, to: string) => ({ from: { node: `id-${from}`, port: "out" }, to: { node: `id-${to}` } });
  return {
    graph_format: 1,
    nodes: keys.map((key) => ({ id: `id-${key}`, key, type: "flow.transform@1", position: { x: at[key][0], y: at[key][1] } })),
    edges: [link("a", "b"), link("a", "c"), link("b", "d"), link("b", "e"), link("c", "d"), link("c", "f")],
  };
}

it.each(["a viewer", "an editor after a conflict", "a viewed version"])(
  "keeps to the branch the keys came by at a join, read only for %s",
  async (who) => {
    if (who === "a viewer") role = "viewer";
    if (who === "a viewed version") {
      answers.set(`GET ${BASE}/versions`, () => json([version(1, true)]));
      answers.set(`GET ${BASE}/versions/v1`, () => json({ ...version(1, true), graph: joins(), expressions: [] }));
    } else {
      answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: joins() }));
    }
    if (who === "an editor after a conflict") answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict", draft_revision: 5 }, 409));
    await show();
    if (who === "an editor after a conflict") {
      await userEvent.click(screen.getByRole("button", { name: "after f" }));
      await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
      await screen.findByRole("alert", {}, { timeout: 3000 }); // changed elsewhere: read only now
    }
    if (who === "a viewed version") {
      await userEvent.click(screen.getByRole("button", { name: "Versions" }));
      await userEvent.click(await screen.findByRole("button", { name: "View version 1" }));
      await screen.findByRole("button", { name: "c" });
    }
    expect(steps().dataset.editable).toBe("false");
    screen.getByRole("button", { name: "c" }).focus();
    await userEvent.keyboard("{ArrowDown}");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "d" }));
    await userEvent.keyboard("{ArrowRight}");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "f" })); // never b's e
    await userEvent.keyboard("{ArrowLeft}{ArrowUp}");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "c" }));
  },
);
