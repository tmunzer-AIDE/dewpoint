// SPDX-License-Identifier: Apache-2.0
// The Triggers panel in the editor.
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LISTING } from "../../test/madeUpTypes";
import { STALE } from "../../lib/unapplied";
import { SCHEDULE } from "../../test/triggers";
import { BASE, TYPES, WORKFLOW, answers, draftWith, drawn, json, show, valid, setUp } from "./editorHarness";

let role = "editor";
beforeEach(() => {
  role = "editor";
});
setUp(() => role);

describe("the Triggers panel (4c-3b)", () => {
  const settings = () => drawn.at(-1)!.doc.settings;
  beforeEach(() => {
    answers.set(`GET ${BASE}/schedules`, () => json({ schedules: [] }));
    answers.set(`GET ${BASE}/webhook-bindings`, () => json({ bindings: [] }));
    answers.set("GET /api/v1/trigger-types", () => json([]));
  });

  it("opens from the start card, its heading focused, and gives focus back to the card when it closes", async () => {
    await show();
    const start = screen.getByRole("button", { name: "Start" });
    await userEvent.click(start);
    expect(start.getAttribute("aria-expanded")).toBe("true");
    const panel = screen.getByRole("complementary", { name: "Triggers" });
    await vi.waitFor(() => expect(document.activeElement).toBe(within(panel).getByRole("heading", { name: "Triggers" })));
    await userEvent.click(within(panel).getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(document.activeElement).toBe(start));
    expect(start.getAttribute("aria-expanded")).toBe("false");
  });

  it("sums up what starts a run on the start card: the workflow's own counts, then the live rows", async () => {
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, triggers: { schedules: 1, schedules_enabled: 1, webhook_bindings: 1, csv: false } }));
    answers.set(`GET ${BASE}/schedules`, () => json({ schedules: [SCHEDULE, { ...SCHEDULE, id: "s2" }] }));
    answers.set(`GET ${BASE}/webhook-bindings`, () => json({ bindings: [] }));
    await show();
    await vi.waitFor(() => expect(screen.getByRole("button", { name: "Start" }).dataset.summary).toBe("By hand · 2 schedules"));
  });

  it("writes the input to the draft through undo, a field's typing one step", async () => {
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    const panel = screen.getByRole("complementary", { name: "Triggers" });
    await userEvent.click(within(panel).getByRole("button", { name: "＋ Field" }));
    const added = { type: "object", properties: { field_1: { type: "string" } }, "x-dewpoint-order": ["field_1"] }; // F3: the fields' order
    expect(settings()?.input_schema).toEqual(added);
    await userEvent.type(within(panel).getByRole("textbox", { name: "Label" }), "Site");
    expect(settings()?.input_schema).toMatchObject({ properties: { field_1: { type: "string", title: "Site" } } });
    await userEvent.click(within(panel).getByRole("heading", { name: "Triggers" })); // focus leaves the field
    await userEvent.keyboard("{Control>}z{/Control}");
    expect(settings()?.input_schema).toEqual(added); // the label's typing, whole
    await userEvent.keyboard("{Control>}z{/Control}");
    expect(settings()?.input_schema).toBeUndefined();
  });

  it("keeps JSON it can't save as an edit not applied: counted, listed as Triggers', and gone to in the panel", async () => {
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    const panel = screen.getByRole("complementary", { name: "Triggers" });
    await userEvent.click(within(panel).getByRole("button", { name: "Edit as JSON" }));
    const box = within(panel).getByRole("textbox", { name: "The input's schema and CSV columns" });
    await userEvent.clear(box);
    await userEvent.type(box, "{{");
    expect(panel.textContent).toContain("This isn't valid JSON, so it isn't saved.");
    await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
    const list = screen.getByRole("complementary", { name: "Edits not applied" });
    expect(list.textContent).toContain("Triggers · The input as JSON");
    await userEvent.click(within(list).getByRole("button", { name: "Go to it: Triggers · The input as JSON" }));
    const back = screen.getByRole("complementary", { name: "Triggers" });
    expect(within(back).getByRole<HTMLTextAreaElement>("textbox", { name: "The input's schema and CSV columns" }).value).toBe("{");
  });

  it("never writes JSON typed over an input an undo changed since, until Apply here", async () => {
    // The review of revision 1, through the editor's own actions: its stale check, and Apply here.
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    const panel = screen.getByRole("complementary", { name: "Triggers" });
    await userEvent.click(within(panel).getByRole("button", { name: "＋ Field" }));
    await userEvent.click(within(panel).getByRole("button", { name: "Done" }));
    await userEvent.click(within(panel).getByRole("button", { name: "Edit as JSON" }));
    const box = within(panel).getByRole("textbox", { name: "The input's schema and CSV columns" });
    await userEvent.clear(box);
    await userEvent.paste("{");
    await userEvent.click(within(panel).getByRole("heading", { name: "Triggers" })); // focus leaves the text
    await userEvent.keyboard("{Control>}z{/Control}"); // the field's addition undone, under the JSON
    expect(settings()?.input_schema).toBeUndefined();
    await userEvent.click(box);
    await userEvent.paste('"input_schema": {"type": "object"}}');
    expect(settings()?.input_schema).toBeUndefined();
    expect(panel.textContent).toContain(STALE);
    await userEvent.click(within(panel).getByRole("button", { name: "Apply here: The input as JSON" }));
    expect(settings()?.input_schema).toEqual({ type: "object" });
  });

  it("shows a viewer the triggers read only, and says why", async () => {
    role = "viewer";
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    const panel = screen.getByRole("complementary", { name: "Triggers" });
    expect(panel.textContent).toContain("You can see this workflow's triggers; changing them needs the editor role.");
    expect(within(panel).queryByRole("button", { name: "＋ Field" })).toBeNull();
    expect(within(panel).queryByRole("button", { name: "＋ Schedule" })).toBeNull();
    expect(within(panel).getByRole("button", { name: "Show as JSON" })).toBeTruthy();
  });
});

it("goes to an input field's problem: Triggers opens at the field, on its Connection once it has loaded (the 4f-3 design §5.8)", async () => {
  let answer: () => void = () => undefined;
  const prod = { id: "c1", name: "Acme Prod", type: "acme", status: "ok", revision: 1, config: {}, secret_set: true, status_detail: "", privilege: null, last_verified_at: null };
  const at = "/settings/input_schema/properties/site/x-dewpoint-picker";
  answers.set("GET /api/v1/t/t1/connections", () => new Promise<Response>((resolve) => (answer = () => resolve(json([prod])))));
  answers.set("GET /api/v1/node-types", () => json([...TYPES, ...LISTING]));
  const input_schema = { type: "object", properties: { site: { type: "string", title: "Site", "x-dewpoint-picker": { node: "acme.site_zones.get@1", field: "site_id" } } } };
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: { ...draftWith(), settings: { input_schema } } }));
  answers.set(`POST ${BASE}/validate`, () =>
    json({ ...valid(1), valid: false, diagnostics: [{ code: "picker.invalid", node: null, field: at, fix: null, severity: "error", message: "A picker needs its connection." }] }),
  );
  await show();
  await userEvent.click(await screen.findByRole("button", { name: "Problems · 1" }, { timeout: 3000 }));
  await userEvent.click(within(screen.getByRole("complementary", { name: "Problems" })).getByRole("button", { name: "Go to site" }));
  const triggers = await screen.findByRole("complementary", { name: "Triggers" });
  const site = within(triggers).getByRole("group", { name: "The field site" });
  await within(site).findByText("Loading connections…");
  await act(() => Promise.resolve(answer()));
  await vi.waitFor(() => expect(document.activeElement).toBe(within(site).getByRole("combobox", { name: "Connection" })));
});
