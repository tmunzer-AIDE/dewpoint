// SPDX-License-Identifier: Apache-2.0
// Saving the draft, leaving the editor, a conflict, and the draft as a file.
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { GraphDoc } from "../../lib/workflows";
import { onAnnounce } from "../../lib/announce";
import { cancelLeaving, mayLeave } from "../../lib/leaving";
import { BASE, WORKFLOW, addTransform, answers, downloads, draftWith, drawn, json, sent, show, steps, setUp } from "./editorHarness";

setUp();

it("saves an edit with the revision it was loaded at, and says so", async () => {
  await show();
  await addTransform();
  expect(screen.getByText("Unsaved changes")).toBeTruthy();
  await vi.waitFor(() => expect(sent.find((r) => r.method === "PUT")).toBeTruthy(), { timeout: 3000 });
  const put = sent.find((r) => r.method === "PUT")!;
  expect(put.headers.get("If-Match")).toBe("1");
  expect((put.body as GraphDoc).nodes!.map((n) => n.key)).toEqual(["transform"]);
  await screen.findByText("Saved · not published");
});

it("opens on the server's draft, never a cached one", async () => {
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft_revision: 7, draft: draftWith("fresh") }));
  await show({ seed: (qc) => qc.setQueryData(["workflow", "t1", "w1"], { ...WORKFLOW, draft: draftWith("old") }) });
  expect(screen.getByRole("button", { name: "fresh" })).toBeTruthy();
  expect(drawn.some((d) => d.doc.nodes?.some((n) => n.key === "old"))).toBe(false);
});

it("keeps its own document when the workflow is read again while it's open", async () => {
  const { qc } = await show();
  await addTransform();
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft_revision: 9, draft: draftWith("other") }));
  await qc.refetchQueries({ queryKey: ["workflow", "t1", "w1"] });
  expect(screen.getByRole("button", { name: "transform" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "other" })).toBeNull();
});

it("saves before leaving through a link, then leaves", async () => {
  const { router } = await show();
  await addTransform();
  expect(screen.getByText("Unsaved changes")).toBeTruthy(); // inside the debounce
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  await screen.findByText("list");
  expect(sent.filter((r) => r.method === "PUT")).toHaveLength(1);
  expect(router.state.location.pathname).toBe("/t/t1/workflows");
});

it("asks before leaving work it couldn't save; staying keeps it", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
  await show();
  await addTransform();
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  expect(within(ask).getByRole("button", { name: "Download my version" })).toBeTruthy();
  await userEvent.click(within(ask).getByRole("button", { name: "Stay" }));
  expect(screen.getByRole("button", { name: "transform" })).toBeTruthy();
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  const again = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  await userEvent.click(within(again).getByRole("button", { name: "Leave without saving" }));
  await screen.findByText("list");
});

it("turns read-only on a conflict, keeping the work downloadable and leaving guarded", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict", draft_revision: 5 }, 409));
  await show();
  await addTransform();
  const alert = await screen.findByRole("alert", {}, { timeout: 3000 });
  expect(alert.textContent).toContain("changed elsewhere");
  expect(screen.queryByRole("button", { name: /Add step/ })).toBeNull();
  expect(within(alert).getByRole("button", { name: "Download my version" })).toBeTruthy();
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  expect(ask.textContent).toContain("changed elsewhere");
  await userEvent.click(within(ask).getByRole("button", { name: "Stay" }));
});

it("answers sign-out's question with the same decision: staying keeps the work", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
  await show();
  await addTransform();
  const decision = mayLeave(); // what the shell's Sign out asks before it revokes anything
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  await userEvent.click(within(ask).getByRole("button", { name: "Stay" }));
  await expect(decision).resolves.toBe(false);
  expect(screen.getByRole("button", { name: "transform" })).toBeTruthy();
});

it("asks once: a navigation after sign-out's \"leave\" goes without asking again", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
  await show();
  await addTransform();
  const decision = mayLeave();
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  await userEvent.click(within(ask).getByRole("button", { name: "Leave without saving" }));
  await expect(decision).resolves.toBe(true);
  await userEvent.click(screen.getByRole("link", { name: "Workflows" })); // as sign-out's navigation to /login
  await screen.findByText("list");
  expect(screen.queryByRole("dialog", { name: "Your latest changes aren't saved" })).toBeNull();
});

it("lets overlapping exits share one question, and a Stay settles every one", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
  await show();
  await addTransform();
  const first = mayLeave();
  const second = mayLeave(); // a second Sign out, or the router's blocker, while the first waits
  const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
  expect(screen.getAllByRole("dialog", { name: "Your latest changes aren't saved" })).toHaveLength(1);
  await userEvent.click(within(ask).getByRole("button", { name: "Stay" }));
  await expect(first).resolves.toBe(false);
  await expect(second).resolves.toBe(false);
  expect(sent.filter((r) => r.method === "PUT")).toHaveLength(1); // one decision, one save tried
  expect(steps().dataset.editable).toBe("true"); // staying holds nothing
});

it("holds the document from an exit's consent until the exit is withdrawn", async () => {
  await show();
  await addTransform();
  await expect(mayLeave()).resolves.toBe(true); // saved first: sign-out may go on, and now awaits logout's answer
  await vi.waitFor(() => expect(steps().dataset.editable).toBe("false"));
  await userEvent.click(screen.getByRole("button", { name: "after transform" })); // an edit, under that consent
  expect(screen.queryByRole("dialog", { name: "Add a step" })).toBeNull();
  await userEvent.keyboard("{Control>}z{/Control}");
  expect(screen.getByRole("button", { name: "transform" })).toBeTruthy(); // undo is held too
  act(() => cancelLeaving()); // logout failed: still signed in
  await vi.waitFor(() => expect(steps().dataset.editable).toBe("true"));
  await userEvent.click(screen.getByRole("button", { name: "after transform" }));
  expect(await screen.findByRole("dialog", { name: "Add a step" })).toBeTruthy();
});

it("asks again after a sign-out that failed", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
  await show();
  await addTransform();
  const decision = mayLeave();
  await userEvent.click(
    within(await screen.findByRole("dialog", { name: "Your latest changes aren't saved" })).getByRole("button", { name: "Leave without saving" }),
  );
  await expect(decision).resolves.toBe(true);
  act(() => cancelLeaving()); // what the shell does when signOut() fails
  await userEvent.click(screen.getByRole("link", { name: "Workflows" }));
  expect(await screen.findByRole("dialog", { name: "Your latest changes aren't saved" })).toBeTruthy();
  expect(screen.queryByText("list")).toBeNull();
});

it("asks before Reload discards the version a conflict kept", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict", draft_revision: 5 }, 409));
  await show();
  await addTransform();
  const alert = await screen.findByRole("alert", {}, { timeout: 3000 });
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft_revision: 5, draft: draftWith("theirs") }));
  await userEvent.click(within(alert).getByRole("button", { name: "Reload" }));
  const ask = screen.getByRole("dialog", { name: "Reload the saved draft" });
  await userEvent.click(within(ask).getByRole("button", { name: "Discard my version and reload" }));
  expect(await screen.findByRole("button", { name: "theirs" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "transform" })).toBeNull();
});

it("stops an export when the latest edits aren't saved, and offers the saved draft by name", async () => {
  answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
  answers.set(`GET ${BASE}/export`, () => json({ format: "dewpoint.workflow", format_version: 1, name: "Nightly", graph: {}, bindings: [] }));
  await show();
  await addTransform();
  await userEvent.click(screen.getByRole("button", { name: "Export" }));
  const stop = await screen.findByRole("alert");
  expect(stop.textContent).toContain("Not exported: your latest edits aren't saved");
  expect(sent.some((r) => r.path.endsWith("/export"))).toBe(false);
  await userEvent.click(within(stop).getByRole("button", { name: "Export the last saved draft" }));
  await vi.waitFor(() => expect(downloads).toEqual(["nightly.dewpoint.json"]));
});

it("offers a draft that can't be made portable as it is, labelled", async () => {
  answers.set(`GET ${BASE}/export`, () =>
    json({ error: "not_portable", problems: [{ reason: "unknown_type", binding: null, node: "id-odd", field: null }] }, 422));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: draftWith("odd") }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "Export" }));
  const stop = await screen.findByRole("alert");
  expect(stop.textContent).toContain("can't be exported as a portable file");
  expect(stop.textContent).toContain("odd");
  await userEvent.click(within(stop).getByRole("button", { name: "Download this draft as it is (not portable)" }));
  expect(downloads).toEqual(["nightly.draft.json"]);
});

it("says a start form's field's name is too long to export, and how long one may be (#142)", async () => {
  const name = "n".repeat(138);
  const field = `/settings/input_schema/properties/${name}/x-dewpoint-picker/connection`;
  answers.set(`GET ${BASE}/export`, () => json({ error: "not_portable", problems: [{ reason: "name_too_long", binding: null, node: null, field }] }, 422));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "Export" }));
  expect((await screen.findByRole("alert")).textContent).toContain(
    `Not exported: it has a field whose name is too long to carry its connection (the start form's field ${name}), so it can't be exported as a portable file. A name of 137 characters or fewer exports.`,
  );
});

// Exits that share one decision each keep their own consent (the owner's review of 315e19f): a router exit sent back
// here releases only its own; a sign-out that joined keeps the document held until it fails or the editor goes.
describe("a sign-out and a router exit sharing one decision", () => {
  const saved = () => json({ draft_revision: 2, unpublished_changes: true, graph_hash: "h2", active_version_id: null, active_version_number: null });
  async function overlapping(order: "router first" | "sign-out first", answer: () => Response) {
    let release: ((r: Response) => void) | undefined;
    answers.set(`PUT ${BASE}/draft`, () => new Promise<Response>((r) => (release = r)));
    const { router } = await show();
    await addTransform();
    let signOut!: Promise<boolean>;
    if (order === "router first") {
      act(() => router.history.push("/away")); // waits for the save, then is sent back here
      signOut = mayLeave();
    } else {
      signOut = mayLeave();
      act(() => router.history.push("/away"));
    }
    await vi.waitFor(() => expect(release).toBeDefined(), { timeout: 3000 });
    release!(answer());
    return { router, signOut };
  }

  it.each(["router first", "sign-out first"] as const)("keeps sign-out's hold when the router exit comes back (%s)", async (order) => {
    const { router, signOut } = await overlapping(order, saved);
    expect(await signOut).toBe(true);
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows/w1"));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(steps().dataset.editable).toBe("false"); // the sign-out may still be logging out: no edit may land
    // The navigation that follows the logout asks nothing again.
    act(() => router.history.push("/t/t1/workflows"));
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows"));
    expect(screen.queryByRole("dialog", { name: "Your latest changes aren't saved" })).toBeNull();
  });

  it.each(["router first", "sign-out first"] as const)("gives the document back when that sign-out fails (%s)", async (order) => {
    const { router, signOut } = await overlapping(order, saved);
    expect(await signOut).toBe(true);
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows/w1"));
    act(() => cancelLeaving());
    await vi.waitFor(() => expect(steps().dataset.editable).toBe("true"));
  });

  it("asks its one question once, for both, and the router's return still leaves sign-out's hold", async () => {
    const { router, signOut } = await overlapping("router first", () => json({ error: "http_error" }, 500));
    const ask = await screen.findByRole("dialog", { name: "Your latest changes aren't saved" });
    await userEvent.click(within(ask).getByRole("button", { name: "Leave without saving" }));
    expect(await signOut).toBe(true);
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows/w1"));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(steps().dataset.editable).toBe("false");
    expect(screen.queryByRole("dialog", { name: "Your latest changes aren't saved" })).toBeNull();
  });
});

// Only leaving the editor is an exit (the owner's review of 6d7766e, correction 2): a navigation that keeps it asks
// nothing and holds nothing, and an exit that never completes gives the document back.
describe("navigations that keep the editor", () => {
  it.each([
    { what: "a hash", to: { hash: "notes" } },
    { what: "a query", to: { search: { triggers: true as const } } },
  ])("leave it editable when only $what changes", async ({ to }) => {
    const { router } = await show();
    await addTransform();
    await act(() => router.navigate({ to: "/t/$tenantId/workflows/$workflowId", params: { tenantId: "t1", workflowId: "w1" }, ...to }));
    expect(router.state.location.pathname).toBe("/t/t1/workflows/w1");
    expect(steps().dataset.editable).toBe("true");
    await userEvent.click(screen.getByRole("button", { name: "after transform" }));
    await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
    expect(screen.getByRole("button", { name: "transform_2" })).toBeTruthy();
  });

  it("keeps it when the same workflow is reached by another spelling of its path", async () => {
    // Opened as /…/w1/ (a bookmark), then picked in the palette as /…/w1: the same route and step, not an exit.
    const { router } = await show({ at: "/t/t1/workflows/w1/" });
    await addTransform();
    act(() => router.history.push("/t/t1/workflows/w1"));
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows/w1"));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(steps().dataset.editable).toBe("true");
  });

  it("gives the document back when an exit doesn't complete", async () => {
    const { router } = await show();
    await addTransform();
    act(() => router.history.push("/away")); // through the blocker: agreed to, then sent back here
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows/w1"));
    await vi.waitFor(() => expect(steps().dataset.editable).toBe("true"));
    await userEvent.click(screen.getByRole("button", { name: "after transform" }));
    await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
    expect(screen.getByRole("button", { name: "transform_2" })).toBeTruthy();
  });
});

// What changes without a key being pressed is said (WCAG 4.1.3): a save that failed, and a notice, through a live
// region that's there before its text (one inserted already holding it often goes unsaid).
describe("status messages", () => {
  it("says when the latest edits aren't saved", async () => {
    const said: string[] = [];
    const stop = onAnnounce((m) => said.push(m));
    try {
      answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
      await show();
      await addTransform();
      await screen.findByText("Not saved", {}, { timeout: 3000 });
      // Said by an effect once the failed status is drawn, so it may come a moment after "Not saved" shows.
      await vi.waitFor(() => expect(said).toContain("Your latest edits aren't saved. Retry is in the toolbar."));
    } finally {
      stop(); // never left listening, whatever failed
    }
  });

  it("keeps the notices' live region in place before any notice", async () => {
    await show();
    expect(screen.getByRole("status", { name: "Notice" }).textContent).toBe("");
  });
});
