// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from "@tanstack/react-router";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { UsersPage } from "./Users";

const USERS = [
  { id: "u1", email: "admin@example.com", is_platform_admin: true, created_at: "2026-12-01T09:00:00+00:00" },
  { id: "u2", email: "ops@example.com", is_platform_admin: false, created_at: "2026-12-20T09:00:00+00:00" },
];

let sent: { method: string; path: string; body: unknown }[];
let refuse: ((method: string, path: string) => Response | null) | null;

beforeEach(() => {
  sent = [];
  refuse = null;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    if (request.method !== "GET") sent.push({ method: request.method, path, body: await request.json() });
    const refused = refuse?.(request.method, path);
    if (refused) return refused;
    if (request.method === "GET") return new Response(JSON.stringify(USERS));
    if (path.endsWith("/password")) return new Response(null, { status: 204 });
    return new Response(JSON.stringify({ ...USERS[1], id: "u3", email: "new@example.com" }), { status: 201 });
  });
});

function show() {
  // The page links to Members & roles: it needs a router around it.
  const root = createRootRoute();
  const page = createRoute({ getParentRoute: () => root, path: "/", component: () => <UsersPage tenantId="t1" /> });
  const members = createRoute({ getParentRoute: () => root, path: "/t/$tenantId/settings/members", component: () => null });
  const router = createRouter({ routeTree: root.addChildren([page, members]), history: createMemoryHistory({ initialEntries: ["/"] }) });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

it("lists every account, a platform admin said as one", async () => {
  show();
  await screen.findByText("ops@example.com");
  const rows = screen.getAllByRole("row").slice(1);
  expect(rows.map((r) => within(r).getAllByRole("cell").slice(0, 2).map((c) => c.textContent))).toEqual([
    ["admin@example.com", "Platform admin"],
    ["ops@example.com", "User"],
  ]);
  expect(document.title).toBe("Users · Dewpoint");
});

it("adds a user, forgets the typed password, and says where their role is given", async () => {
  show();
  await screen.findByText("ops@example.com");
  await userEvent.type(screen.getByLabelText("Email"), "new@example.com");
  await userEvent.type(screen.getByLabelText("Password"), "copper-lantern-meadow-77");
  await userEvent.click(screen.getByRole("button", { name: "Add user" }));
  expect((await screen.findByRole("status")).textContent).toBe(
    "new@example.com was added. Give them a role in this tenant under Members & roles.",
  );
  expect(sent).toEqual([{ method: "POST", path: "/api/v1/admin/users", body: { email: "new@example.com", password: "copper-lantern-meadow-77" } }]);
  expect(screen.getByLabelText("Password")).toHaveProperty("value", "");
});

it("says why a password was refused, in words, and that an email is taken", async () => {
  refuse = (method) =>
    method === "POST" && sent.length === 1 ? new Response(JSON.stringify({ error: "password_policy", violations: ["min_length", "contains_email"] }), { status: 422 })
    : method === "POST" ? new Response(JSON.stringify({ error: "email_taken" }), { status: 409 }) : null;
  show();
  await screen.findByText("ops@example.com");
  await userEvent.type(screen.getByLabelText("Email"), "ops@example.com");
  await userEvent.type(screen.getByLabelText("Password"), "ops");
  await userEvent.click(screen.getByRole("button", { name: "Add user" }));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "The password was refused. Use at least 12 characters. Leave the email's name out of it.",
  );
  await userEvent.click(screen.getByRole("button", { name: "Add user" }));
  await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("An account with this email exists."));
});

it("sets a new password for a user, once confirmed, and says their sessions ended", async () => {
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Set password of ops@example.com" }));
  expect(sent).toHaveLength(0);
  await userEvent.type(screen.getByLabelText("New password"), "copper-lantern-meadow-77");
  await userEvent.click(screen.getByRole("button", { name: "Set password", hidden: true }));
  await waitFor(() =>
    expect(sent).toEqual([{ method: "POST", path: "/api/v1/admin/users/u2/password", body: { password: "copper-lantern-meadow-77" } }]),
  );
  expect((await screen.findByRole("status")).textContent).toBe("ops@example.com has a new password. Their sessions were ended.");
});

it("says so when the users can't be loaded: someone who isn't a platform admin", async () => {
  refuse = (method) => (method === "GET" ? new Response(JSON.stringify({ error: "forbidden" }), { status: 403 }) : null);
  show();
  expect((await screen.findByRole("alert")).textContent).toContain("The users couldn't be loaded");
  expect(screen.queryByRole("table")).toBeNull();
});

it("asks for the admin's second factor when it wasn't proven just now, then sets the password", async () => {
  refuse = (method, path) =>
    method === "POST" && path.endsWith("/password") && sent.filter((r) => r.path.endsWith("/password")).length === 1
      ? new Response(JSON.stringify({ error: "reauth_required" }), { status: 403 }) : null;
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Set password of ops@example.com" }));
  await userEvent.type(screen.getByLabelText("New password"), "copper-lantern-meadow-77");
  await userEvent.click(screen.getByRole("button", { name: "Set password", hidden: true }));
  const prompt = await screen.findByRole("form", { name: "Confirm it's you" });
  expect(prompt.textContent).toContain("before setting a new password for ops@example.com");
  await userEvent.type(within(prompt).getByLabelText("Authenticator code"), "123456");
  await userEvent.click(within(prompt).getByRole("button", { name: "Confirm" }));
  expect((await screen.findByRole("status")).textContent).toBe("ops@example.com has a new password. Their sessions were ended.");
  expect(sent.map((r) => r.path)).toEqual([
    "/api/v1/admin/users/u2/password", "/api/v1/auth/mfa/totp/reauth", "/api/v1/admin/users/u2/password",
  ]);
  expect(sent[2]?.body).toEqual({ password: "copper-lantern-meadow-77" });
});

it("sends an admin to Security for their own password", async () => {
  refuse = (method) => (method === "POST" ? new Response(JSON.stringify({ error: "own_password" }), { status: 409 }) : null);
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Set password of admin@example.com" }));
  await userEvent.type(screen.getByLabelText("New password"), "copper-lantern-meadow-77");
  await userEvent.click(screen.getByRole("button", { name: "Set password", hidden: true }));
  await waitFor(() =>
    expect(screen.getByRole("alert", { hidden: true }).textContent).toBe("Change your own password under Security, where your current one is asked for."),
  );
});
