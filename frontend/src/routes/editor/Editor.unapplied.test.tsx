// SPDX-License-Identifier: Apache-2.0
// The edits typed in a panel and not applied to the draft.
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { GraphDoc } from "../../lib/workflows";
import { cancelLeaving, mayLeave } from "../../lib/leaving";
import { typeWith } from "../../test/madeUpTypes";
import { DELAY, TRANSFORM } from "../../test/nodeTypes";
import { BASE, ROUTER, TYPES, WORKFLOW, answers, downloads, json, oneStep, routed, sent, show, stepConfig, unappliedDuration, version, setUp } from "./editorHarness";

setUp();

it("counts the edits not applied in the toolbar, and lists them with their text", async () => {
  await unappliedDuration();
  await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
  const list = screen.getByRole("complementary", { name: "Edits not applied" });
  expect(list.textContent).toContain("wait · Duration, in seconds");
  expect(list.textContent).toContain("5x");
  expect(list.textContent).toContain("A whole number, like 42.");
  await userEvent.click(within(list).getByRole("button", { name: "Discard: wait · Duration, in seconds" }));
  expect(screen.queryByRole("button", { name: /edits? not applied/ })).toBeNull();
  expect(stepConfig("wait")).toEqual({ duration_s: 5 });
});

it("applies what it can before publishing, and asks about the rest", async () => {
  await unappliedDuration();
  await userEvent.click(await screen.findByRole("button", { name: "Publish v1" }));
  const ask = screen.getByRole("dialog", { name: "Edits not applied" });
  expect(ask.textContent).toContain("wait · Duration, in seconds: A whole number, like 42.");
  await userEvent.click(within(ask).getByRole("button", { name: "Discard and publish" }));
  expect(screen.getByRole("dialog", { name: "Publish version 1" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: /edits? not applied/ })).toBeNull();
  expect(stepConfig("wait")).toEqual({ duration_s: 5 });
});

it("applies a JSON edit still being typed when the person leaves", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, ROUTER]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.router@1", { routes: [{ port: "a" }] }, "route") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "route" }));
  await userEvent.clear(screen.getByLabelText("Routes"));
  await userEvent.paste('[{"port": "a"}, {"port": "c"}]'); // focus stays: nothing has applied it yet
  await act(async () => {
    expect(await mayLeave()).toBe(true); // what the shell's Sign out asks
  });
  expect(stepConfig("route")).toEqual({ routes: [{ port: "a" }, { port: "c" }] });
  act(() => cancelLeaving());
});

// #73: Escape closes the drawer as Close does: what applies when focus leaves a field applies first, or stays with why.

const routeTyped = async (text: string, draft: object = oneStep("acme.router@1", { routes: [{ port: "a" }] }, "route")) => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, ROUTER]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "route" }));
  await userEvent.clear(screen.getByLabelText("Routes"));
  await userEvent.paste(text); // focus stays: nothing has applied it yet
};

it("applies a JSON edit still being typed when Escape closes the drawer, as Close does", async () => {
  await routeTyped('[{"port": "a"}, {"port": "c"}]');
  await userEvent.keyboard("{Escape}");
  expect(screen.queryByRole("complementary", { name: "route" })).toBeNull();
  expect(stepConfig("route")).toEqual({ routes: [{ port: "a" }, { port: "c" }] });
  expect(screen.queryByRole("button", { name: /edits? not applied/ })).toBeNull();
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "route" })));
});

it("keeps JSON that doesn't parse when Escape closes the drawer, with why, as Close does", async () => {
  await routeTyped('[{"port": ');
  await userEvent.keyboard("{Escape}");
  expect(stepConfig("route")).toEqual({ routes: [{ port: "a" }] });
  await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
  const list = screen.getByRole("complementary", { name: "Edits not applied" });
  expect(list.textContent).toContain("route · Routes");
  expect(list.textContent).not.toContain("Still being typed."); // tried as focus left, as Close's click does
});

it("asks before the edit Escape applies takes a port with edges away", async () => {
  await routeTyped('[{"port": "a"}]', routed());
  await userEvent.keyboard("{Escape}");
  expect(screen.getByRole("dialog", { name: "Remove a port" }).textContent).toContain("The port b goes with this change");
});

it("renames a map entry whose new name is typed when Escape closes the drawer", async () => {
  answers.set("GET /api/v1/node-types", () => json([...TYPES.filter((t) => t.ref !== "flow.transform@1"), TRANSFORM]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.transform@1", { fields: { old: 1 } }, "map") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "map" }));
  await userEvent.clear(screen.getByLabelText("Name: old"));
  await userEvent.type(screen.getByLabelText("Name: old"), "new");
  await userEvent.keyboard("{Escape}");
  expect(stepConfig("map")).toEqual({ fields: { new: 1 } });
});

it("asks before leaving with an edit it can't apply", async () => {
  await unappliedDuration();
  const decision = mayLeave();
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  expect(ask.textContent).toContain("wait · Duration, in seconds: A whole number, like 42.");
  await userEvent.click(within(ask).getByRole("button", { name: "Stay" }));
  expect(await decision).toBe(false);
  expect(screen.getByLabelText<HTMLInputElement>("Duration, in seconds").value).toBe("5x"); // still there to fix
});

it("settles what's typed while leaving waits for a save", async () => {
  let answer: () => void = () => undefined;
  answers.set(`PUT ${BASE}/draft`, () =>
    new Promise<Response>((resolve) => {
      answer = () => resolve(json({ draft_revision: 2, unpublished_changes: true, graph_hash: "h2", active_version_id: null, active_version_number: null }));
    }),
  );
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "0"); // 50: a save, held unanswered
  const decision = mayLeave(); // waits on that save
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "x"); // typed meanwhile: can't be applied
  await act(() => Promise.resolve(answer())); // the held save answers, inside an async act
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  expect(ask.textContent).toContain("wait · Duration, in seconds: A whole number, like 42.");
  await userEvent.click(within(ask).getByRole("button", { name: "Stay" }));
  expect(await decision).toBe(false);
});

it("settles what's typed during a save against the draft that save made, never an older one", async () => {
  const PAIR = typeWith(
    { type: "object", properties: { first: { title: "First" }, second: { title: "Second" } } },
    { ref: "acme.pair@1", type: "acme.pair", title: "Pair" },
  );
  let answer: () => void = () => undefined;
  let puts = 0;
  answers.set(`PUT ${BASE}/draft`, () => {
    puts++;
    const saved = json({ draft_revision: puts + 1, unpublished_changes: true, graph_hash: `h${puts + 1}`, active_version_id: null, active_version_number: null });
    return puts === 1 ? new Promise<Response>((resolve) => (answer = () => resolve(saved))) : saved;
  });
  answers.set("GET /api/v1/node-types", () => json([...TYPES, PAIR]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("acme.pair@1", { first: [1], second: [2] }, "pair") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "pair" }));
  await userEvent.clear(screen.getByLabelText("First"));
  await userEvent.paste("[11]"); // focus stays: not applied yet
  const decision = mayLeave(); // applies it, then awaits its save
  await userEvent.clear(screen.getByLabelText("Second"));
  await userEvent.paste("[22]"); // typed while that save is awaited
  await act(() => Promise.resolve(answer())); // the held save answers, inside an async act
  expect(await decision).toBe(true);
  expect(stepConfig("pair")).toEqual({ first: [11], second: [22] }); // never `first: [1]` again
  const last = sent.filter((r) => r.method === "PUT").at(-1)!.body as GraphDoc;
  expect(last.nodes![0]!.config).toEqual({ first: [11], second: [22] });
  act(() => cancelLeaving());
});

it("keeps an edit not applied shown, and counted, when the editor turns read only", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict" }, 409));
  await unappliedDuration(); // "5x" held
  await userEvent.click(screen.getByRole("button", { name: "Move wait right" })); // an edit whose save conflicts
  await screen.findByText(/This draft was changed elsewhere, so your changes since then aren't saved/, {}, { timeout: 3000 }); // after the 1 s save delay
  const field = screen.getByLabelText<HTMLInputElement>("Duration, in seconds");
  expect([field.value, field.disabled]).toEqual(["5x", true]);
  expect(screen.getByRole("button", { name: "1 edit not applied" })).toBeTruthy();
});

it("downloads the edits not applied as a file of their own, and says the draft's file doesn't hold them", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict" }, 409));
  await unappliedDuration();
  await userEvent.click(screen.getByRole("button", { name: "Move wait right" }));
  const banner = (await screen.findByText(/This draft was changed elsewhere, so your changes since then aren't saved/, {}, { timeout: 3000 })).closest<HTMLElement>("[role='alert']")!;
  expect(banner.textContent).toContain("Your version's file doesn't hold the 1 edit not applied: download it separately.");
  await userEvent.click(within(banner).getByRole("button", { name: "Download the edit not applied" }));
  await userEvent.click(within(banner).getByRole("button", { name: "Download my version" }));
  expect(downloads).toEqual(["nightly.unapplied.json", "nightly.draft.json"]);
});

it("goes back to the edits not applied, and from there to the field", async () => {
  await unappliedDuration();
  await userEvent.click(screen.getByRole("button", { name: "Close" }));
  await userEvent.click(screen.getByRole("button", { name: "Export" }));
  await userEvent.click(within(screen.getByRole("dialog", { name: "Edits not applied" })).getByRole("button", { name: "Go back to them" }));
  const list = screen.getByRole("complementary", { name: "Edits not applied" });
  await userEvent.click(within(list).getByRole("button", { name: "Go to it: wait · Duration, in seconds" }));
  expect(within(screen.getByRole("complementary", { name: "wait" })).getByLabelText<HTMLInputElement>("Duration, in seconds").value).toBe("5x");
  expect(downloads).toEqual([]);
});

it("discards a deleted step's edits not applied, and says so", async () => {
  await unappliedDuration();
  await userEvent.click(screen.getByRole("button", { name: "Delete step" }));
  const ask = screen.getByRole("dialog", { name: "Delete a step" });
  expect(ask.textContent).toContain("Its edits not applied yet are discarded too.");
  await userEvent.click(within(ask).getByRole("button", { name: "Delete" }));
  expect(screen.queryByRole("button", { name: /edits? not applied/ })).toBeNull();
});

/** The `wait` step's draft at 5 and its version 1 at 3, whose read the test answers: `answer()`. */
async function slowVersionOfWait() {
  let answer: () => void = () => undefined;
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  answers.set(`GET ${BASE}/versions`, () => json([version(1, true)]));
  answers.set(`GET ${BASE}/versions/v1`, () =>
    new Promise<Response>((resolve) => {
      answer = () => resolve(json({ ...version(1, true), graph: oneStep("flow.delay@1", { duration_s: 3 }), expressions: [] }));
    }),
  );
  await show();
  await userEvent.click(screen.getByRole("button", { name: "Versions" }));
  await userEvent.click(await screen.findByRole("button", { name: "View version 1" })); // its read is held
  await userEvent.click(screen.getByRole("button", { name: "wait" })); // the draft's drawer, meanwhile
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "x"); // "5x": typed while the version is read
  await act(() => Promise.resolve(answer())); // the version arrives
  return screen.getByRole("dialog", { name: "Edits not applied" });
}

it("asks about an edit typed while a version is read, and never shows it in the version", async () => {
  const ask = await slowVersionOfWait();
  expect(ask.textContent).toContain("wait · Duration, in seconds: A whole number, like 42.");
  await userEvent.click(within(ask).getByRole("button", { name: "Discard and view the version" }));
  await screen.findByText("Viewing version 1, read only. The draft is unchanged.");
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  const field = within(screen.getByRole("complementary", { name: "wait" })).getByLabelText<HTMLInputElement>("Duration, in seconds");
  expect([field.value, field.disabled]).toEqual(["3", true]); // the version's own value, never the draft's "5x"
  expect(screen.queryByRole("button", { name: /edits? not applied/ })).toBeNull();
});

it("keeps an edit typed while a version is read, when the person goes back to it", async () => {
  const ask = await slowVersionOfWait();
  await userEvent.click(within(ask).getByRole("button", { name: "Go back to them" }));
  expect(screen.queryByText(/Viewing version 1/)).toBeNull(); // the draft stays on the screen
  expect(screen.getByRole("complementary", { name: "Edits not applied" }).textContent).toContain("5x");
  expect(stepConfig("wait")).toEqual({ duration_s: 5 });
});

it("asks about an edit typed while an export waits for its save", async () => {
  let answer: () => void = () => undefined;
  answers.set(`PUT ${BASE}/draft`, () =>
    new Promise<Response>((resolve) => {
      answer = () => resolve(json({ draft_revision: 2, unpublished_changes: true, graph_hash: "h2", active_version_id: null, active_version_number: null }));
    }),
  );
  answers.set(`GET ${BASE}/export`, () => json({ format: "dewpoint.workflow", format_version: 1, name: "Nightly", graph: {}, bindings: [] }));
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "0"); // 50: a save, held unanswered
  await userEvent.click(screen.getByRole("button", { name: "Export" })); // waits on that save
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "x"); // typed meanwhile: can't be applied
  await act(() => Promise.resolve(answer())); // the save answers
  const ask = await screen.findByRole("dialog", { name: "Edits not applied" });
  expect(ask.textContent).toContain("wait · Duration, in seconds: A whole number, like 42.");
  expect(sent.some((r) => r.path.endsWith("/export"))).toBe(false); // nothing asked for before the person decides
  await userEvent.click(within(ask).getByRole("button", { name: "Discard and export" }));
  await vi.waitFor(() => expect(downloads).toEqual(["nightly.dewpoint.json"]));
});

it("gives focus back to the count when the list of edits not applied closes", async () => {
  await unappliedDuration();
  const count = screen.getByRole("button", { name: "1 edit not applied" });
  await userEvent.click(count);
  await userEvent.click(within(screen.getByRole("complementary", { name: "Edits not applied" })).getByRole("button", { name: "Close" }));
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "1 edit not applied" })));
});

it("keeps focus in the list when its last entry is discarded", async () => {
  await unappliedDuration();
  await userEvent.click(screen.getByRole("button", { name: "1 edit not applied" }));
  const list = screen.getByRole("complementary", { name: "Edits not applied" });
  await userEvent.click(within(list).getByRole("button", { name: "Discard: wait · Duration, in seconds" })); // the count goes too
  await vi.waitFor(() => expect(document.activeElement).toBe(within(list).getByRole("heading", { name: "Edits not applied" })));
});
