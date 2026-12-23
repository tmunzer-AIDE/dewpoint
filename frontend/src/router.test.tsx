// SPDX-License-Identifier: Apache-2.0
// The app's own routes, served from memory: what one tenant's screen holds never carries over to another's.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRouter } from "@tanstack/react-router";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { guardLeaving } from "./lib/leaving";
import { routeTree } from "./router";
import { item } from "./test/runs";
import { MIST_TYPE } from "./test/connectionTypes";

const SESSION = {
  auth_methods: ["password", "totp"],
  csrf_token: "csrf-test",
  state: "active",
  user: { id: "u1", email: "admin@example.com", is_platform_admin: true },
};
const TENANTS = [
  { id: "t1", name: "Acme Retail", slug: "acme-retail", role: "owner", require_passkey: false },
  { id: "t2", name: "Acme Lab", slug: "acme-lab", role: "owner", require_passkey: false },
];
const RUN = {
  ...item("r1", "2026-10-16T09:41:12Z", { status: "failed" }), draft_revision: null, outcomes_recorded: true, parent: null, csv: null,
};  // prettier-ignore
const TYPES = [MIST_TYPE];

let sent: { method: string; path: string; body: unknown }[];
/** Answers to hold back, by "METHOD /path": the test settles them. */
let held: Map<string, (r: Response) => void>;
let holding: Set<string>;
let sessionGone: boolean;
/** A tenant's role when it isn't owner, by tenant id. */
let roles: Record<string, string>;
let client: QueryClient;

beforeEach(() => {
  sent = [];
  held = new Map();
  holding = new Set();
  sessionGone = false;
  roles = {};
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    const key = `${request.method} ${path}`;
    const text = await request.text();
    sent.push({ method: request.method, path, body: text ? JSON.parse(text) : null });
    if (holding.has(key)) return new Promise<Response>((resolve) => held.set(key, resolve));
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    if (key === "GET /api/v1/auth/session") return sessionGone ? json({ error: "unauthorized" }, 401) : json(SESSION);
    if (key === "GET /api/v1/tenants") return json(TENANTS);
    if (key === "GET /api/v1/connection-types") return json(TYPES);
    if (/^GET \/api\/v1\/t\/t[12]\/(?:connections|members)$/.test(key)) return json([]);
    if (/^GET \/api\/v1\/t\/t[12]\/workflows$/.test(key)) return json([]);
    if (/^GET \/api\/v1\/t\/t[12]\/webhook-endpoints$/.test(key)) return json({ endpoints: [] });
    if (key === "GET /api/v1/trigger-types") return json([]);
    if (key === "GET /api/v1/node-types") return json([]);
    if (key === "GET /api/v1/t/t1/runs") return json([]);
    if (key === "GET /api/v1/t/t1/runs/r1") return json(RUN);
    if (key === "GET /api/v1/t/t1/audit") return json([]);
    if (key === "GET /api/v1/t/t1/retention") return json({ runs_days: 30, min_days: 1, max_days: 365, default_days: 30 });
    if (key === "GET /api/v1/t/t1/webhook-endpoints/e1/events") return json({ events: [] });
    if (key === "GET /api/v1/t/t1/inbound-usage") {
      return json({
        pending_events: 0, pending_bytes: 0, retained_events: 0, retained_bytes: 0,
        pending_events_max: 50_000, pending_bytes_max: 1024, retained_events_max: 250_000, retained_bytes_max: 1024,
      });
    }
    const tenant = TENANTS.find((t) => key === `GET /api/v1/t/${t.id}`);
    if (tenant) return json({ ...tenant, role: roles[tenant.id] ?? tenant.role });
    return json({ error: "unexpected" }, 500);
  });
});

function showApp(path: string) {
  const router = createRouter({ routeTree, history: createMemoryHistory({ initialEntries: [path] }) });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

async function draftConnection(name: string, token: string) {
  await userEvent.click(await screen.findByRole("button", { name: "Add connection" }));
  await userEvent.type(screen.getByLabelText("Name"), name);
  await userEvent.type(screen.getByLabelText("Organization ID"), "6a1f6c34-6e8e-4b35-9a4c-1f0b8f1f2c11");
  await userEvent.type(screen.getByLabelText("API token"), token);
}

const posts = () => sent.filter((r) => r.method === "POST");

it("drops an unsaved connection draft when the tenant changes, so it can't be saved to the other tenant", async () => {
  const router = showApp("/t/t1/connections");
  await draftConnection("Acme Prod", "tok_acme");
  await act(() => router.navigate({ to: "/t/$tenantId/connections", params: { tenantId: "t2" } }));
  await screen.findByRole("button", { name: "Add connection" });
  expect(screen.queryByRole("form", { name: "Add connection" })).toBeNull();
  // The new tenant's form starts empty, and its save carries only what was typed for it.
  await draftConnection("Lab", "tok_lab");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(posts()).toEqual([{
    method: "POST",
    path: "/api/v1/t/t2/connections",
    body: {
      type: "mist", name: "Lab", config: { cloud: "global_01", org_id: "6a1f6c34-6e8e-4b35-9a4c-1f0b8f1f2c11" },
      secret: { api_token: "tok_lab" },
    },
  }]);
});

it("lets a save still on its way for one tenant leave the next tenant's form alone", async () => {
  holding.add("POST /api/v1/t/t1/connections");
  const router = showApp("/t/t1/connections");
  await draftConnection("Acme Prod", "tok_acme");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(held.has("POST /api/v1/t/t1/connections")).toBe(true));
  await act(() => router.navigate({ to: "/t/$tenantId/connections", params: { tenantId: "t2" } }));
  await draftConnection("Lab", "tok_lab");
  // Acme's answer arrives now: it must not close or clear Lab's form.
  await act(async () => {
    held.get("POST /api/v1/t/t1/connections")!(new Response(JSON.stringify({ id: "c1" }), { status: 201 }));
    await new Promise((settled) => setTimeout(settled, 50)); // the old screen's success handlers have run
  });
  expect(screen.getByRole("form", { name: "Add connection" })).toBeTruthy();
  expect(screen.getByLabelText("Name")).toHaveProperty("value", "Lab");
  expect(screen.getByLabelText("API token")).toHaveProperty("value", "tok_lab");
  expect(posts().map((r) => r.path)).toEqual(["/api/v1/t/t1/connections"]);
});

it("drops a member being added when the tenant changes", async () => {
  const router = showApp("/t/t1/settings/members");
  await userEvent.type(await screen.findByLabelText("Email"), "new@corp.test");
  await act(() => router.navigate({ to: "/t/$tenantId/settings/members", params: { tenantId: "t2" } }));
  await screen.findByRole("heading", { name: /Settings · Acme Lab/ });
  expect(await screen.findByLabelText("Email")).toHaveProperty("value", "");
});

it("opens a tenant on its workflows", async () => {
  const router = showApp("/t/t1");
  expect(await screen.findByRole("heading", { level: 1, name: "Workflows" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/workflows");
});

it("opens a tenant chosen from the tenants page on its workflows (4b ruling 19; ledger M6)", async () => {
  const router = showApp("/tenants");
  await userEvent.click(await screen.findByRole("link", { name: "Acme Lab" }));
  expect(await screen.findByRole("heading", { level: 1, name: "Workflows" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t2/workflows");
});

it("never opens a workflow whose creation answers after its tenant was left", async () => {
  holding.add("POST /api/v1/t/t1/workflows");
  const router = showApp("/t/t1/workflows?new=true");
  const dialog = await screen.findByRole("dialog", { name: "New workflow" });
  await userEvent.type(within(dialog).getByLabelText("Name"), "Nightly report");
  await userEvent.click(within(dialog).getByRole("button", { name: "Create and open" }));
  await vi.waitFor(() => expect(held.has("POST /api/v1/t/t1/workflows")).toBe(true));
  await act(() => router.navigate({ to: "/t/$tenantId/workflows", params: { tenantId: "t2" } }));
  act(() => {
    held.get("POST /api/v1/t/t1/workflows")!(new Response(JSON.stringify({ id: "w9", name: "Nightly report" }), { status: 201 }));
  });
  await new Promise((r) => setTimeout(r, 100));
  expect(router.state.location.pathname).toBe("/t/t2/workflows");
  expect(screen.getAllByRole("status").map((s) => s.textContent ?? "").join(" ")).not.toContain("Created");
});

it("leaves unsaved editor work on screen when the session ends, and says so", async () => {
  const stop = guardLeaving({ unsaved: () => true, decide: () => Promise.resolve(true) });
  try {
    const router = showApp("/t/t1/connections");
    await screen.findByRole("button", { name: "Add connection" });
    sessionGone = true;
    await act(() => client.invalidateQueries({ queryKey: ["session"] }));
    expect((await screen.findByRole("alert", { name: "Session ended" })).textContent).toContain("Your session has ended");
    expect(router.state.location.pathname).toBe("/t/t1/connections");
  } finally {
    stop();
  }
});

it("goes to sign-in when the session ends with nothing unsaved", async () => {
  const router = showApp("/t/t1/connections");
  await screen.findByRole("button", { name: "Add connection" });
  sessionGone = true;
  await act(() => client.invalidateQueries({ queryKey: ["session"] }));
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/login"));
});

it("opens Settings → Webhook endpoints from its tab (4c-3b)", async () => {
  const router = showApp("/t/t1/settings/members");
  await userEvent.click(await screen.findByRole("link", { name: "Webhook endpoints" }));
  expect(await screen.findByRole("heading", { name: "Webhook endpoints" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/settings/webhooks");
});

it("offers Settings' tabs in order, and opens the audit log and the retention from theirs", async () => {
  const router = showApp("/t/t1/settings/members");
  const tabs = within(await screen.findByRole("navigation", { name: "Settings" }));
  await tabs.findByRole("link", { name: "Audit log" }); // once the role is known
  expect(tabs.getAllByRole("link").map((l) => l.textContent)).toEqual(["Members & roles", "Webhook endpoints", "Users", "Audit log", "Data retention"]);
  await userEvent.click(tabs.getByRole("link", { name: "Audit log" }));
  expect(await screen.findByRole("heading", { name: "Audit log" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/settings/audit");
  expect(await screen.findByText("Nothing is recorded yet.")).toBeTruthy();
  await userEvent.click(tabs.getByRole("link", { name: "Data retention" }));
  expect(await screen.findByRole("heading", { name: "Data retention" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/settings/retention");
});

it.each(["editor", "operator", "viewer"])("hides the Audit log tab from a %s, who still has Data retention; a direct visit says they have no access", async (role) => {
  roles = { t1: role };
  showApp("/t/t1/settings/audit");
  expect(await screen.findByText(/You don't have access to the audit log/)).toBeTruthy();
  const tabs = within(screen.getByRole("navigation", { name: "Settings" }));
  expect(tabs.queryByRole("link", { name: "Audit log" })).toBeNull();
  expect(tabs.getByRole("link", { name: "Data retention" })).toBeTruthy();
  expect(sent.some((r) => r.path.endsWith("/audit"))).toBe(false);
});

it("opens an endpoint's events at their own address, under the Webhook endpoints tab", async () => {
  showApp("/t/t1/settings/webhooks/e1/events");
  expect(await screen.findByRole("heading", { name: "Webhook events" })).toBeTruthy();
  const tab = within(screen.getByRole("navigation", { name: "Settings" })).getByRole("link", { name: "Webhook endpoints" });
  expect(tab.className).toContain("border-accent");
  // The fake tenant has no endpoint e1: the page says so, and leads back.
  expect(await screen.findByText("This tenant has no such endpoint.")).toBeTruthy();
  await userEvent.click(screen.getByRole("link", { name: "Back to Webhook endpoints" }));
  expect(await screen.findByRole("heading", { name: "Webhook endpoints" })).toBeTruthy();
});

// A lazy page's first load compiles its chunk (a run's page: the canvas, React Flow, the drawer): longer than the
// default second under a loaded machine.
const LAZY = { timeout: 5000 };

it("opens the Runs page from the rail (the runs design §5.1)", async () => {
  const router = showApp("/t/t1/workflows");
  await userEvent.click(await screen.findByRole("link", { name: "Runs" }));
  expect(await screen.findByRole("heading", { level: 1, name: "Runs" }, LAZY)).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/runs");
});

it("keeps a link's filters, dropping a value it doesn't know (§5.1)", async () => {
  const router = showApp("/t/t1/runs?status=failed&mode=bogus");
  expect(await screen.findByRole("heading", { level: 1, name: "Runs" }, LAZY)).toBeTruthy();
  expect(router.state.matches.at(-1)!.search).toEqual({ status: "failed" });
});

it("opens a run's page beside the compact rail, as the editor's (§5.1; the owner's answer 6)", async () => {
  const router = showApp("/t/t1/runs/r1");
  expect(await screen.findByRole("heading", { level: 1, name: "AP offline triage" }, LAZY)).toBeTruthy();
  expect(router.state.matches.some((m) => m.staticData.compactRail === true)).toBe(true);
});
