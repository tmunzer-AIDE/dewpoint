// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { when, whenFull } from "../lib/when";
import { fakeApi, json } from "./editor/drawer/harness";
import { ConnectedApps } from "./ConnectedApps";

const BASE = "/api/v1/t/t1/oauth-grants";
const grant = (id: string, client: string, over: Record<string, unknown> = {}) => ({
  id, client, client_host: "claude.ai", scopes: ["read", "draft"], created_at: "2026-10-01T08:00:00Z",
  last_used_at: "2026-10-16T09:30:00Z", expires_at: "2027-10-01T08:00:00Z", user_email: null, mine: true, ...over,
});  // prettier-ignore
const MINE = grant("g1", "Claude Code");
const NAME = "Disconnect Claude Code (claude.ai), connected 1 Oct 2026";
const THEIRS = grant("g2", "Claude Code", { user_email: "bo@example.com", mine: false, last_used_at: null, scopes: ["run"] });

/** The API as it keeps the grants; `remove` answers a DELETE instead. */
function api(role: string, mine = [MINE], remove?: () => Response) {
  let kept: (typeof MINE)[] = [...mine, THEIRS];
  const answers: Parameters<typeof fakeApi>[0] = {
    "GET /api/v1/t/t1": () => json({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role }),
    [`GET ${BASE}`]: (query) =>
      json(query.get("all") === "true"
        ? kept.map((g) => ({ ...g, user_email: g.mine ? "ada@example.com" : g.user_email }))
        : kept.filter((g) => g.mine)),
  };  // prettier-ignore
  const sent = fakeApi(answers);
  for (const g of [...kept]) {
    answers[`DELETE ${BASE}/${g.id}`] = () => {
      if (remove) return remove();
      kept = kept.filter((k) => k.id !== g.id);
      return new Response(null, { status: 204 });
    };
  }
  return { deletes: () => sent.filter((r) => r.method === "DELETE").map((r) => r.path), forget: () => void (kept = []) };
}

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ConnectedApps tenantId="t1" />
    </QueryClientProvider>,
  );
  return client;
}
const headers = () => screen.getAllByRole("columnheader").map((h) => h.textContent);
const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((c) => c.textContent);
const rows = () => within(screen.getByRole("table")).getAllByRole("row").slice(1);
afterEach(() => vi.restoreAllMocks());

it("says what a connected app may do and the address to give an agent, which it copies", async () => {
  api("viewer");
  const user = userEvent.setup();
  show();
  const intro = (await screen.findByText(/allowed to use Dewpoint as you/)).textContent;
  expect(intro).toContain("can't publish workflows, change connections or manage people");
  expect(intro).toContain("An app unused for 30 days has to be connected again.");
  expect(screen.getByText(`${window.location.origin}/mcp`)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Copy address" }));
  expect(await navigator.clipboard.readText()).toBe(`${window.location.origin}/mcp`);
  expect(document.title).toBe("Connected apps · Dewpoint");
});

it("lists the person's apps: name, publisher, scopes and dates", async () => {
  api("editor", [MINE, grant("g3", "Other agent", { last_used_at: null, scopes: ["run"] })]);
  show();
  await screen.findByRole("table");
  expect(headers()).toEqual(["App", "Scopes", "Connected", "Last used", "Expires at the latest", "Disconnect"]);
  expect(cells(rows()[0]!).slice(0, 2)).toEqual(["Claude Codepublished by claude.ai", "Read, Draft"]);
  expect(rows()[0]!.querySelector("bdi")!.textContent).toBe("Claude Code");
  const shown = cells(rows()[0]!);
  expect([shown[2], shown[4]]).toEqual(["1 Oct 2026", "1 Oct 2027"]); // a grant lasts a year: the year is said
  expect(shown[3]).toBe(when(MINE.last_used_at));
  const times = [...rows()[0]!.querySelectorAll("time")].map((t) => t.title);
  expect(times).toEqual([MINE.created_at, MINE.last_used_at, MINE.expires_at].map(whenFull));
  expect(cells(rows()[1]!)[3]).toBe("Never");
  expect(screen.queryByRole("switch")).toBeNull();
});

it("says in one sentence that no app is connected", async () => {
  api("viewer", []);
  show();
  expect(await screen.findByText("No app is connected.")).toBeTruthy();
  expect(screen.queryByRole("table")).toBeNull();
});

it.each(["admin", "owner"])("gives an %s everyone's apps, each with its person", async (role) => {
  api(role);
  show();
  await userEvent.click(await screen.findByRole("switch", { name: "Everyone's" }));
  await screen.findByRole("columnheader", { name: "Person" });
  expect(rows().map((r) => cells(r)[1])).toEqual(["ada@example.com", "bo@example.com"]);
  expect(screen.getByRole("button", { name: `${NAME} by bo@example.com` })).toBeTruthy();
});

it("asks before it disconnects, and then the row leaves", async () => {
  const { deletes } = api("viewer");
  show();
  await userEvent.click(await screen.findByRole("button", { name: NAME }));
  const dialog = screen.getByRole("dialog", { name: "Disconnect \u2068Claude Code\u2069?" });
  expect(dialog.textContent).toContain("Published by claude.ai, connected 1 Oct 2026. It will have to be approved again to reconnect.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(deletes()).toEqual([]);
  await userEvent.click(screen.getByRole("button", { name: NAME }));
  await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" }));
  expect(await screen.findByText("No app is connected.")).toBeTruthy();
  expect(deletes()).toEqual([`${BASE}/g1`]);
  expect(screen.queryByRole("alert")).toBeNull();
  await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Connected apps" })));
});

it("takes a grant that is already gone off the list without an error", async () => {
  const { forget } = api("viewer", [MINE], () => {
    forget();
    return json({ error: "not_found" }, 404);
  });
  show();
  await userEvent.click(await screen.findByRole("button", { name: NAME }));
  await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" }));
  expect(await screen.findByText("No app is connected.")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("says so when the disconnect fails, and keeps the row", async () => {
  api("viewer", [MINE], () => json({ error: "internal" }, 500));
  show();
  await userEvent.click(await screen.findByRole("button", { name: NAME }));
  await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Claude Code wasn't disconnected. Try again.");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(rows()).toHaveLength(1);
});

it("says so when the list can't be loaded", async () => {
  fakeApi({ [`GET ${BASE}`]: () => json({ error: "internal" }, 500) });
  show();
  expect((await screen.findByRole("alert")).textContent).toContain("The connected apps couldn't be loaded");
});

it("disconnects the row asked for and leaves the others", async () => {
  const { deletes } = api("viewer", [MINE, grant("g3", "Other agent", { client_host: "example.com" })]);
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Disconnect Other agent (example.com), connected 1 Oct 2026" }));
  await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Disconnect" }));
  await vi.waitFor(() => expect(rows()).toHaveLength(1));
  expect(deletes()).toEqual([`${BASE}/g3`]);
  expect(cells(rows()[0]!)[0]).toBe("Claude Codepublished by claude.ai");
});

it("lets an admin disconnect another person's app, naming who connected it", async () => {
  const { deletes } = api("admin");
  show();
  await userEvent.click(await screen.findByRole("switch", { name: "Everyone's" }));
  await userEvent.click(await screen.findByRole("button", { name: `${NAME} by bo@example.com` }));
  const dialog = screen.getByRole("dialog");
  expect(dialog.textContent).toContain("Published by claude.ai, connected 1 Oct 2026 by bo@example.com.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Disconnect" }));
  await vi.waitFor(() => expect(rows()).toHaveLength(1));
  expect(deletes()).toEqual([`${BASE}/g2`]);
  expect(cells(rows()[0]!)[1]).toBe("ada@example.com");
});

it("isolates the app's name in the dialog's title, its direction overrides removed", async () => {
  api("viewer", [grant("g1", "Agent\u202E evil\u2066")]);
  show();
  await userEvent.click(await screen.findByRole("button", { name: /^Disconnect Agent evil \(claude\.ai\)/ }));
  expect(within(screen.getByRole("dialog")).getByRole("heading").textContent).toBe("Disconnect \u2068Agent evil\u2069?");
});

it("keeps the list on screen when reading it again fails, and says so", async () => {
  let fails = false;
  fakeApi({ [`GET ${BASE}`]: () => (fails ? json({ error: "internal" }, 500) : json([MINE])) });
  const client = show();
  await screen.findByRole("table");
  fails = true;
  await act(() => client.invalidateQueries({ queryKey: ["oauth-grants"] }));
  expect((await screen.findByRole("alert")).textContent).toBe("The connected apps couldn't be read again: this list may be out of date.");
  expect(rows()).toHaveLength(1);
});
