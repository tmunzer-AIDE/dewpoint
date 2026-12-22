// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { WorkflowsPage } from "./Workflows";

const NOW = Date.parse("2026-10-06T12:00:00Z");
const row = (over: Record<string, unknown>) => ({
  id: "w1", name: "Nightly", enabled: true, draft_revision: 3, active_version_id: "v2", active_version_number: 2,
  executable: true, blocked_by: [], created_at: "2026-10-01T00:00:00Z", updated_at: "2026-10-06T10:00:00Z",
  unpublished_changes: false, last_run: { id: "run-nightly", status: "succeeded", at: "2026-10-06T11:48:00Z" }, last_simulation: null,
  runs_24h: { live: 4, simulate: 0 }, needs_attention: [], triggers: { schedules: 0, schedules_enabled: 0, webhook_bindings: 0, csv: false }, ...over,
});  // prettier-ignore
const ROWS = [
  row({}),
  row({ id: "w2", name: "Triage", enabled: false, unpublished_changes: true, runs_24h: { live: 1, simulate: 2 },
        last_run: { id: "run-triage", status: "failed", at: "2026-10-06T11:00:00Z" }, last_simulation: { id: "sim-triage", status: "succeeded", at: "2026-10-06T11:30:00Z" },
        needs_attention: ["last_run_failed"] }),
  row({ id: "w3", name: "Sketch", active_version_id: null, active_version_number: null, executable: null,
        unpublished_changes: true, last_run: null, runs_24h: { live: 0, simulate: 0 } }),
];  // prettier-ignore

const START_FORM = {
  workflow_id: "w1", version_id: "v2", version_number: 2, published_at: "2026-10-06T09:00:00Z", published_by: "nadia@corp.test", csv: null, fields: [],
};  // prettier-ignore

const ARCHIVED = [row({ id: "w7", name: "Old report", enabled: false, archived_at: "2026-10-05T12:00:00Z" })];
let copyTaken = false;
let role = "editor";
let sent: { method: string; path: string; body: unknown }[];
let patchAnswer: Response | null;
let exportAnswer: Response | null;

beforeEach(() => {
  role = "editor";
  copyTaken = false;
  sent = [];
  patchAnswer = null;
  exportAnswer = null;
  vi.spyOn(Date, "now").mockReturnValue(NOW);
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    const text = await request.text();
    sent.push({ method: request.method, path, body: text ? JSON.parse(text) : null });
    if (path === "/api/v1/t/t1/workflows/w1/start-form") return new Response(JSON.stringify(START_FORM));
    if (request.method === "POST" && path === "/api/v1/t/t1/workflows/w1/runs") return new Response(JSON.stringify({ id: "r1" }), { status: 202 });
    if (request.method === "PATCH") return patchAnswer ?? new Response(JSON.stringify({ ...ROWS[0], enabled: false, warnings: [] }));
    if (path === "/api/v1/t/t1") return new Response(JSON.stringify({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role }));
    if (path === "/api/v1/trigger-types") return new Response("[]"); // what New workflow offers to start it
    if (path === "/api/v1/t/t1/webhook-endpoints") return new Response(JSON.stringify({ endpoints: [] }));
    if (path === "/api/v1/t/t1/workflows/w2/export") return exportAnswer ?? new Response(JSON.stringify({ format: "dewpoint.workflow", format_version: 1, name: "Triage", graph: {}, bindings: [] }));
    if (path === "/api/v1/t/t1/workflows/w2" && request.method === "GET") return new Response(JSON.stringify({ ...ROWS[1], draft: { nodes: ["kept"] } }));
    if (path === "/api/v1/t/t1/workflows" && request.method === "POST") {
      const taken = (JSON.parse(text) as { name: string }).name === "Triage copy" && copyTaken;
      return taken ? new Response(JSON.stringify({ error: "name_taken" }), { status: 409 }) : new Response(JSON.stringify({ ...ROWS[1], id: "w9", draft: {} }), { status: 201 });
    }
    if (request.method === "POST" && /\/(archive|restore)$/.test(path)) return new Response(JSON.stringify(ROWS[1]));
    if (new URL(request.url).searchParams.get("archived") === "true") return new Response(JSON.stringify(ARCHIVED));
    return new Response(JSON.stringify(ROWS));
  });
});

async function show({ startNew = false } = {}) {
  const root = createRootRoute({ component: () => <WorkflowsPage tenantId="t1" startNew={startNew} /> });
  const editor = createRoute({ getParentRoute: () => root, path: "/t/$tenantId/workflows/$workflowId", component: () => <p>editor</p> });
  const run = createRoute({ getParentRoute: () => root, path: "/t/$tenantId/runs/$runId", component: () => <p>a run</p> });
  const router = createRouter({ routeTree: root.addChildren([editor, run]), history: createMemoryHistory({ initialEntries: ["/"] }) });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  await screen.findByRole("link", { name: "Nightly" });
  return router;
}

const rowOf = (name: string) => screen.getByRole("link", { name }).closest("tr")!;
/** The workflows listed, by the name link in each row's first cell. */
const names = () => screen.getAllByRole("row").slice(1).map((r) => r.querySelector("td a")?.textContent);

it("shows each workflow's version, last run and last 24 hours in words", async () => {
  await show();
  expect(rowOf("Nightly").textContent).toContain("v2");
  expect(rowOf("Nightly").textContent).toContain("Succeeded · 12 min ago");
  expect(rowOf("Triage").textContent).toContain("v2 · unpublished changes");
  expect(rowOf("Triage").textContent).toContain("Failed · 1 h ago");
  expect(rowOf("Triage").textContent).toContain("Simulated: Succeeded · 30 min ago"); // apart, never the last run
  expect(rowOf("Triage").textContent).toContain("1 +2 simulated");
  expect(rowOf("Sketch").textContent).toContain("Not published");
  expect(rowOf("Sketch").textContent).toContain("No runs yet");
});

it("filters by state, with counts, and by name", async () => {
  await show();
  const filters = screen.getByRole("group", { name: "Show" });
  expect(within(filters).getAllByRole("button").map((b) => b.textContent)).toEqual([
    "All 3", "Published 2", "Unpublished changes 2", "Needs attention 1",
  ]);  // prettier-ignore
  await userEvent.click(within(filters).getByRole("button", { name: "Unpublished changes 2" }));
  expect(names()).toEqual(["Triage", "Sketch"]); // never published counts
  await userEvent.click(within(filters).getByRole("button", { name: "Needs attention 1" }));
  expect(screen.queryByRole("link", { name: "Nightly" })).toBeNull();
  expect(screen.getByRole("link", { name: "Triage" })).toBeTruthy();
  await userEvent.click(within(filters).getByRole("button", { name: "All 3" }));
  await userEvent.type(screen.getByLabelText("Filter by name"), "sk");
  expect(names()).toEqual(["Sketch"]);
});

it("lets a publisher switch a workflow off, and says why one can't be switched on", async () => {
  await show();
  await userEvent.click(await within(rowOf("Nightly")).findByRole("switch", { name: "Enable Nightly" }));
  expect(sent.find((r) => r.method === "PATCH")).toEqual({ method: "PATCH", path: "/api/v1/t/t1/workflows/w1", body: { enabled: false } });
  patchAnswer = new Response(
    JSON.stringify({ error: "not_enableable", diagnostics: [{ code: "lifecycle.retired", message: "testkit.echo@1 is retired.", node: null, field: null, fix: null, severity: "error" }] }),
    { status: 422 },
  );  // prettier-ignore
  await userEvent.click(within(rowOf("Triage")).getByRole("switch", { name: "Enable Triage" }));
  expect(sent.filter((r) => r.method === "PATCH").at(-1)?.body).toEqual({ enabled: true });
  expect((await screen.findByRole("alert")).textContent).toContain("Triage can't be switched on: testkit.echo@1 is retired.");
});

it("shows a viewer the state, not the switch", async () => {
  role = "viewer";
  await show();
  await vi.waitFor(() => expect(sent.some((r) => r.path === "/api/v1/t/t1")).toBe(true)); // the role is known
  await vi.waitFor(() => expect(rowOf("Nightly").textContent).toContain("On"));
  expect(within(rowOf("Nightly")).queryByRole("switch")).toBeNull();
});

it("opens New workflow from the address only for who can create one", async () => {
  role = "viewer";
  await show({ startNew: true });
  await vi.waitFor(() => expect(sent.some((r) => r.path === "/api/v1/t/t1")).toBe(true)); // the role is known
  await act(() => Promise.resolve());
  expect(screen.queryByRole("dialog", { name: "New workflow" })).toBeNull();
  cleanup();
  role = "editor";
  await show({ startNew: true });
  expect(await screen.findByRole("dialog", { name: "New workflow" })).toBeTruthy();
});

it("exports a workflow as a file named after it", async () => {
  const createObjectURL = vi.fn(() => "blob:test");
  Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  await show();
  await userEvent.click(within(rowOf("Triage")).getByRole("button", { name: "Actions for Triage" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Export" }));
  await vi.waitFor(() => expect(click).toHaveBeenCalled());
  expect((click.mock.instances[0] as unknown as HTMLAnchorElement).download).toBe("triage.dewpoint.json");
});

it("says why a workflow can't be exported as a portable file", async () => {
  exportAnswer = new Response(
    JSON.stringify({ error: "not_portable", problems: [{ reason: "unknown_type", binding: null, node: "n1", field: null }] }),
    { status: 422 },
  );  // prettier-ignore
  await show();
  await userEvent.click(within(rowOf("Triage")).getByRole("button", { name: "Actions for Triage" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Export" }));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "Triage can't be exported as a portable file: it has steps of a type this server doesn't know. Open it to download the draft as it is.",
  );
});

it("says how long a start form's field's name may be to export (#142)", async () => {
  const field = `/settings/input_schema/properties/${"n".repeat(138)}/x-dewpoint-picker/connection`;
  exportAnswer = new Response(JSON.stringify({ error: "not_portable", problems: [{ reason: "name_too_long", binding: null, node: null, field }] }), { status: 422 });
  await show();
  await userEvent.click(within(rowOf("Triage")).getByRole("button", { name: "Actions for Triage" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Export" }));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "Triage can't be exported as a portable file: it has a field whose name is too long to carry its connection. A name of 137 characters or fewer exports. Open it to download the draft as it is.",
  );
});

it("offers New workflow to editors, and opens it when asked by the URL", async () => {
  await show();
  await userEvent.click(await screen.findByRole("button", { name: "New workflow" }));
  expect(screen.getByRole("dialog", { name: "New workflow" })).toBeTruthy();
});

it("offers no New workflow to a viewer", async () => {
  role = "viewer";
  await show();
  await screen.findByRole("link", { name: "Nightly" });
  expect(screen.queryByRole("button", { name: "New workflow" })).toBeNull();
});

it("names what starts each workflow besides a person, and says why one needs attention, as the WorkflowsList board does", async () => {
  vi.mocked(globalThis.fetch).mockImplementation((input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    if (path === "/api/v1/t/t1") return Promise.resolve(new Response(JSON.stringify({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role })));
    return Promise.resolve(new Response(JSON.stringify([
      row({ triggers: { schedules: 0, schedules_enabled: 0, webhook_bindings: 1, csv: false } }),
      row({ id: "w2", name: "Triage", needs_attention: ["last_run_failed"], triggers: { schedules: 2, schedules_enabled: 2, webhook_bindings: 1, csv: false } }),
      row({ id: "w3", name: "Audit", needs_attention: ["schedule_sync_failed"], triggers: { schedules: 1, schedules_enabled: 1, webhook_bindings: 0, csv: false } }),
      row({ id: "w4", name: "Rename", triggers: { schedules: 0, schedules_enabled: 0, webhook_bindings: 0, csv: true } }),
    ])));
  });
  await show();
  expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Name", "Trigger", "Version", "Last run", "Last 24 h", "Enabled", "Actions"]);
  expect(rowOf("Nightly").cells[1]!.textContent).toBe("Webhook");
  expect(rowOf("Triage").cells[1]!.textContent).toBe("2 schedules · 1 webhook");
  expect(rowOf("Triage").cells[0]!.textContent).toContain("Needs attention: its last run failed.");
  expect(rowOf("Audit").cells[0]!.textContent).toContain("Needs attention: a schedule couldn't be synced.");
  expect(rowOf("Rename").cells[1]!.textContent).toBe("CSV file");
});

it("links each workflow's last run, and its last simulation, to their pages (the runs design §5.1)", async () => {
  await show();
  expect(within(rowOf("Triage")).getByRole("link", { name: "Failed · 1 h ago" }).getAttribute("href")).toBe("/t/t1/runs/run-triage");
  expect(within(rowOf("Triage")).getByRole("link", { name: "Simulated: Succeeded · 30 min ago" }).getAttribute("href")).toBe("/t/t1/runs/sim-triage");
});

it("gives each of those links a target of at least 24 px, one above the other (WCAG 2.5.8)", async () => {
  await show();
  for (const name of ["Failed · 1 h ago", "Simulated: Succeeded · 30 min ago"]) {
    expect(within(rowOf("Triage")).getByRole("link", { name }).className).toMatch(/(?:^|\s)min-h-\[24px\](?:\s|$)/);
  }
});

it("offers Start… on each row that can start, to the roles that hold run.start (the run form design §5.1)", async () => {
  role = "operator";
  await show();
  expect(within(rowOf("Nightly")).getByRole("button", { name: "Start a run of Nightly" }).textContent).toBe("Start…");
  expect(within(rowOf("Triage")).queryByRole("button", { name: /Start a run/ })).toBeNull(); // switched off
  expect(within(rowOf("Sketch")).queryByRole("button", { name: /Start a run/ })).toBeNull(); // never published
  cleanup();
  role = "viewer";
  await show();
  expect(screen.queryByRole("button", { name: /Start a run/ })).toBeNull();
});

it("starts a run from its row and lands on its page (the run form design §5.2)", async () => {
  const router = await show();
  await userEvent.click(screen.getByRole("button", { name: "Start a run of Nightly" }));
  const form = await screen.findByRole("dialog", { name: "Start a run" });
  expect(within(form).getByText("Nightly")).toBeTruthy();
  await userEvent.click(await within(form).findByRole("button", { name: "Start the live run" }));
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/runs/r1"));
  expect(sent.filter((r) => r.method === "POST").map((r) => r.path)).toEqual(["/api/v1/t/t1/workflows/w1/runs"]);
});

const choose = async (name: string, action: string) => {
  await userEvent.click(within(rowOf(name)).getByRole("button", { name: `Actions for ${name}` }));
  await userEvent.click(await screen.findByRole("menuitem", { name: action }));
};

it("archives a workflow from its menu, for who may publish", async () => {
  role = "admin";
  await show();
  await choose("Triage", "Archive");
  await vi.waitFor(() => expect(sent.some((r) => r.method === "POST" && r.path === "/api/v1/t/t1/workflows/w2/archive")).toBe(true));
  cleanup();
  role = "viewer"; // reads and exports: neither copies a workflow nor archives one
  await show();
  await userEvent.click(within(rowOf("Triage")).getByRole("button", { name: "Actions for Triage" }));
  expect(await screen.findByRole("menuitem", { name: "Export" })).toBeTruthy();
  expect(screen.queryByRole("menuitem", { name: "Duplicate" })).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "Archive" })).toBeNull();
});

it("lists the archived workflows apart, each restored from its row", async () => {
  role = "admin";
  await show();
  await userEvent.click(screen.getByRole("button", { name: "Archived" }));
  const old = (await screen.findByRole("link", { name: "Old report" })).closest("tr")!;
  expect(screen.getByRole("region", { name: "Archived workflows" })).toBeTruthy();
  expect(old.textContent).toContain("Archived yesterday");
  expect(within(old).queryByRole("switch")).toBeNull(); // not switched on from here: restored first
  await userEvent.click(within(old).getByRole("button", { name: "Restore Old report" }));
  await vi.waitFor(() => expect(sent.some((r) => r.method === "POST" && r.path === "/api/v1/t/t1/workflows/w7/restore")).toBe(true));
  await userEvent.click(screen.getByRole("button", { name: "Back to workflows" }));
  expect(await screen.findByRole("link", { name: "Nightly" })).toBeTruthy();
});

it("duplicates a workflow's draft under the next free name, and opens the copy", async () => {
  copyTaken = true;
  const router = await show();
  await choose("Triage", "Duplicate");
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/t/t1/workflows/w9"));
  const made = sent.filter((r) => r.method === "POST" && r.path === "/api/v1/t/t1/workflows");
  expect(made.map((r) => r.body)).toEqual([
    { name: "Triage copy", draft: { nodes: ["kept"] } },
    { name: "Triage copy 2", draft: { nodes: ["kept"] } },
  ]);
});
