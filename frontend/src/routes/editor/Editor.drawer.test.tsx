// SPDX-License-Identifier: Apache-2.0
// A step's drawer in the editor: cases, a rename, and going to a field.
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { REMOTE, typeWith } from "../../test/madeUpTypes";
import { DELAY, IF, LOOP, SWITCH, TRANSFORM } from "../../test/nodeTypes";
import { formula } from "../../lib/config";
import { STALE } from "../../lib/unapplied";
import { BASE, TYPES, WORKFLOW, answers, downloads, drawn, json, oneStep, show, stepConfig, unappliedDuration, valid, setUp } from "./editorHarness";

let role = "editor";
beforeEach(() => {
  role = "editor";
});
setUp(() => role);

/** A switch whose case b leads to a transform. */
const switched = () => ({
  graph_format: 1,
  nodes: [
    { id: "id-pick", key: "pick", type: "flow.switch@1", config: { cases: [{ port: "a", when: formula("true") }, { port: "b", when: formula("false") }] }, position: { x: 0, y: 140 } },
    { id: "id-transform", key: "transform", type: "flow.transform@1", position: { x: 0, y: 280 } },
  ],
  edges: [{ from: { node: "id-pick", port: "b" }, to: { node: "id-transform" } }],
});  // prettier-ignore

async function openSwitch() {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, SWITCH]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: switched() }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "pick" }));
}

const undoInDrawer = async () => {
  await userEvent.click(screen.getByRole("heading", { name: "pick" }));
  await userEvent.keyboard("{Control>}z{/Control}");
};

it("moves a case in one undo step", async () => {
  await openSwitch();
  await userEvent.click(screen.getByRole("button", { name: "Move down: Cases, item 1" }));
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "b", when: formula("false") }, { port: "a", when: formula("true") }] });
  await undoInDrawer();
  expect(drawn.at(-1)!.doc).toEqual(switched());
  await userEvent.keyboard("{Control>}{Shift>}z{/Shift}{/Control}"); // redone
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "b", when: formula("false") }, { port: "a", when: formula("true") }] });
});

it("adds a case with a port no other case has", async () => {
  await openSwitch();
  await userEvent.click(screen.getByRole("button", { name: "Add to Cases" }));
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "a", when: formula("true") }, { port: "b", when: formula("false") }, { port: "case_1" }] });
});

it("gives focus to the drawer's heading when an undo draws afresh the part it was in (the review)", async () => {
  await openSwitch();
  await userEvent.click(screen.getByRole("button", { name: "Remove: Cases, item 1" })); // a, which has no edge
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Remove: Cases, item 1" }))); // b's, in its frame (F6)
  const json = within(screen.getByRole("group", { name: "Cases, item 1" })).getAllByRole("button", { name: "Edit as JSON" })[0]!;
  json.focus();
  await userEvent.keyboard("{Control>}z{/Control}"); // the list before: its items drawn afresh
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "a", when: formula("true") }, { port: "b", when: formula("false") }] });
  expect(json.isConnected).toBe(false);
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { name: "pick" })));
});

it("removes a case, and an undo brings it back", async () => {
  await openSwitch();
  await userEvent.click(screen.getByRole("button", { name: "Remove: Cases, item 1" })); // a, which has no edge
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "b", when: formula("false") }] });
  await undoInDrawer();
  expect(drawn.at(-1)!.doc).toEqual(switched());
});

it("removes a case with edges once asked", async () => {
  await openSwitch();
  await userEvent.click(screen.getByRole("button", { name: "Remove: Cases, item 2" }));
  await userEvent.click(within(screen.getByRole("dialog", { name: "Remove a port" })).getByRole("button", { name: "Remove" }));
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "a", when: formula("true") }] });
});

it("writes a JSON edit of the cases that reorders them and changes one", async () => {
  await openSwitch();
  await userEvent.click(within(screen.getByRole("group", { name: "Cases" })).getAllByRole("button", { name: "Edit as JSON" })[0]!);
  const text = screen.getByLabelText("Cases");
  await userEvent.clear(text);
  // b as it was, now first; a after it, deciding on something else.
  await userEvent.paste(JSON.stringify([{ port: "b", when: formula("false") }, { port: "a", when: formula("trigger.n > 1") }]));
  await userEvent.tab();
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "b", when: formula("false") }, { port: "a", when: formula("trigger.n > 1") }] });
});

it("renames a case's port in place, its edges following", async () => {
  await openSwitch();
  const port = within(screen.getByRole("group", { name: "Cases, item 2" })).getByLabelText("Port name");
  await userEvent.clear(port);
  await userEvent.type(port, "big{Enter}"); // applies on Enter, or when focus leaves
  expect(drawn.at(-1)!.doc.edges).toEqual([{ from: { node: "id-pick", port: "big" }, to: { node: "id-transform" } }]);
});

it("lists an edit whose field an undo removed, and discards it without bringing the field back", async () => {
  const SIZES = typeWith(
    { type: "object", properties: { sizes: { type: "array", title: "Sizes", items: { type: "integer" } } } },
    { ref: "acme.sizes@1", type: "acme.sizes", title: "Sizes" },
  );
  answers.set("GET /api/v1/node-types", () => json([...TYPES, SIZES]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.sizes@1", { sizes: [] }, "sz") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "sz" }));
  await userEvent.click(screen.getByRole("button", { name: "Add to Sizes" }));
  await userEvent.click(screen.getByLabelText("Sizes, item 1"));
  await userEvent.paste("1x"); // held: no number
  await userEvent.click(screen.getByRole("heading", { name: "sz" }));
  await userEvent.keyboard("{Control>}z{/Control}"); // the item's addition undone: its field is gone
  expect(screen.queryByLabelText("Sizes, item 1")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
  const list = screen.getByRole("complementary", { name: "Edits not applied" });
  expect(list.textContent).toContain("sz · Sizes, item 1");
  expect(list.textContent).toContain("1x");
  await userEvent.click(within(list).getByRole("button", { name: "Discard: sz · Sizes, item 1" }));
  expect(stepConfig("sz")).toEqual({ sizes: [] }); // never recreated
  expect(screen.queryByRole("button", { name: /edits? not applied/ })).toBeNull();
});

it("never moves a held edit to an equal item when a removal is undone", async () => {
  const SIZES = typeWith(
    { type: "object", properties: { sizes: { type: "array", title: "Sizes", items: { type: "integer" } } } },
    { ref: "acme.sizes@1", type: "acme.sizes", title: "Sizes" },
  );
  answers.set("GET /api/v1/node-types", () => json([...TYPES, SIZES]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.sizes@1", { sizes: [5, 5, 7] }, "sz") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "sz" }));
  await userEvent.click(screen.getByRole("button", { name: "Remove: Sizes, item 1" })); // [5, 7]
  // The removal sends focus to the next item's Remove a frame later (F6): typing before it lands would type into the
  // button (the review of f2bd150).
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Remove: Sizes, item 1" })));
  await userEvent.type(screen.getByLabelText("Sizes, item 1"), "x"); // "5x", over the second 5
  expect(screen.getByLabelText<HTMLInputElement>("Sizes, item 1").value).toBe("5x");
  expect(screen.getByRole("button", { name: "1 edit not applied" })).toBeTruthy(); // held, before the undo
  await userEvent.click(screen.getByRole("heading", { name: "sz" }));
  await userEvent.keyboard("{Control>}z{/Control}"); // the removal undone: [5, 5, 7]
  await userEvent.type(screen.getByLabelText("Sizes, item 1"), "{Backspace}0"); // "50"
  expect(stepConfig("sz")).toEqual({ sizes: [5, 5, 7] }); // never [50, 5, 7] unasked
  expect(screen.getByText(STALE)).toBeTruthy();
});

it("asks before removing a case with edges", async () => {
  await openSwitch();
  await userEvent.click(screen.getByRole("button", { name: "Remove: Cases, item 2" }));
  const dialog = screen.getByRole("dialog", { name: "Remove a port" });
  expect(dialog.textContent).toContain("The port b goes with this change, and its edge to transform is deleted.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
  expect(drawn.at(-1)!.doc.edges).toEqual([]);
  expect(stepConfig("pick")).toEqual({ cases: [{ port: "a", when: formula("true") }] });
});

it("asks before errors stop going to a port", async () => {
  const draft = {
    graph_format: 1,
    nodes: [
      { id: "id-check", key: "check", type: "flow.if@1", options: { on_error: "port" }, position: { x: 0, y: 140 } },
      { id: "id-transform", key: "transform", type: "flow.transform@1", position: { x: 0, y: 280 } },
    ],
    edges: [{ from: { node: "id-check", port: "error" }, to: { node: "id-transform" } }],
  };  // prettier-ignore
  answers.set("GET /api/v1/node-types", () => json([...TYPES, IF]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "check" }));
  const chip = screen.getByRole("button", { name: "On error: route to the error port" });
  await userEvent.click(chip);
  expect(chip.getAttribute("aria-expanded")).toBe("true");
  await userEvent.selectOptions(screen.getByLabelText("When it fails"), "Fail the run");
  const dialog = screen.getByRole("dialog", { name: "Remove a port" });
  expect(dialog.textContent).toContain("The port error goes with this change, and its edge to transform is deleted.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
  expect(drawn.at(-1)!.doc.edges).toEqual([]);
  expect(drawn.at(-1)!.doc.nodes![0]).not.toHaveProperty("options");
});

/** `fetch`, read by a formula in `use` and a reference in `copy`. */
const readers = () => ({
  graph_format: 1,
  nodes: [
    { id: "id-fetch", key: "fetch", type: "flow.transform@1", position: { x: 0, y: 140 } },
    { id: "id-use", key: "use", type: "flow.if@1", config: { condition: formula("steps.fetch.output.n > 1") }, position: { x: 0, y: 280 } },
    { id: "id-copy", key: "copy", type: "flow.transform@1", config: { fields: { x: { $value: { kind: "ref", path: "steps.fetch.output" } } } }, position: { x: 0, y: 420 } },
  ],
  edges: [],
});  // prettier-ignore

async function openFetch() {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, IF]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: readers() }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "fetch" }));
  await userEvent.click(screen.getByRole("button", { name: "Rename" }));
}

async function renameTo(key: string) {
  const field = screen.getByLabelText("Key");
  await userEvent.clear(field);
  await userEvent.type(field, `${key}{Enter}`);
}

it("says which formulas mention the old key, until the next edit", async () => {
  await openFetch();
  await renameTo("load");
  const heading = screen.getByRole("heading", { name: "load" });
  await vi.waitFor(() => expect(document.activeElement).toBe(heading));
  expect(screen.getByText("1 formula mentions fetch and keeps its text: check it.")).toBeTruthy();
  expect(stepConfig("copy")).toEqual({ fields: { x: { $value: { kind: "ref", path: "steps.load.output" } } } });
  await userEvent.keyboard("{Control>}z{/Control}"); // one step: the key and its references
  expect(stepConfig("copy")).toEqual({ fields: { x: { $value: { kind: "ref", path: "steps.fetch.output" } } } });
  expect(screen.getByRole("heading", { name: "fetch" })).toBeTruthy();
  expect(screen.queryByText(/mentions fetch/)).toBeNull(); // said only while it's true of the draft
});

it("refuses a key another step has, and keeps its own", async () => {
  await openFetch();
  await renameTo("use");
  expect(screen.getByText("Another step is already called use.")).toBeTruthy();
  expect(screen.getByRole("heading", { name: "fetch" })).toBeTruthy();
});

it("disables an open rename when the draft can't change, and never says it renamed", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict" }, 409));
  await openFetch();
  await userEvent.type(screen.getByLabelText("Key"), "_v2"); // typed, not applied
  await userEvent.click(screen.getByRole("button", { name: "Move fetch right" })); // an edit, whose save conflicts
  await vi.waitFor(() => expect(screen.getByLabelText<HTMLInputElement>("Key").disabled).toBe(true), { timeout: 3000 });
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Rename" }).disabled).toBe(true);
  expect(screen.getByLabelText<HTMLInputElement>("Key").value).toBe("fetch_v2"); // kept, never lost
  expect(screen.getByRole("heading", { name: "fetch" })).toBeTruthy();
  expect(screen.queryByText(/^Renamed/)).toBeNull();
});

/** A check that found these problems. */
const found = (...diagnostics: { message: string; field: string }[]) => ({
  draft_revision: 1, valid: false, expressions: [],
  diagnostics: diagnostics.map((d) => ({ code: "config.invalid", node: "id-each", fix: null, severity: "error", ...d })),
});  // prettier-ignore

async function goTo(field: string) {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, LOOP]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.loop@1", { items: formula("trigger.list") }, "each") }));
  answers.set(`POST ${BASE}/validate`, () => json(found({ message: "Must be at most 10.", field })));
  await show();
  await userEvent.click(await screen.findByRole("button", { name: "Problems · 1" }));
  await userEvent.click(within(screen.getByRole("complementary", { name: "Problems" })).getByRole("button", { name: "Go to each" }));
}

it("goes to a problem's field: the drawer opens on its tab, the field focused (ruling 83)", async () => {
  await goTo("/concurrency");
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Items at a time, at most")));
  expect(screen.getByRole("tab", { name: "Options · 1 problem" }).getAttribute("aria-selected")).toBe("true");
});

it("goes to a problem's field without focusing the drawer's heading first (#73)", async () => {
  const focused: string[] = [];
  const record = (e: FocusEvent) => focused.push((e.target as HTMLElement).id);
  document.addEventListener("focusin", record);
  try {
    await goTo("/concurrency");
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Items at a time, at most")));
  } finally {
    document.removeEventListener("focusin", record);
  }
  expect(focused).not.toContain("step-drawer-title"); // announced once: the field, never the heading a frame before
});

it("goes to the step's own problems when no field shows the one named", async () => {
  await goTo("/nope");
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Problems with this step" })));
});

it("goes to the step itself for a problem about it as a whole, as in 4b", async () => {
  await goTo("");
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "each" })));
});

it("goes to an edit not applied from its list, at its field", async () => {
  await unappliedDuration();
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
  const list = screen.getByRole("complementary", { name: "Edits not applied" });
  await userEvent.click(within(list).getByRole("button", { name: "Go to it: wait · Duration, in seconds" }));
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Duration, in seconds")));
});

it("gives a viewer's drawer controls a disabled look, their values legible (the owner's ruling O2)", async () => {
  role = "viewer";
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  const drawer = screen.getByRole("complementary", { name: "wait" });
  // The drawer's own: 4a's forms keep their look. The value's ink stays muted, never the fainter disabled ink.
  for (const look of ["bg-disabled-bg", "border-disabled-line", "text-muted"]) {
    expect(drawer.className).toContain(`[&_:is(input,select,textarea):disabled]:${look}`);
  }
  const fixed = within(drawer).getByRole<HTMLButtonElement>("button", { name: "Fixed" });
  expect(fixed.disabled).toBe(true);
  expect(fixed.className).toContain("disabled:bg-disabled-bg");
  expect(fixed.className).toContain("font-semibold"); // the chosen mode still reads, by its weight
});

it("says how a formula runs once, under its field, and lists only what no field says (the owner's ruling O4)", async () => {
  const runs = (field: string) => ({ node: "id-check", field, mode: "activity", reason: "it reads a large value" });
  answers.set("GET /api/v1/node-types", () => json([...TYPES, IF]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.if@1", { condition: formula("trigger.n > 1") }, "check") }));
  answers.set(`POST ${BASE}/validate`, () => json({ ...valid(1), expressions: [runs("/condition"), runs("/elsewhere")] }));
  await show();
  await screen.findByRole("button", { name: "No problems" }, { timeout: 3000 });
  await userEvent.click(screen.getByRole("button", { name: "check" }));
  const drawer = screen.getByRole("complementary", { name: "check" });
  await vi.waitFor(() => expect(within(drawer).getAllByText(/it reads a large value/)).toHaveLength(2));
  const list = within(drawer).getByRole("heading", { name: "How its formulas run" }).parentElement!;
  expect(list.textContent).toContain("/elsewhere"); // no field shows it: listed
  expect(list.textContent).not.toContain("/condition"); // its field says it
});

// The review of 66fc658: a rename settled with the rest keeps its word on formulas; "Go to it" reaches a held key, a
// held limit, and a field whose control is still loading.

it("keeps a rename's word on formulas when it's applied with the rest, as before an export", async () => {
  answers.set(`GET ${BASE}/export`, () => json({ format: "dewpoint.workflow", format_version: 1, name: "Nightly", graph: {}, bindings: [] }));
  await openFetch();
  await userEvent.clear(screen.getByLabelText("Key"));
  await userEvent.type(screen.getByLabelText("Key"), "load"); // typed, never applied: no Enter
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "Export" })); // applies it, with every other edit
  await vi.waitFor(() => expect(downloads).toEqual(["nightly.dewpoint.json"]), { timeout: 3000 });
  expect(stepConfig("copy")).toEqual({ fields: { x: { $value: { kind: "ref", path: "steps.load.output" } } } });
  await userEvent.click(screen.getByRole("button", { name: "load" }));
  expect(screen.getByText("1 formula mentions fetch and keeps its text: check it.")).toBeTruthy();
});

it("says a rename's word only in the renamed step's drawer", async () => {
  await openFetch();
  await renameTo("load");
  await screen.findByText("1 formula mentions fetch and keeps its text: check it.");
  await userEvent.click(screen.getByRole("button", { name: "use" }));
  expect(within(screen.getByRole("complementary", { name: "use" })).queryByText(/mentions fetch/)).toBeNull();
});

/** The list of edits not applied, opened from the toolbar with the drawer closed, then its entry's "Go to it". */
async function goBackTo(entry: string) {
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
  await userEvent.click(within(screen.getByRole("complementary", { name: "Edits not applied" })).getByRole("button", { name: `Go to it: ${entry}` }));
}

it("goes to a held key from the list of edits not applied, at its field", async () => {
  await openFetch();
  await userEvent.type(screen.getByLabelText("Key"), "_v2"); // held
  await goBackTo("fetch · Key");
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Key")));
});

it("goes to a held limit from the list of edits not applied, its section open", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  await userEvent.click(screen.getByRole("button", { name: "On error: fail the run" }));
  await userEvent.type(screen.getByLabelText("Attempts"), "25"); // "2" written, "25" held: past 20
  await goBackTo("wait · Attempts");
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Attempts")));
});

/** A step whose connection field's list is answered when the test says: `answer()`. A check names its connection. */
async function goToLoadingConnection() {
  let answer: () => void = () => undefined;
  const prod = { id: "c1", name: "Prod", type: "acme", status: "ok", revision: 1, config: {}, secret_set: true, status_detail: "", privilege: null, last_verified_at: null };
  answers.set("GET /api/v1/t/t1/connections", () => new Promise<Response>((resolve) => (answer = () => resolve(json([prod])))));
  answers.set("GET /api/v1/node-types", () => json([...TYPES, REMOTE]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.sites@1", { site_id: "s1" }, "sites") }));
  answers.set(`POST ${BASE}/validate`, () =>
    json({ ...valid(1), valid: false, diagnostics: [{ code: "config.invalid", node: "id-sites", field: "/connection", fix: null, severity: "error", message: "Choose one." }] }),
  );
  await show();
  await userEvent.click(await screen.findByRole("button", { name: "Problems · 1" }, { timeout: 3000 }));
  await userEvent.click(within(screen.getByRole("complementary", { name: "Problems" })).getByRole("button", { name: "Go to sites" }));
  await screen.findByText("Loading connections…");
  await new Promise((r) => setTimeout(r, 50)); // several frames pass while the list is still on its way
  return () => act(() => Promise.resolve(answer()));
}

it("goes to a field whose control is still loading, once it's there", async () => {
  const arrive = await goToLoadingConnection();
  await arrive();
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Connection")));
});

it("holds focus on the drawer's heading while a Go to's field loads, then lands on it (#73)", async () => {
  const arrive = await goToLoadingConnection();
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "sites" }));
  await arrive();
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("combobox", { name: "Connection" })));
});

it("drops a pending Go to when the person moves on before the field's control loads", async () => {
  const arrive = await goToLoadingConnection();
  await userEvent.click(screen.getByRole("button", { name: "Rename" })); // the person's own move: the key field
  await arrive();
  await new Promise((r) => setTimeout(r, 50)); // the list has landed, and a frame has passed
  expect(document.activeElement).toBe(screen.getByLabelText("Key"));
});

it("goes to a held entry name from the list of edits not applied, at its name", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES.filter((t) => t.ref !== "flow.transform@1"), TRANSFORM]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.transform@1", { fields: { old: 1, other: 2 } }, "map") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "map" }));
  await userEvent.clear(screen.getByLabelText("Name: old"));
  await userEvent.type(screen.getByLabelText("Name: old"), "other"); // another entry's: refused when focus leaves, held
  await goBackTo("map · Fields, the name old");
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText("Name: old")));
});

it("keeps a formula past the limit out of the draft, held and counted, never cut (the review of 97235e3)", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, IF]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.if@1", { condition: formula("false") }, "check") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "check" }));
  await userEvent.click(screen.getByLabelText("Condition"));
  await userEvent.keyboard("{Control>}a{/Control}");
  await userEvent.paste(`true${" ".repeat(16_380)}&& false`); // over the whole formula: cut, it would read `true`
  expect(stepConfig("check")).toEqual({ condition: formula("false") });
  expect(screen.getByRole("button", { name: "1 edit not applied" })).toBeTruthy();
});
