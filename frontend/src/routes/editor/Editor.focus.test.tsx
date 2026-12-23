// SPDX-License-Identifier: Apache-2.0
// Where focus goes when editing stops, or when what held it goes.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { onAnnounce } from "../../lib/announce";
import { BASE, answers, confirmPublish, drawn, json, show, steps, version, withTwoSteps, setUp } from "./editorHarness";

setUp();

// Editing that stops while an action is open stops the action too (the owner's review of 6d7766e, correction 1): its
// dialog closes, nothing it would have added lands, and focus goes back to the canvas.
describe("a conflict that arrives while an action is open", () => {
  it.each([
    { action: "the step picker", key: "a", dialog: "Add a step" },
    { action: "the connect dialog", key: "c", dialog: "Connect transform_2 to" },
    { action: "the delete question", key: "{Delete}", dialog: "Delete a step" },
  ])("closes $action, changes nothing and gives focus back to the step", async ({ key, dialog }) => {
    await withTwoSteps();
    let release: ((r: Response) => void) | undefined;
    answers.set(`PUT ${BASE}/draft`, () => new Promise<Response>((r) => (release = r)));
    screen.getByRole("button", { name: "transform_2" }).focus();
    await userEvent.keyboard("{Shift>}{ArrowDown}{/Shift}"); // an edit, whose save the server holds
    await vi.waitFor(() => expect(release).toBeDefined(), { timeout: 3000 });
    screen.getByRole("button", { name: "transform_2" }).focus();
    await userEvent.keyboard(key);
    const open = screen.getByRole("dialog", { name: dialog });
    const keys = () => drawn.at(-1)!.doc.nodes!.map((n) => n.key);
    const before = keys();
    release!(json({ error: "draft_conflict", draft_revision: 5 }, 409));
    await screen.findByRole("alert");
    await vi.waitFor(() => expect(open.isConnected && open.hasAttribute("open")).toBe(false));
    expect(steps().dataset.editable).toBe("false");
    expect(keys()).toEqual(before);
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "transform_2" })));
  });
});

// When editing stops, focus held by a control only editing draws goes somewhere drawn (the final checkpoint's second
// review): never to the page.
describe("focus when editing stops under it", () => {
  function heldEdit() {
    let release: ((r: Response) => void) | undefined;
    answers.set(`PUT ${BASE}/draft`, () => new Promise<Response>((r) => (release = r)));
    return {
      held: () => vi.waitFor(() => expect(release).toBeDefined(), { timeout: 3000 }),
      conflict: async () => {
        release!(json({ error: "draft_conflict", draft_revision: 5 }, 409));
        await screen.findByRole("alert");
      },
    };
  }

  it("goes to the panel's heading from a panel button that's gone", async () => {
    await withTwoSteps();
    const save = heldEdit();
    await userEvent.click(screen.getByRole("button", { name: "transform_2" }));
    const panel = screen.getByRole("complementary", { name: "transform_2" });
    await userEvent.click(within(panel).getByRole("button", { name: "Move transform_2 down" })); // focus stays on it
    await save.held();
    await save.conflict();
    await vi.waitFor(() => expect(document.activeElement).toBe(within(panel).getByRole("heading", { name: "transform_2" })));
  });

  it("stops placing a step, and says so", async () => {
    const said: string[] = [];
    const stop = onAnnounce((m) => said.push(m));
    await withTwoSteps();
    const save = heldEdit();
    await userEvent.click(screen.getByRole("button", { name: "transform_2" }));
    const panel = screen.getByRole("complementary", { name: "transform_2" });
    await userEvent.click(within(panel).getByRole("button", { name: "Move transform_2 down" }));
    await save.held();
    await userEvent.click(within(panel).getByRole("button", { name: "Place on the canvas…" }));
    await save.conflict();
    await vi.waitFor(() => expect(screen.queryByRole("button", { name: "place here" })).toBeNull());
    expect(said).toContain("Not placed: the draft can't be changed now");
    stop();
  });

  it("goes back to the step from a + whose picker a conflict closed, not to the start card", async () => {
    await withTwoSteps();
    const save = heldEdit();
    screen.getByRole("button", { name: "transform_2" }).focus();
    await userEvent.keyboard("{Shift>}{ArrowDown}{/Shift}");
    await save.held();
    screen.getByRole("button", { name: "after transform_2" }).focus(); // the free port's "+"
    await userEvent.keyboard("a");
    expect(screen.getByRole("dialog", { name: "Add a step" })).toBeTruthy();
    await save.conflict();
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "transform_2" })));
  });
});

// Where focus goes when what held it leaves (the final checkpoint's review, WCAG 2.4.3): never to the page. The test
// setup's dialog returns no focus, as a native one can't when its opener is gone or disabled: the editor places it.
describe("focus, when what held it goes", () => {
  it("returns to the toolbar's button when the problems panel closes", async () => {
    await show();
    await userEvent.click(await screen.findByRole("button", { name: "No problems" }));
    await userEvent.click(within(screen.getByRole("complementary", { name: "Problems" })).getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "No problems" })));
  });

  it("returns to the toolbar's button when Escape closes the versions panel", async () => {
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Versions" }));
    await screen.findByRole("complementary", { name: "Versions" });
    await userEvent.keyboard("{Escape}");
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Versions" })));
  });

  it("lands on the versions panel's heading once a version is made active", async () => {
    answers.set(`GET ${BASE}/versions`, () => json([version(2, true), version(1, false)]));
    answers.set(`POST ${BASE}/activate`, () => json({ active_version_id: "v1", number: 1, warnings: [] }));
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Versions" }));
    await userEvent.click(await screen.findByRole("button", { name: "Make version 1 active" }));
    await userEvent.click(within(screen.getByRole("dialog", { name: "Make version 1 active" })).getByRole("button", { name: "Make active" }));
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { level: 2, name: "Versions" })));
  });

  it("returns to Publish, naming the next version, once a publish is done", async () => {
    answers.set(`POST ${BASE}/publish`, () => {
      answers.set(`GET ${BASE}/versions`, () => json([version(1, true)]));
      return json({ version_id: "v1", number: 1, warnings: [] }, 201);
    });
    await show();
    await confirmPublish(1);
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Publish v2" })));
  });

  it("lands on the problems panel's heading when a publish is refused for its problems", async () => {
    answers.set(`POST ${BASE}/publish`, () =>
      json({ error: "invalid", diagnostics: [{ code: "connection.unknown", message: "That connection doesn't exist.", node: null, field: null, fix: null, severity: "error" }] }, 422));
    await show();
    await confirmPublish(1);
    await screen.findByRole("complementary", { name: "Problems" });
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { level: 2, name: "Problems" })));
  });
});
