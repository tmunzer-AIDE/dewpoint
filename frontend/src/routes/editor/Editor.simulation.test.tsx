// SPDX-License-Identifier: Apache-2.0
// Simulating from the editor, its runs, and Start a run….
import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LOOP } from "../../test/nodeTypes";
import { BASE, TYPES, WORKFLOW, addTransform, answers, detail, draftWith, json, sent, show, steps, unappliedDuration, version, setUp } from "./editorHarness";

let role = "editor";
beforeEach(() => {
  role = "editor";
});
setUp(() => role);

// Simulate step (4d-1c; the simulation design §7.6; the TestTab, TestResult and TestOther boards).
describe("Simulate step", () => {
  const SEEDS = `${BASE}/draft/steps/id-transform/seeds`;
  beforeEach(() => {
    answers.set(`GET ${BASE}/draft/simulations`, () => json([]));
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: draftWith("transform") }));
    answers.set(`GET ${SEEDS}`, () => json({ draft_revision: 1, step_id: "id-transform", refused: null, entries: [] }));
  });

  it("is a Test tab beside Setup and Options, even on a step with nothing to set up", async () => {
    await show();
    await userEvent.click(screen.getByRole("button", { name: "transform" }));
    const drawer = screen.getByRole("complementary", { name: "transform" });
    expect(within(drawer).getAllByRole("tab").map((t) => t.textContent)).toEqual(["Setup", "Options", "Test"]);
    await userEvent.click(within(drawer).getByRole("tab", { name: "Test" }));
    const intro = "Runs transform alone, with these values in place of what the steps before it would give. Simulating it sends nothing.";
    expect(await within(drawer).findByText((_, el) => el?.tagName === "P" && el.textContent === intro)).toBeTruthy();
  });

  it("sends the step's own simulation, saved first, at the revision the save made", async () => {
    const sampled = { pointer: "/vars/region", types: ["string"], required: true, nullable: false, sensitive: false, prefill: { state: "typed", reason: "not_step_output", value: null } };
    answers.set(`GET ${SEEDS}`, () => json({ draft_revision: 1, step_id: "id-transform", refused: null, entries: [sampled] }));
    answers.set(`POST ${BASE}/draft/simulations`, () => json({ id: "r1", workflow_id: "w1", version_id: null, draft_snapshot_id: "s1", draft_revision: 1, target_step_id: "id-transform", mode: "simulate", source: "manual", status: "queued", reason: null, queued_at: "2026-10-15T10:42:05Z", ended_at: null, admission_checks: [] }, 202));
    await show();
    await userEvent.click(screen.getByRole("button", { name: "transform" }));
    const drawer = screen.getByRole("complementary", { name: "transform" });
    await userEvent.click(within(drawer).getByRole("tab", { name: "Test" }));
    await userEvent.type(await within(drawer).findByLabelText("region required text"), "emea");
    await userEvent.click(within(drawer).getByRole("button", { name: "◌ Simulate step" }));
    await vi.waitFor(() => expect(sent.some((r) => r.method === "POST" && r.path === `${BASE}/draft/simulations`)).toBe(true));
    const post = sent.find((r) => r.method === "POST" && r.path === `${BASE}/draft/simulations`)!;
    expect(post.headers.get("If-Match")).toBe("1");
    expect(post.body).toEqual({ target: { step_id: "id-transform", values: { "/vars/region": "emea" }, absent: [] } });
    expect(screen.getByRole("complementary", { name: "transform" })).toBeTruthy(); // the drawer stays: its result comes in the tab
  });

  it("shows a step test's result on the canvas as the step alone (§7.3; the TestResult board)", async () => {
    const request = { id: "r1", workflow_id: "w1", version_id: null, draft_snapshot_id: "s1", draft_revision: 1, target_step_id: "id-transform", mode: "simulate", source: "manual", status: "started", reason: null, queued_at: "2026-10-15T10:42:05Z", ended_at: null, admission_checks: [] };
    const run = { status: "succeeded", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:06Z", error: null, iterations: 0 };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: draftWith("transform", "after") }));
    answers.set(`GET ${BASE}/draft/simulations`, () => json([request]));
    answers.set(`GET ${BASE}/draft/simulations/r1`, () => json({ request, run, cancel_requested: false, read_back: "kept", input: null, seeds: {} }));
    answers.set(`GET ${BASE}/draft/simulations/r1/steps`, () => json({ given: "seeded", steps: [
      { step_id: "id-transform", key: "transform", type: "flow.transform@1", origin: "evaluated", instances: 1, statuses: { succeeded: 1 }, ports: {}, final: { attempt: 1, status: "succeeded" } },
    ] }));  // prettier-ignore
    await show();
    await vi.waitFor(() => expect(steps().dataset.simulated).toBe(JSON.stringify([["id-transform", ["succeeded", "evaluated"]]])));
    expect(steps().dataset.startTags).toBe(""); // the input wasn't given: the step's values were
    expect(screen.getByText("Step test: transform.").parentElement?.textContent).toBe("Step test: transform. Only this step ran. Nothing was sent.");
  });

  it("opens a failed iteration's step on its Test tab, at that iteration (§7.5, §7.6)", async () => {
    const SIM = `${BASE}/draft/simulations`;
    answers.set("GET /api/v1/node-types", () => json([...TYPES, LOOP]));
    const draft = {
      graph_format: 1, edges: [{ from: { node: "id-each", port: "body" }, to: { node: "id-notify" } }],
      nodes: [{ id: "id-each", key: "each", type: "flow.loop@1", config: {}, position: { x: 0, y: 140 } }, { id: "id-notify", key: "notify", type: "flow.transform@1", config: {}, position: { x: 0, y: 280 } }],
    };  // prettier-ignore
    const request = { id: "r1", workflow_id: "w1", version_id: null, draft_snapshot_id: "s1", draft_revision: 1, target_step_id: null, mode: "simulate", source: "manual", status: "started", reason: null, queued_at: "2026-10-15T10:42:05Z", ended_at: null, admission_checks: [] };
    const run = { status: "failed", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:19Z", error: null, iterations: 2 };
    const failed = { step_id: "id-notify", key: "notify", iteration_key: "each:1", attempt: 1, status: "failed", error: { code: "invalid_blocks", message: "Block 2 has no text." } };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft }));
    answers.set(`GET ${SIM}`, () => json([request]));
    answers.set(`GET ${SIM}/r1`, () => json({ request, run, cancel_requested: false, read_back: "kept", input: {}, seeds: null }));
    answers.set(`GET ${SIM}/r1/steps`, () => json({ given: "input", steps: [
      { step_id: "id-each", key: "each", type: "flow.loop@1", origin: "evaluated", instances: 1, statuses: { failed: 1 }, ports: {}, final: { attempt: 1, status: "failed", output: { items: [], failures: [], count: 2 } } },
      { step_id: "id-notify", key: "notify", type: "flow.transform@1", origin: "evaluated", instances: 2, statuses: { succeeded: 1, failed: 1 }, ports: {}, final: null },
    ] }));  // prettier-ignore
    answers.set(`GET ${SIM}/r1/steps/id-notify/instances`, () => json({ total: 2, items: [{ ...failed, iteration_key: "each:0", status: "succeeded", error: null }, failed] }));
    answers.set(`GET ${BASE}/draft/steps/id-notify/seeds`, () => json({ draft_revision: 1, step_id: "id-notify", refused: null, entries: [] }));
    await show();
    await screen.findByRole("button", { name: "Hide the result" });
    await userEvent.click(screen.getByRole("button", { name: "Simulation" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    await userEvent.click(within(panel).getByRole("button", { name: "Iterations of each" }));
    await userEvent.click(await within(panel).findByRole("button", { name: "Open notify, iteration 2" }));
    const drawer = await screen.findByRole("complementary", { name: "notify" });
    expect(within(drawer).getByRole("tab", { name: "Test" }).getAttribute("aria-selected")).toBe("true");
    const found = await within(drawer).findByRole("region", { name: "In your latest simulation" });
    expect(await within(found).findByText("invalid_blocks")).toBeTruthy();
  });

  it("isn't offered to a viewer", async () => {
    role = "viewer";
    await show();
    await userEvent.click(screen.getByRole("button", { name: "transform" }));
    const drawer = screen.getByRole("complementary", { name: "transform" });
    expect(within(drawer).queryByRole("tab", { name: "Test" })).toBeNull();
    expect(within(drawer).getByText("This step has nothing to set up.")).toBeTruthy();
  });
});

// Simulate workflow (4d-1c; the simulation design §7.1; the Main, Preflight and ReadOnly boards).
describe("Simulate workflow", () => {
  const SIM = `${BASE}/draft/simulations`;
  const simRequest = (status: string) => ({
    id: "r1", workflow_id: "w1", version_id: null, draft_snapshot_id: "s1", draft_revision: 2, target_step_id: null,
    mode: "simulate", source: "manual", status, reason: null, queued_at: "2026-10-15T10:42:05Z", ended_at: null,
    admission_checks: [],
  });  // prettier-ignore
  const simState = (status: string) => ({ request: simRequest(status), run: null, cancel_requested: false, read_back: "kept", input: {}, seeds: null });
  beforeEach(() => {
    answers.set(`GET ${SIM}`, () => json([]));
    answers.set(`GET ${BASE}/draft/start-form`, () =>
      json({ workflow_id: "w1", draft_revision: 2, csv: null, fields: [{ name: "site", title: "Site", type: "string", required: false, sensitive: false }] }));
    answers.set("GET /api/v1/trigger-types", () => json([]));
  });

  it("sits just before Publish, and sends the draft as saved, once, with its own key and revision", async () => {
    answers.set(`POST ${SIM}`, () => json(simRequest("queued"), 202));
    answers.set(`GET ${SIM}/r1`, () => json(simState("queued")));
    await show();
    await addTransform();
    const simulate = await screen.findByRole("button", { name: "◌ Simulate workflow" });
    expect(simulate.nextElementSibling?.textContent).toBe("Publish v1");
    await userEvent.click(simulate);
    const dialog = await screen.findByRole("dialog", { name: "Simulate workflow" });
    expect(within(dialog).getByText("Nightly · draft revision 2")).toBeTruthy(); // the save came first
    await userEvent.type(await within(dialog).findByLabelText("Site"), "HQ");
    await userEvent.click(within(dialog).getByRole("button", { name: "◌ Simulate" }));
    await vi.waitFor(() => expect(sent.some((r) => r.method === "POST" && r.path === SIM)).toBe(true));
    const post = sent.findIndex((r) => r.method === "POST" && r.path === SIM);
    expect(sent.findIndex((r) => r.method === "PUT")).toBeLessThan(post);
    expect(sent[post]!.headers.get("If-Match")).toBe("2");
    expect(sent[post]!.headers.get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/);
    expect(sent[post]!.body).toEqual({ input: { site: "HQ" } });
    // One at a time, from this editor (the Main board): until it ends, Simulate waits, saying why.
    expect(await screen.findByText("Your simulation hasn't ended. Simulate again once it has.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "◌ Simulate workflow" }).hasAttribute("disabled")).toBe(true);
  });

  it("opens the Simulation panel once sent, and the strip opens it again while it runs", async () => {
    answers.set(`POST ${SIM}`, () => json(simRequest("queued"), 202));
    answers.set(`GET ${SIM}/r1`, () => json(simState("queued")));
    await show();
    await userEvent.click(await screen.findByRole("button", { name: "◌ Simulate workflow" }));
    const dialog = await screen.findByRole("dialog", { name: "Simulate workflow" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "◌ Simulate" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    expect(await within(panel).findByText("Waiting for a free run slot.")).toBeTruthy();
    await userEvent.click(within(panel).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("complementary", { name: "Simulation" })).toBeNull();
    const strip = screen.getByRole("button", { name: "Simulation" });
    expect(strip.getAttribute("aria-expanded")).toBe("false");
    await userEvent.click(strip);
    expect(await screen.findByRole("complementary", { name: "Simulation" })).toBeTruthy();
  });

  it("shows the result beside each step, under the banner, until it's hidden (§7.3)", async () => {
    const summary = {
      given: "input",
      steps: [{ step_id: "id-transform", key: "transform", type: "flow.transform@1", origin: "evaluated", instances: 1, statuses: { succeeded: 1 }, ports: {}, final: { attempt: 1, status: "succeeded" } }],
    };  // prettier-ignore
    const ended = { ...simState("started"), run: { status: "succeeded", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:19Z", error: null, iterations: 0 } };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft_revision: 2, draft: draftWith("transform") }));
    answers.set(`GET ${SIM}`, () => json([simRequest("started")])); // a reload finds the latest
    answers.set(`GET ${SIM}/r1`, () => json(ended));
    answers.set(`GET ${SIM}/r1/steps`, () => json(summary));
    await show();
    await vi.waitFor(() => expect(steps().dataset.simulated).toBe(JSON.stringify([["id-transform", ["succeeded", "evaluated"]]])));
    expect(steps().dataset.startTags).toBe("input");
    expect(screen.getByText("Hide the result")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Hide the result" }));
    expect(steps().dataset.simulated).toBe("[]");
    expect(screen.getByText("Simulation result hidden · Succeeded · revision 2")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Show the result" }));
    expect(steps().dataset.simulated).toBe(JSON.stringify([["id-transform", ["succeeded", "evaluated"]]]));
  });

  it("lists the result in the Simulation panel, and goes to a step from it (§7.5)", async () => {
    const summary = {
      given: "input",
      steps: [{ step_id: "id-transform", key: "transform", type: "flow.transform@1", origin: "evaluated", instances: 1, statuses: { succeeded: 1 }, ports: {}, final: { attempt: 1, status: "succeeded" } }],
    };  // prettier-ignore
    const ended = { ...simState("started"), run: { status: "succeeded", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:19Z", error: null, iterations: 0 } };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft_revision: 2, draft: draftWith("transform") }));
    answers.set(`GET ${SIM}`, () => json([simRequest("started")]));
    answers.set(`GET ${SIM}/r1`, () => json(ended));
    answers.set(`GET ${SIM}/r1/steps`, () => json(summary));
    await show();
    await screen.findByRole("button", { name: "Hide the result" }); // the simulation's read, ended
    await userEvent.click(screen.getByRole("button", { name: "Simulation" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    const listed = within(panel).getByRole("region", { name: "Steps, in run order" });
    expect(within(listed).getByText("evaluated")).toBeTruthy();
    await userEvent.click(within(listed).getByRole("button", { name: "Go to transform" }));
    await vi.waitFor(() => expect(document.activeElement?.getAttribute("data-item")).toBe("node:id-transform"));
  });

  it("marks a result from before the person's edits, on the canvas and in the panel (§7.7; the Stale board)", async () => {
    const step = (key: string) => ({ step_id: `id-${key}`, key, type: "flow.transform@1", origin: "evaluated", instances: 1, statuses: { succeeded: 1 }, ports: {}, final: { attempt: 1, status: "succeeded" } });
    const options = { timeout_s: null, max_attempts: null, on_error: "fail" };
    const snapshot = {
      id: "s1", workflow_id: "w1", draft_revision: 2, created_at: "", graph_hash: "g", version_hash: "v", cel_profile: "p", engine_abi: 9, node_refs: [], expressions: [],
      graph: { graph_format: 1, edges: [], nodes: [
        { id: "id-transform", key: "transform", type: "flow.transform@1", config: { note: { kind: "literal", value: "old" } }, position: { x: 0, y: 140 }, options },
        { id: "id-kept", key: "kept", type: "flow.transform@1", config: {}, position: { x: 0, y: 280 }, options },
        { id: "id-old", key: "old", type: "flow.transform@1", config: {}, position: { x: 0, y: 420 }, options },
      ] },
    };  // prettier-ignore
    const ended = { ...simState("started"), run: { status: "succeeded", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:19Z", error: null, iterations: 0 } };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft_revision: 3, draft: draftWith("transform", "kept", "added") }));
    answers.set(`GET ${SIM}`, () => json([simRequest("started")]));
    answers.set(`GET ${SIM}/r1`, () => json(ended));
    answers.set(`GET ${SIM}/r1/steps`, () => json({ given: "input", steps: [step("transform"), step("kept"), step("old")] }));
    answers.set(`GET ${BASE}/draft/snapshots/s1`, () => json(snapshot));
    await show();
    await vi.waitFor(() =>
      expect(steps().dataset.simulated).toBe(JSON.stringify([
        ["id-transform", ["succeeded", "evaluated", "changed since"]], ["id-kept", ["succeeded", "evaluated"]], ["id-added", ["new since revision 2: no result"]],
      ])),
    );  // prettier-ignore
    expect(screen.getByText("Before your edits:").parentElement?.textContent).toBe("Before your edits: this result is for revision 2; the draft is at revision 3.");
    await userEvent.click(screen.getByRole("button", { name: "Simulation" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    expect(within(panel).getByText("no longer in the draft")).toBeTruthy();
    expect(panel.textContent).toContain("Simulate again to see the draft as it is.");
  });

  it("stops when the draft was changed elsewhere, and says so (§7.7)", async () => {
    answers.set(`POST ${SIM}`, () => json({ error: "draft_conflict", draft_revision: 7 }, 409));
    await show();
    await userEvent.click(await screen.findByRole("button", { name: "◌ Simulate workflow" }));
    const dialog = await screen.findByRole("dialog", { name: "Simulate workflow" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "◌ Simulate" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    expect(await within(panel).findByText("The draft was changed elsewhere, so it wasn't simulated.")).toBeTruthy();
    expect((await screen.findByRole("alert")).textContent).toContain("changed elsewhere");
  });

  it("shows a refusal's problems, and the Problems panel from it (§7.7; the Refusals board)", async () => {
    const problem = { code: "ref.unknown", message: "A reference to get_sit, which isn't a step.", node: "id-transform", field: null, fix: null, severity: "error" };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: draftWith("transform") }));
    answers.set(`POST ${SIM}`, () => json({ error: "invalid", diagnostics: [problem] }, 422));
    await show();
    await userEvent.click(await screen.findByRole("button", { name: "◌ Simulate workflow" }));
    const dialog = await screen.findByRole("dialog", { name: "Simulate workflow" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "◌ Simulate" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    expect(await within(panel).findByText("Fix 1 problem first: a draft with problems isn't simulated.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "◌ Simulate workflow" }).hasAttribute("disabled")).toBe(false); // nothing runs
    await userEvent.click(within(panel).getByRole("button", { name: "Show the problems" }));
    expect(await screen.findByRole("complementary", { name: "Problems" })).toBeTruthy();
  });

  it("asks Publish's own question about edits not applied, worded for simulating", async () => {
    await unappliedDuration();
    await userEvent.click(screen.getByRole("button", { name: "◌ Simulate workflow" }));
    const ask = screen.getByRole("dialog", { name: "Edits not applied" });
    await userEvent.click(within(ask).getByRole("button", { name: "Discard and simulate" }));
    expect(await screen.findByRole("dialog", { name: "Simulate workflow" })).toBeTruthy();
  });

  it("sends nothing when the save fails, and says so", async () => {
    answers.set(`PUT ${BASE}/draft`, () => json({ error: "http_error" }, 500));
    await show();
    await addTransform();
    await screen.findByText("Not saved", {}, { timeout: 3000 });
    await userEvent.click(screen.getByRole("button", { name: "◌ Simulate workflow" }));
    expect(await screen.findByText("Not simulated: your latest edits aren't saved. Retry the save, then simulate.")).toBeTruthy();
    expect(screen.queryByRole("dialog", { name: "Simulate workflow" })).toBeNull();
    expect(sent.some((r) => r.method === "POST" && r.path === SIM)).toBe(false);
  });

  it("waits while the draft was changed elsewhere", async () => {
    answers.set(`PUT ${BASE}/draft`, () => json({ error: "draft_conflict", draft_revision: 5 }, 409));
    await show();
    await addTransform();
    expect((await screen.findByRole("alert", {}, { timeout: 3000 })).textContent).toContain("changed elsewhere");
    expect(screen.getByRole("button", { name: "◌ Simulate workflow" }).hasAttribute("disabled")).toBe(true);
  });

  it("isn't offered to a viewer, nor on a version's view (the ReadOnly board)", async () => {
    role = "viewer";
    await show();
    expect(screen.queryByRole("button", { name: "◌ Simulate workflow" })).toBeNull();
  });

  it("goes while a version is viewed, and comes back with the draft", async () => {
    answers.set(`GET ${BASE}/versions`, () => json([version(1, true)]));
    answers.set(`GET ${BASE}/versions/v1`, () => json(detail(1, "one")));
    await show();
    await userEvent.click(screen.getByRole("button", { name: "Versions" }));
    await userEvent.click(await screen.findByRole("button", { name: "View version 1" }));
    await screen.findByText("Viewing version 1, read only. The draft is unchanged.");
    expect(screen.queryByRole("button", { name: "◌ Simulate workflow" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Back to the draft" }));
    expect(await screen.findByRole("button", { name: "◌ Simulate workflow" })).toBeTruthy();
  });
});

describe("the runs, from the editor (the runs design §5.1)", () => {
  it("links to the workflow's runs from the toolbar, its filter set", async () => {
    await show();
    expect(screen.getByRole("link", { name: "Runs" }).getAttribute("href")).toBe("/t/t1/runs?workflow=w1");
  });

  it("links the latest simulation's run to its page, from the Simulation panel", async () => {
    const SIM = `${BASE}/draft/simulations`;
    const request = { id: "7c1e9a40-0000-4000-8000-000000000000", workflow_id: "w1", version_id: null, draft_snapshot_id: "s1", draft_revision: 1, target_step_id: null, mode: "simulate", source: "manual", status: "started", reason: null, queued_at: "2026-10-15T10:42:05Z", ended_at: null, admission_checks: [] };
    const run = { status: "succeeded", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:06Z", error: null, iterations: 0 };
    answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: draftWith("transform") }));
    answers.set(`GET ${SIM}`, () => json([request]));
    answers.set(`GET ${SIM}/${request.id}`, () => json({ request, run, cancel_requested: false, read_back: "kept", input: {}, seeds: null }));
    answers.set(`GET ${SIM}/${request.id}/steps`, () => json({ given: "input", steps: [] }));
    const { router } = await show();
    await screen.findByRole("button", { name: "Hide the result" });
    await userEvent.click(screen.getByRole("button", { name: "Simulation" }));
    const panel = await screen.findByRole("complementary", { name: "Simulation" });
    await userEvent.click(within(panel).getByRole("link", { name: "run 7c1e9a40" }));
    await vi.waitFor(() => expect(router.state.location.pathname).toBe(`/t/t1/runs/${request.id}`));
  });
});

// Start a run… (4e-2; the run form design §5.1; the EntryPoints board): the published version, never the draft.
describe("Start a run from the editor", () => {
  const PUBLISHED = { ...WORKFLOW, active_version_id: "v1", active_version_number: 1 };
  const FORM = { workflow_id: "w1", version_id: "v1", version_number: 1, published_at: "2026-10-06T09:00:00Z", published_by: null, csv: null, fields: [] };
  beforeEach(() => {
    answers.set(`GET ${BASE}`, () => json(PUBLISHED));
    answers.set("GET /api/v1/t/t1/workflows", () => json([PUBLISHED]));
    answers.set(`GET ${BASE}/start-form`, () => json(FORM));
    answers.set(`POST ${BASE}/runs`, () => json({ id: "r1" }, 202));
  });

  it("offers Start a run… beside Simulate once published, says the draft differs, and lands on the run", async () => {
    const { router } = await show();
    const start = await screen.findByRole("button", { name: "Start a run…" });
    expect(screen.getByRole("button", { name: "◌ Simulate workflow" }).nextElementSibling).toBe(start);
    await userEvent.click(start);
    expect(await screen.findByText("The draft has changes that aren't published. This run uses version 1, not the draft.")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Start the live run" }));
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/runs/r1"));
  });

  it("offers none on a workflow never published, nor to a role without run.start", async () => {
    answers.set(`GET ${BASE}`, () => json(WORKFLOW));
    answers.set("GET /api/v1/t/t1/workflows", () => json([WORKFLOW]));
    await show();
    await screen.findByRole("button", { name: "◌ Simulate workflow" });
    expect(screen.queryByRole("button", { name: "Start a run…" })).toBeNull();
    cleanup();
    answers.set(`GET ${BASE}`, () => json(PUBLISHED));
    answers.set("GET /api/v1/t/t1/workflows", () => json([PUBLISHED]));
    role = "viewer";
    await show();
    await screen.findByRole("button", { name: "Versions" });
    expect(screen.queryByRole("button", { name: "Start a run…" })).toBeNull();
  });
});
