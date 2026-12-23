// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { AuditEntry } from "../lib/audit";
import { AuditLogPage } from "./AuditLog";
import { fakeApi, json } from "./editor/drawer/harness";

const ANA = "6a1f6c34-6e8e-4b35-9a4c-1f0b8f1f2c11";
const entry = (seq: number, more: Partial<AuditEntry> = {}): AuditEntry => ({
  seq, at: "2026-12-20T09:00:00+00:00", actor_id: ANA, actor_email: "ana@example.com", action: "workflow.update",
  target_type: "workflow", target_id: "0b1d6f5e-3c2a-4a7b-9d1e-5f6a7b8c9d0e", details: {}, ...more,
});  // prettier-ignore
const ENTRIES = [
  entry(12, { action: "member.add", target_type: "user", target_id: "77aa6c34-6e8e-4b35-9a4c-1f0b8f1f2c11", details: { role: "viewer", note: "<img src=x onerror=alert(1)>" } }),
  entry(11, { actor_id: null, actor_email: null, action: "retention.sweep", target_type: "", target_id: "", details: { runs: 4, failed: false } }),
  entry(10, { actor_email: null }),
];
const tenant = (role: string) => () => json({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role });

function show() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AuditLogPage tenantId="t1" />
    </QueryClientProvider>,
  );
}
const table = () => screen.getByRole("region", { name: "Audit log" });
const rows = () => within(table()).getAllByRole("row").slice(1);
afterEach(() => vi.restoreAllMocks());

it("lists the entries: when, who (an email, System, or the start of an id), the action and its target", async () => {
  fakeApi({ "GET /api/v1/t/t1": tenant("admin"), "GET /api/v1/t/t1/audit": () => json(ENTRIES) });
  show();
  await screen.findByText("member.add");
  expect(rows().map((r) => within(r).getAllByRole("cell").slice(1, 4).map((c) => c.textContent))).toEqual([
    ["ana@example.com", "member.add", "user 77aa6c34…"],
    ["System", "retention.sweep", "—"],
    ["6a1f6c34…", "workflow.update", "workflow 0b1d6f5e…"],
  ]);
  expect(within(rows()[0]!).getByRole("time").getAttribute("datetime")).toBe("2026-12-20T09:00:00+00:00");
  expect(document.title).toBe("Audit log · Dewpoint");
  expect(screen.getByText("No older entries.")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
});

it("opens an entry's details as text: the whole ids and each value, markup never drawn", async () => {
  fakeApi({ "GET /api/v1/t/t1": tenant("owner"), "GET /api/v1/t/t1/audit": () => json(ENTRIES) });
  show();
  const button = await screen.findByRole("button", { name: "Entry 12, details" });
  expect(button.getAttribute("aria-expanded")).toBe("false");
  await userEvent.click(button);
  expect(button.getAttribute("aria-expanded")).toBe("true");
  const details = rows()[1]!;
  expect(within(details).getAllByRole("term").map((t) => t.textContent)).toEqual(["Entry", "Actor id", "Target id", "note", "role"]);
  expect(within(details).getAllByRole("definition").map((d) => d.textContent)).toEqual([
    "12", ANA, "77aa6c34-6e8e-4b35-9a4c-1f0b8f1f2c11", "<img src=x onerror=alert(1)>", "viewer",
  ]);
  expect(details.querySelector("img")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Entry 11, details" }));
  expect(within(rows()[2]!).getAllByRole("definition").map((d) => d.textContent)).toEqual(["11", "false", "4"]);
  await userEvent.click(screen.getByRole("button", { name: "Entry 10, details" }));
  expect(rows()[3]!.textContent).toContain("None recorded.");
});

it("reads older entries a page at a time, from before the last one read", async () => {
  const first = Array.from({ length: 50 }, (_, i) => entry(100 - i));
  const asked: (string | null)[] = [];
  fakeApi({
    "GET /api/v1/t/t1": tenant("admin"),
    "GET /api/v1/t/t1/audit": (query) => {
      asked.push(query.get("before_seq"));
      expect(query.get("limit")).toBe("50");
      return json(query.get("before_seq") === "51" ? [entry(50), entry(49)] : first);
    },
  });
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
  await vi.waitFor(() => expect(rows()).toHaveLength(52));
  expect(asked).toEqual([null, "51"]);
  expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  expect(screen.getByText("No older entries.")).toBeTruthy();
});

it("keeps what was read when an older page fails, and says so", async () => {
  const first = Array.from({ length: 50 }, (_, i) => entry(100 - i));
  fakeApi({
    "GET /api/v1/t/t1": tenant("admin"),
    "GET /api/v1/t/t1/audit": (query) => (query.get("before_seq") ? json({ error: "internal" }, 500) : json(first)),
  });
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
  expect(await screen.findByText("Older entries couldn't be read. Try again.")).toBeTruthy();
  expect(rows()).toHaveLength(50);
  expect(screen.getByRole("button", { name: "Load more" })).toBeTruthy();
});

it("filters by an action's exact name, offers those seen, and shows all again", async () => {
  const asked: (string | null)[] = [];
  fakeApi({
    "GET /api/v1/t/t1": tenant("admin"),
    "GET /api/v1/t/t1/audit": (query) => {
      asked.push(query.get("action"));
      const action = query.get("action");
      return json(action === null ? ENTRIES : ENTRIES.filter((e) => e.action === action));
    },
  });
  show();
  await screen.findByText("member.add");
  const field = screen.getByRole("combobox", { name: "Action" });
  expect([...document.querySelectorAll("datalist option")].map((o) => o.getAttribute("value"))).toEqual(["member.add", "retention.sweep", "workflow.update"]);
  await userEvent.type(field, " retention.sweep ");
  await userEvent.click(screen.getByRole("button", { name: "Filter" }));
  await vi.waitFor(() => expect(rows()).toHaveLength(1));
  expect(asked).toEqual([null, "retention.sweep"]);
  await userEvent.clear(field);
  await userEvent.type(field, "nothing.such{Enter}");
  expect(await screen.findByText("No entry has the action nothing.such.")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "Show all" }));
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  expect(screen.getByRole<HTMLInputElement>("combobox", { name: "Action" }).value).toBe("");
  expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
});

it("says nothing is recorded yet, and when the log can't be read offers to try again", async () => {
  let fail = false;
  fakeApi({ "GET /api/v1/t/t1": tenant("admin"), "GET /api/v1/t/t1/audit": () => (fail ? json({ error: "internal" }, 500) : json([])) });
  show();
  expect((await screen.findByRole("status")).textContent).toBe("Reading the audit log…");
  expect(await screen.findByText("Nothing is recorded yet.")).toBeTruthy();
  vi.restoreAllMocks();
  fail = true;
  fakeApi({ "GET /api/v1/t/t1": tenant("admin"), "GET /api/v1/t/t1/audit": () => (fail ? json({ error: "internal" }, 500) : json(ENTRIES)) });
  show();
  expect((await screen.findByRole("alert")).textContent).toBe("The audit log couldn't be read.");
  fail = false;
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByText("member.add")).toBeTruthy();
});

it.each(["editor", "operator", "viewer"])("tells a %s they have no access, and asks the API for nothing it would refuse", async (role) => {
  const sent = fakeApi({ "GET /api/v1/t/t1": tenant(role), "GET /api/v1/t/t1/audit": () => json({ error: "forbidden" }, 403) });
  show();
  expect(await screen.findByText("You don't have access to the audit log. This tenant's admins and owners can read it.")).toBeTruthy();
  expect(screen.queryByRole("region", { name: "Audit log" })).toBeNull();
  expect(screen.queryByRole("form")).toBeNull();
  expect(sent.map((r) => r.path)).toEqual(["/api/v1/t/t1"]);
});

it("says the same when the API refuses a role the page took for an admin's", async () => {
  fakeApi({ "GET /api/v1/t/t1": tenant("admin"), "GET /api/v1/t/t1/audit": () => json({ error: "forbidden" }, 403) });
  show();
  expect(await screen.findByText(/You don't have access to the audit log/)).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("lists the entries as a list on a narrow screen, each with its details", async () => {
  const wide = window.matchMedia.bind(window);
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({ ...wide(query), matches: true }));
  fakeApi({ "GET /api/v1/t/t1": tenant("admin"), "GET /api/v1/t/t1/audit": () => json(ENTRIES) });
  show();
  const list = await screen.findByRole("list", { name: "Audit log" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(3);
  await userEvent.click(within(list).getByRole("button", { name: "Entry 12, details" }));
  expect(within(list).getByText("viewer")).toBeTruthy();
});
