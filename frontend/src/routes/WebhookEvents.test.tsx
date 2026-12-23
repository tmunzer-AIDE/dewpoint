// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { InboundEvent } from "../lib/inboundEvents";
import { ENDPOINT } from "../test/triggers";
import { fakeApi, json } from "./editor/drawer/harness";
import { WebhookEventsPage } from "./WebhookEvents";

const event = (id: string, more: Partial<InboundEvent> = {}): InboundEvent => ({
  id, endpoint_id: "e1", status: "matched", reason: null, attempts: 1, next_attempt_at: null, request_count: 2, size_bytes: 1536,
  key_version: 1, received_at: "2026-12-20T09:00:00+00:00", ended_at: "2026-12-20T09:00:02+00:00", ...more,
});  // prettier-ignore
const EVENTS = [
  event("v1", { status: "pending", attempts: 3, next_attempt_at: "2026-12-20T09:05:00+00:00", request_count: null, ended_at: null, reason: "key_unavailable" }),
  event("v2"),
  event("v3", { status: "unmatched", request_count: 0, reason: "no_binding" }),
  event("v4", { status: "dead", request_count: null, reason: "event_unreadable", attempts: 8 }),
];
const USAGE = {
  pending_events: 1, pending_bytes: 1536, retained_events: 4, retained_bytes: 6144,
  pending_events_max: 50_000, pending_bytes_max: 256 * 1024 * 1024, retained_events_max: 250_000, retained_bytes_max: 1024 ** 3,
};  // prettier-ignore

function api(role: string, more: Parameters<typeof fakeApi>[0] = {}) {
  return fakeApi({
    "GET /api/v1/t/t1": () => json({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role }),
    "GET /api/v1/t/t1/webhook-endpoints": () => json({ endpoints: [ENDPOINT] }),
    "GET /api/v1/t/t1/webhook-endpoints/e1/events": (query) =>
      json({ events: EVENTS.filter((e) => (role === "admin" || role === "owner" || e.status !== "dead") && (!query.get("status") || e.status === query.get("status"))) }),
    "GET /api/v1/t/t1/inbound-usage": () => json(USAGE),
    ...more,
  });
}

function show(endpointId = "e1") {
  const root = createRootRoute();
  const page = createRoute({
    getParentRoute: () => root,
    path: "/",
    component: () => (
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <WebhookEventsPage tenantId="t1" endpointId={endpointId} />
      </QueryClientProvider>
    ),
  });
  render(<RouterProvider router={createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: ["/"] }) })} />);
}
const table = () => screen.getByRole("region", { name: "Events" });
const rows = () => within(table()).getAllByRole("row").slice(1);
const cells = () => rows().map((r) => within(r).getAllByRole("cell").slice(1, 7).map((c) => c.textContent));
afterEach(() => vi.restoreAllMocks());

it("names the endpoint, says the tenant's usage against its maxima, and lists each event's metadata", async () => {
  api("admin");
  show();
  expect(await screen.findByRole("heading", { name: `Events of ${ENDPOINT.name}` })).toBeTruthy();
  expect(await screen.findByText("Waiting: 1 of 50,000 events, 1.5 KB of 256 MB.")).toBeTruthy();
  expect(screen.getByText("Kept: 4 of 250,000 events, 6 KB of 1 GB.")).toBeTruthy();
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  expect(cells().map((c) => [...c.slice(0, 3), ...c.slice(4)])).toEqual([
    ["Waiting", "key_unavailable", "3", "—", "1.5 KB"],
    ["Matched", "—", "1", "2", "1.5 KB"],
    ["Unmatched", "no_binding", "1", "0", "1.5 KB"],
    ["Dead", "event_unreadable", "8", "—", "1.5 KB"],
  ]);
  expect(within(rows()[0]!).getAllByRole("time").map((t) => t.getAttribute("datetime"))).toEqual(["2026-12-20T09:00:00+00:00", "2026-12-20T09:05:00+00:00"]);
  expect(cells()[1]![3]).toBe("—");
  expect(document.title).toBe(`Events of ${ENDPOINT.name} · Dewpoint`);
  expect(screen.getByRole("link", { name: "Back to Webhook endpoints" })).toBeTruthy();
  expect(screen.queryByText(/Only the newest 100 events are listed/)).toBeNull();
});

it("filters by status, asking the API, and says when none is kept", async () => {
  const asked: (string | null)[] = [];
  api("admin", {
    "GET /api/v1/t/t1/webhook-endpoints/e1/events": (query) => {
      asked.push(query.get("status"));
      return json({ events: EVENTS.filter((e) => !query.get("status") || e.status === query.get("status")) });
    },
  });
  show();
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  const filter = screen.getByRole("combobox", { name: "Status" });
  expect(within(filter).getAllByRole("option").map((o) => o.textContent)).toEqual(["All", "Waiting", "Matched", "Unmatched", "Cancelled", "Dead"]);
  await userEvent.selectOptions(filter, "Dead");
  await vi.waitFor(() => expect(cells().map((c) => c[0])).toEqual(["Dead"]));
  await userEvent.selectOptions(filter, "Cancelled");
  expect(await screen.findByText("No cancelled event is kept for this endpoint.")).toBeTruthy();
  await userEvent.selectOptions(filter, "All");
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  expect(asked).toEqual([null, "dead", "cancelled", null]);
});

it.each(["editor", "operator", "viewer"])("shows a %s the events without the dead ones, their filter or any cancel", async (role) => {
  api(role);
  show();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  expect(within(screen.getByRole("combobox", { name: "Status" })).getAllByRole("option").map((o) => o.textContent)).toEqual([
    "All", "Waiting", "Matched", "Unmatched", "Cancelled",
  ]);
  expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
  expect(within(table()).getAllByRole("columnheader")).toHaveLength(7);
});

it("offers an admin Cancel on waiting and dead events only, and cancels one once confirmed", async () => {
  const sent = api("owner", { "POST /api/v1/t/t1/inbound-events/v1/cancel": () => json(event("v1", { status: "cancelled", reason: "cancelled" })) });
  show();
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  expect(rows().map((r) => within(r).queryAllByRole("button").length)).toEqual([1, 0, 0, 1]);
  await userEvent.click(within(rows()[0]!).getByRole("button", { name: /^Cancel the event received / }));
  const dialog = screen.getByRole("dialog", { name: "Cancel this event?" });
  expect(dialog.textContent).toContain("it is never matched and starts no run");
  expect(sent.filter((r) => r.method === "POST")).toEqual([]);
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(sent.filter((r) => r.method === "POST")).toEqual([]);
  await userEvent.click(within(rows()[0]!).getByRole("button", { name: /^Cancel the event received / }));
  const reads = sent.filter((r) => r.method === "GET").length;
  await userEvent.click(screen.getByRole("button", { name: "Cancel the event" }));
  expect((await screen.findByRole("status")).textContent).toBe("The event was cancelled.");
  expect(sent.filter((r) => r.method === "POST").map((r) => r.path)).toEqual(["/api/v1/t/t1/inbound-events/v1/cancel"]);
  // The list, the usage and the endpoints are read again.
  await vi.waitFor(() => expect(sent.filter((r) => r.method === "GET").length).toBe(reads + 3));
});

it("says an event that already ended can't be cancelled (409), and reads the list again", async () => {
  api("admin", { "POST /api/v1/t/t1/inbound-events/v4/cancel": () => json({ error: "not_cancellable", status: "matched" }, 409) });
  show();
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  await userEvent.click(within(rows()[3]!).getByRole("button", { name: /^Cancel the event received / }));
  expect(screen.getByRole("dialog", { name: "Cancel this event?" }).textContent).toContain("It started no run and never will.");
  await userEvent.click(screen.getByRole("button", { name: "Cancel the event" }));
  expect((await screen.findByRole("alert")).textContent).toBe("That event can't be cancelled any more: it is matched. Nothing was changed.");
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("says an event past the retention is no longer kept (404)", async () => {
  api("admin", { "POST /api/v1/t/t1/inbound-events/v1/cancel": () => json({ error: "not_found" }, 404) });
  show();
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  await userEvent.click(within(rows()[0]!).getByRole("button", { name: /^Cancel the event received / }));
  await userEvent.click(screen.getByRole("button", { name: "Cancel the event" }));
  expect((await screen.findByRole("alert")).textContent).toBe("That event is no longer kept. Nothing was changed.");
});

it("cancels everything the endpoint has waiting once confirmed, and says how many", async () => {
  let cancelled = 3;
  const sent = api("admin", { "POST /api/v1/t/t1/webhook-endpoints/e1/cancel-pending": () => json({ cancelled }) });
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Cancel all waiting…" }));
  const dialog = screen.getByRole("dialog", { name: `Cancel every event ${ENDPOINT.name} has waiting?` });
  expect(dialog.textContent).toContain("including any not listed here");
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep them" }));
  expect(sent.filter((r) => r.method === "POST")).toEqual([]);
  await userEvent.click(screen.getByRole("button", { name: "Cancel all waiting…" }));
  await userEvent.click(screen.getByRole("button", { name: "Cancel all waiting" }));
  expect((await screen.findByRole("status")).textContent).toBe("3 waiting events were cancelled.");
  cancelled = 0;
  await userEvent.click(screen.getByRole("button", { name: "Cancel all waiting…" }));
  await userEvent.click(screen.getByRole("button", { name: "Cancel all waiting" }));
  await vi.waitFor(() => expect(screen.getByRole("status").textContent).toBe("No event was waiting: nothing was cancelled."));
});

it("notes that only the newest 100 are listed when 100 are", async () => {
  api("viewer", { "GET /api/v1/t/t1/webhook-endpoints/e1/events": () => json({ events: Array.from({ length: 100 }, (_, i) => event(`v${i}`)) }) });
  show();
  expect(await screen.findByText("Only the newest 100 events are listed. Older ones are kept but not shown.")).toBeTruthy();
  expect(rows()).toHaveLength(100);
});

it("says so when there is no event, when the events can't be loaded, and when the endpoint isn't this tenant's", async () => {
  api("viewer", { "GET /api/v1/t/t1/webhook-endpoints/e1/events": () => json({ events: [] }) });
  show();
  expect(await screen.findByText("No event is kept for this endpoint.")).toBeTruthy();
  vi.restoreAllMocks();
  api("viewer", { "GET /api/v1/t/t1/webhook-endpoints/e1/events": () => json({ error: "internal" }, 500), "GET /api/v1/t/t1/inbound-usage": () => json({ error: "internal" }, 500) });
  show();
  expect((await screen.findByRole("alert")).textContent).toContain("The events couldn't be loaded");
  expect(screen.getByText("The tenant's usage couldn't be read.")).toBeTruthy();
  vi.restoreAllMocks();
  api("viewer");
  show("e404");
  expect(await screen.findByText("This tenant has no such endpoint.")).toBeTruthy();
});

it("lists the events as a list on a narrow screen", async () => {
  const wide = window.matchMedia.bind(window);
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({ ...wide(query), matches: true }));
  api("admin");
  show();
  const list = await screen.findByRole("list", { name: "Events" });
  const items = within(list).getAllByRole("listitem");
  expect(items).toHaveLength(4);
  expect(items[0]!.textContent).toContain("Waiting");
  expect(items[0]!.textContent).toContain("3 attempts, next ");
  expect(items[1]!.textContent).toContain("1 attempt · 2 runs started · 1.5 KB");
  expect(within(items[0]!).getByRole("button", { name: /^Cancel the event received / })).toBeTruthy();
});
