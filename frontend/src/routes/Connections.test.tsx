// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { MIST_TYPE, SLACK_TYPE, SYSLOG_TYPE } from "../test/connectionTypes";
import { ConnectionsPage } from "./Connections";

const connection = (over: Record<string, unknown>) => ({
  id: "c1", type: "mist", name: "Acme Prod", revision: 1, config: { cloud: "emea_01", org_id: "6a1f" }, secret_set: true,
  status: "unverified", status_detail: "", privilege: null, last_verified_at: null, ...over,
});

let stored: Record<string, unknown>[];
let sent: { method: string; path: string; body: unknown }[];
let refuse: ((method: string, path: string) => Response | null) | null;

beforeEach(() => {
  stored = [];
  sent = [];
  refuse = null;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    const body: unknown = request.method === "GET" || request.method === "DELETE" ? null : await request.json();
    if (request.method !== "GET") sent.push({ method: request.method, path, body });
    const refused = refuse?.(request.method, path);
    if (refused) return refused;
    if (path === "/api/v1/connection-types") return new Response(JSON.stringify([SLACK_TYPE, MIST_TYPE, SYSLOG_TYPE]));
    if (request.method === "DELETE") return new Response(null, { status: 204 });
    if (request.method === "GET") return new Response(JSON.stringify(stored));
    return new Response(JSON.stringify(connection({})), { status: request.method === "POST" ? 201 : 200 });
  });
});

function show() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <ConnectionsPage tenantId="t1" />
    </QueryClientProvider>,
  );
}

const openAdd = async () => {
  const add = await screen.findByRole("button", { name: "Add connection" });
  await waitFor(() => expect(add).toHaveProperty("disabled", false));
  await userEvent.click(add);
  return add;
};

it("names the page in the browser's title", async () => {
  show();
  await screen.findByText("No connection yet.");
  expect(document.title).toBe("Connections · Dewpoint");
});

it("forgets a typed token on Cancel, and gives focus back to the button that opened the form", async () => {
  show();
  const add = await openAdd();
  await userEvent.type(screen.getByLabelText("API token"), "tok_secret");
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(document.activeElement).toBe(add);
  await userEvent.click(add);
  expect(screen.getByLabelText("API token")).toHaveProperty("value", "");
});

it("adds a connection of the type chosen, with that type's fields: a secret alone for Slack", async () => {
  show();
  await openAdd();
  expect(screen.getByLabelText("Organization ID")).toBeTruthy(); // Mist, wherever the list has it
  await userEvent.selectOptions(screen.getByLabelText("Type"), "slack");
  expect(screen.queryByLabelText("Organization ID")).toBeNull();
  await userEvent.type(screen.getByLabelText("Name"), "Ops channel");
  const url = screen.getByLabelText("Webhook URL");
  expect(url).toHaveProperty("type", "password");
  await userEvent.type(url, "https://hooks.slack.com/services/T/B/x");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({
    method: "POST", path: "/api/v1/t/t1/connections",
    body: { type: "slack", name: "Ops channel", config: {}, secret: { webhook_url: "https://hooks.slack.com/services/T/B/x" } },
  });
  await waitFor(() => expect(screen.queryByRole("form")).toBeNull());
});

it("sends a whole number as a number and a default choice as it stands: syslog, which has no secret", async () => {
  show();
  await openAdd();
  await userEvent.selectOptions(screen.getByLabelText("Type"), "syslog");
  await userEvent.type(screen.getByLabelText("Name"), "SIEM");
  await userEvent.type(screen.getByLabelText("Receiver"), "logs.example.com");
  await userEvent.type(screen.getByLabelText("Port"), "6514");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]?.body).toEqual({
    type: "syslog", name: "SIEM", config: { host: "logs.example.com", port: 6514, transport: "tls" }, secret: {},
  });
});

it("marks the fields the server refuses", async () => {
  refuse = (method) => (method === "POST" ? new Response(JSON.stringify({ error: "invalid", fields: ["org_id"] }), { status: 422 }) : null);
  show();
  await openAdd();
  await userEvent.type(screen.getByLabelText("Name"), "Acme");
  await userEvent.type(screen.getByLabelText("Organization ID"), "nope");
  await userEvent.type(screen.getByLabelText("API token"), "tok");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Check the fields and try again.");
  expect(screen.getByLabelText("Organization ID").getAttribute("aria-invalid")).toBe("true");
  expect(screen.getByLabelText("API token").getAttribute("aria-invalid")).toBe("false");
});

it("lists each connection with its type and what it points at, a Mist cloud by its host", async () => {
  stored = [connection({}), connection({ id: "c2", type: "slack", name: "Ops channel", config: {} })];
  show();
  const rows = await screen.findAllByTestId("conn-row");
  expect(rows.map((r) => within(r).getAllByRole("cell").slice(0, 3).map((c) => c.textContent))).toEqual([
    ["Acme Prod", "Juniper Mist", "api.eu.mist.com · 6a1f"],
    ["Ops channel", "Slack", ""],
  ]);
});

it("edits a connection's name and config and keeps its secret when none is typed", async () => {
  stored = [connection({})];
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Edit Acme Prod" }));
  const form = screen.getByRole("form", { name: "Edit Acme Prod" });
  expect(within(form).queryByLabelText("Type")).toBeNull(); // a connection's type never changes
  expect(within(form).getByLabelText("Mist cloud")).toHaveProperty("value", "emea_01");
  const token = within(form).getByLabelText("API token");
  expect(token).toHaveProperty("required", false);
  const name = within(form).getByLabelText("Name");
  await userEvent.clear(name);
  await userEvent.type(name, "Acme EU");
  await userEvent.click(within(form).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({
    method: "PATCH", path: "/api/v1/t/t1/connections/c1",
    body: { name: "Acme EU", config: { cloud: "emea_01", org_id: "6a1f" } },
  });
});

it("replaces the secret when one is typed, and asks for it when the destination changed", async () => {
  stored = [connection({})];
  refuse = (method) => (method === "PATCH" && sent.length === 1 ? new Response(JSON.stringify({ error: "secret_required" }), { status: 422 }) : null);
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Edit Acme Prod" }));
  await userEvent.selectOptions(screen.getByLabelText("Mist cloud"), "global_01");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Its destination changed: enter the secret again.");
  await userEvent.type(screen.getByLabelText("API token"), "tok_new");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[1]?.body).toEqual({ name: "Acme Prod", config: { cloud: "global_01", org_id: "6a1f" }, secret: { api_token: "tok_new" } });
});

it("deletes a connection once confirmed", async () => {
  stored = [connection({})];
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Delete Acme Prod" }));
  expect(sent).toHaveLength(0); // nothing goes before the confirmation
  stored = [];
  await userEvent.click(screen.getByRole("button", { name: "Delete", hidden: true }));
  await waitFor(() => expect(sent).toEqual([{ method: "DELETE", path: "/api/v1/t/t1/connections/c1", body: null }]));
  await screen.findByText("No connection yet.");
});

it("names the enabled workflows that still use a connection it can't delete", async () => {
  stored = [connection({})];
  refuse = (method) =>
    method === "DELETE" ? new Response(JSON.stringify({ error: "connection_in_use", workflows: ["Nightly report", "AP alerts"] }), { status: 409 }) : null;
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Delete Acme Prod" }));
  await userEvent.click(screen.getByRole("button", { name: "Delete", hidden: true }));
  await waitFor(() =>
    expect(screen.getByRole("alert", { hidden: true }).textContent).toBe(
      "It's used by enabled workflows: Nightly report, AP alerts. Disable them or choose another connection there first.",
    ),
  );
  expect(screen.getAllByTestId("conn-row")).toHaveLength(1);
});

it("says so when the connections can't be loaded, rather than showing an empty table", async () => {
  refuse = (_method, path) => (path === "/api/v1/t/t1/connections" ? new Response(JSON.stringify({ error: "boom" }), { status: 500 }) : null);
  show();
  expect((await screen.findByRole("alert")).textContent).toContain("The connections couldn't be loaded");
  expect(screen.queryByRole("table")).toBeNull();
});
