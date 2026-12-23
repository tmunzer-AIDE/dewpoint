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
/** The session's state while someone signs in; null: these tests' usual session. */
let signingIn: "none" | "mfa_pending" | "enroll_required" | "active" | null;
/** Where a password leaves the session: at its second factor, or at setting one up. */
let afterPassword: "mfa_pending" | "enroll_required";

beforeEach(() => {
  sent = [];
  held = new Map();
  holding = new Set();
  sessionGone = false;
  roles = {};
  signingIn = null;
  afterPassword = "mfa_pending";
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    const key = `${request.method} ${path}`;
    const text = await request.text();
    sent.push({ method: request.method, path, body: text ? JSON.parse(text) : null });
    if (holding.has(key)) return new Promise<Response>((resolve) => held.set(key, resolve));
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    if (signingIn !== null) {
      if (key === "GET /api/v1/auth/session") return signingIn === "none" ? json({ error: "unauthorized" }, 401) : json({ ...SESSION, state: signingIn });
      if (key === "POST /api/v1/auth/login") signingIn = afterPassword;
      else if (key === "POST /api/v1/auth/mfa/totp" || key === "POST /api/v1/auth/mfa/recovery") signingIn = "active";
      else if (key === "POST /api/v1/auth/mfa/totp/confirm") {
        signingIn = "active";
        return json({ state: signingIn, recovery_codes: ["first-code", "second-code"] });
      }
      if (/^POST \/api\/v1\/auth\/(?:login|mfa\/totp|mfa\/recovery)$/.test(key)) return json({ ...SESSION, state: signingIn });
      if (key === "POST /api/v1/auth/mfa/totp/enroll") return json({ otpauth_uri: "otpauth://totp/Dewpoint:ops?secret=MADEUP" });
    }
    if (signingIn === "none" && path.startsWith("/api/v1/oauth/")) return json({ error: "unauthorized" }, 401);
    if (key === "POST /api/v1/oauth/authorize/check") {
      return json({
        client: { name: "Claude Code", host: "claude.ai" }, redirect_host: "localhost", loopback: true, scopes: ["read"],
        tenants: [{ id: "t1", name: "Acme Retail", role: "owner", scopes: ["read", "draft", "run"] }], second_factor: true,
      });
    }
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
  expect(tabs.getAllByRole("link").map((l) => l.textContent)).toEqual(["Members & roles", "Webhook endpoints", "Users", "Audit log", "Data retention", "Connected apps"]);
  await userEvent.click(tabs.getByRole("link", { name: "Audit log" }));
  expect(await screen.findByRole("heading", { name: "Audit log" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/settings/audit");
  expect(await screen.findByText("Nothing is recorded yet.")).toBeTruthy();
  await userEvent.click(tabs.getByRole("link", { name: "Data retention" }));
  expect(await screen.findByRole("heading", { name: "Data retention" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/settings/retention");
  await userEvent.click(tabs.getByRole("link", { name: "Connected apps" }));
  expect(await screen.findByRole("heading", { name: "Connected apps" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/t/t1/settings/apps");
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

// A state of digits only: read as a number, it would come back changed.
const CONSENT =
  "/oauth/authorize?client_id=https%3A%2F%2Fclaude.ai%2Fclient.json&redirect_uri=http%3A%2F%2Flocalhost%3A4123%2Fcb" +
  "&response_type=code&scope=read+run&state=12345678901234567890";

async function password() {
  await userEvent.type(await screen.findByTestId("login-email"), "ops@example.com");
  await userEvent.type(screen.getByTestId("login-password"), "made-up-for-this-test");
  await userEvent.click(screen.getByTestId("login-submit"));
}

async function expectConsent(router: ReturnType<typeof showApp>) {
  expect(await screen.findByRole("heading", { level: 1, name: "Claude Code wants to use Dewpoint as you" })).toBeTruthy();
  const { pathname, search } = router.history.location;
  expect(pathname + search).toBe(CONSENT);
  expect(sent.findLast((r) => r.path === "/api/v1/oauth/authorize/check")!.body).toEqual({
    client_id: "https://claude.ai/client.json", redirect_uri: "http://localhost:4123/cb", response_type: "code",
    scope: "read run", state: "12345678901234567890",
  });
}

const returnOf = (router: ReturnType<typeof showApp>) => new URLSearchParams(router.history.location.search).get("return");

it.each(["an authenticator code", "a recovery code"])("comes back to the consent page after a password and %s", async (factor) => {
  signingIn = "none";
  const router = showApp(CONSENT);
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/login"));
  expect(returnOf(router)).toBe(CONSENT);
  await password();
  const code = await screen.findByTestId("totp-code");
  expect(returnOf(router)).toBe(CONSENT);
  if (factor === "a recovery code") await userEvent.click(screen.getByRole("button", { name: "Use a recovery code" }));
  await userEvent.type(code, "123456");
  await userEvent.click(screen.getByTestId("totp-submit"));
  await expectConsent(router);
});

it("comes back to the consent page after a first second factor and its recovery codes", async () => {
  signingIn = "none";
  afterPassword = "enroll_required";
  const router = showApp(CONSENT);
  await password();
  await userEvent.click(await screen.findByTestId("totp-start"));
  expect(router.state.location.pathname).toBe("/enroll");
  await userEvent.type(await screen.findByTestId("totp-code"), "123456");
  await userEvent.click(screen.getByTestId("totp-submit"));
  await userEvent.click(await screen.findByTestId("recovery-ack"));
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  await expectConsent(router);
});

it.each(["mfa_pending", "enroll_required"] as const)("carries the consent page's address when the session is %s", async (state) => {
  signingIn = state;
  const router = showApp(CONSENT);
  await vi.waitFor(() => expect(router.state.location.pathname).toBe(state === "mfa_pending" ? "/mfa" : "/enroll"));
  expect(returnOf(router)).toBe(CONSENT);
});

it.each(["https://evil.example", "//evil.example/oauth/authorize?a=1", "/t/t1/connections"])("goes to the tenants, not to a return of %s", async (address) => {
  signingIn = "none";
  const router = showApp(`/login?return=${encodeURIComponent(address)}`);
  await password();
  await userEvent.type(await screen.findByTestId("totp-code"), "123456");
  await userEvent.click(screen.getByTestId("totp-submit"));
  expect(await screen.findByRole("heading", { level: 1, name: "Tenants" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/tenants");
});

it("keeps no other page's address at sign-in", async () => {
  signingIn = "none";
  const router = showApp("/t/t1/connections");
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/login"));
  expect(router.history.location.search).toBe("");
});

/** Signs in from the page it was sent to, back to the consent page. */
async function signInAgain(router: ReturnType<typeof showApp>) {
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/login"));
  expect(returnOf(router)).toBe(CONSENT);
  sent = [];
  await password();
  await userEvent.type(await screen.findByTestId("totp-code"), "123456");
  await userEvent.click(screen.getByTestId("totp-submit"));
  await expectConsent(router);
}

it.each(["Allow", "Cancel"])("goes to sign-in and back when the session has ended by the time of %s", async (name) => {
  signingIn = "active";
  const router = showApp(CONSENT);
  await screen.findByRole("heading", { level: 1, name: /Claude Code/ });
  signingIn = "none";
  await userEvent.click(screen.getByRole("button", { name }));
  await signInAgain(router);
});

it("goes to sign-in and back when the session has ended by the time the request is checked", async () => {
  signingIn = "active";
  holding.add("POST /api/v1/oauth/authorize/check");
  const router = showApp(CONSENT);
  await vi.waitFor(() => expect(held.has("POST /api/v1/oauth/authorize/check")).toBe(true));
  signingIn = "none";
  holding.clear();
  held.get("POST /api/v1/oauth/authorize/check")!(new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 }));
  await signInAgain(router);
});

const SESSION_KEY = "GET /api/v1/auth/session";
const sessionReads = () => sent.filter((r) => r.path === "/api/v1/auth/session").length;

it("sends one sign-in, one code and one Continue, whatever is clicked while the session is read again", async () => {
  signingIn = "none";
  afterPassword = "enroll_required";
  const router = showApp(CONSENT);
  await screen.findByTestId("login-email");
  const answerSession = async (state: string) => {
    holding.clear();
    await act(() => Promise.resolve(held.get(SESSION_KEY)!(new Response(JSON.stringify({ ...SESSION, state })))));
    held.clear();
  };
  holding.add(SESSION_KEY);
  await password();
  await vi.waitFor(() => expect(held.has(SESSION_KEY)).toBe(true));
  expect(screen.getByTestId("login-passkey")).toHaveProperty("disabled", true);
  await userEvent.click(screen.getByTestId("login-submit"));
  expect(posts().filter((r) => r.path === "/api/v1/auth/login")).toHaveLength(1);
  await answerSession("enroll_required");

  await userEvent.click(await screen.findByTestId("totp-start"));
  await userEvent.type(await screen.findByTestId("totp-code"), "123456");
  await userEvent.click(screen.getByTestId("totp-submit"));
  await userEvent.click(await screen.findByTestId("recovery-ack"));
  holding.add(SESSION_KEY);
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  await vi.waitFor(() => expect(held.has(SESSION_KEY)).toBe(true));
  const reads = sessionReads();
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(sessionReads()).toBe(reads);
  expect(screen.getByRole("button", { name: "Continue" })).toHaveProperty("disabled", true);
  await answerSession("active");
  await expectConsent(router);
});

it("sends one second factor, whatever is clicked while the session is read again", async () => {
  signingIn = "mfa_pending";
  showApp(CONSENT);
  await userEvent.type(await screen.findByTestId("totp-code"), "123456");
  holding.add(SESSION_KEY);
  await userEvent.click(screen.getByTestId("totp-submit"));
  await vi.waitFor(() => expect(held.has(SESSION_KEY)).toBe(true));
  await userEvent.click(screen.getByTestId("totp-submit"));
  expect(posts().filter((r) => r.path === "/api/v1/auth/mfa/totp")).toHaveLength(1);
});
