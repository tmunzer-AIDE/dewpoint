// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../../lib/client";
import type { Frozen, SeedContract, SeedEntry, SimulationRequest, SimulationState, StepSummary } from "../../../lib/simulations";
import type { GraphDoc, GraphNode, NodeType } from "../../../lib/workflows";
import { TestTab } from "./TestTab";
import type { SimulationSession } from "./useSimulation";

const SEEDS = "/api/v1/t/t1/workflows/w1/draft/steps/id-get/seeds";
const CONN = "0b7c8c00-0000-4000-8000-000000000001";
const GET = { id: "id-get", key: "get_site", type: "mist.get_site@1", config: { connection: CONN, site_id: "s-1" } } as unknown as GraphNode;
const DOC = { graph_format: 1, nodes: [GET], edges: [] } as unknown as GraphDoc;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const type = (over: Partial<NodeType> = {}): NodeType =>
  ({
    ref: "mist.get_site@1", type: "mist.get_site", version: 1, kind: "action", title: "Get site", side_effect: "none", credentials: ["mist"],
    config_schema: { type: "object", properties: { connection: { type: "string", "x-dewpoint-connection": "mist" }, site_id: { type: "string" } } },
    output_schema: {}, ...over,
  }) as unknown as NodeType;  // prettier-ignore
const types = (t: NodeType) => new Map([[t.ref, t]]);

const entry = (pointer: string, over: Partial<SeedEntry> = {}): SeedEntry => ({
  pointer, types: ["string"], required: true, nullable: false, sensitive: false, prefill: { state: "typed", reason: "not_step_output", value: null }, ...over,
});  // prettier-ignore

let entries: SeedEntry[];
let connections: unknown[];
beforeEach(() => {
  entries = [];
  connections = [{ id: CONN, name: "Acme Prod", type: "mist", status: "ok", config: { cloud: "global01", org_id: "org-9" } }];
  vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = new URL((input as Request).url);
    if (url.pathname === SEEDS) return Promise.resolve(json({ draft_revision: 14, step_id: "id-get", refused: null, entries } satisfies SeedContract));
    if (url.pathname === "/api/v1/t/t1/connections") return Promise.resolve(json(connections));
    if (url.pathname === "/api/v1/connection-types") {
      return Promise.resolve(json([
        { key: "mist", label: "Juniper Mist", clouds: { global01: "api.mist.com" }, config_schema: {}, secret_schema: {}, secret_fields: [] },
        { key: "testkit", label: "Testkit", clouds: null, config_schema: {}, secret_schema: {}, secret_fields: [] },
      ]));  // prettier-ignore
    }
    return Promise.resolve(json({ error: "not_found" }, 404));
  });
});
afterEach(() => vi.restoreAllMocks());

function idle(over: Partial<SimulationSession> = {}): SimulationSession {
  return {
    local: { kind: "idle" }, state: null, steps: null, phase: null, busy: false, readFailed: false, asOf: null, cancelFailed: false,
    start: vi.fn(), checkAgain: vi.fn(), cancel: vi.fn(), readAgain: vi.fn(), ...over,
  };  // prettier-ignore
}

function show(over: Partial<Parameters<typeof TestTab>[0]> = {}) {
  const props = {
    tenantId: "t1", workflowId: "w1", node: GET, doc: DOC, types: types(type()), revision: 14, session: idle(),
    blocked: false, publisher: true, onSave: vi.fn(() => Promise.resolve(14)), onStart: vi.fn(), onSimulateWorkflow: vi.fn(), onGoTo: vi.fn(),
    onShowProblems: vi.fn(), attemptsOf: () => 3, ...over,
  };  // prettier-ignore
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tab = (p: typeof props) => (
    <QueryClientProvider client={qc}>
      <TestTab {...p} />
    </QueryClientProvider>
  );
  const { rerender } = render(tab(props));
  return { ...props, again: (more: Partial<typeof props>) => rerender(tab({ ...props, ...more })) };
}

const LIVE = /^Run step (against|live)/;

describe("running a step that only reads for real, from its Test tab", () => {
  it("offers nothing for a control step, or a type it doesn't know", async () => {
    for (const t of [type({ kind: "control" }), type({ kind: "control", side_effect: "idempotent" }), null]) {
      show({ types: t ? types(t) : new Map() });
      expect(await screen.findByRole("button", { name: "◌ Simulate step" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: LIVE })).toBeNull();
      cleanup();
    }
  });

  it("names what it runs against: Mist, another connection type by its label, or nothing", async () => {
    show();
    expect(await screen.findByRole("button", { name: "Run step against Mist…" })).toBeTruthy();
    cleanup();
    const kit = { type: "string", "x-dewpoint-connection": "testkit" };
    show({ types: types(type({ config_schema: { type: "object", properties: { connection: kit } } })) });
    expect(await screen.findByRole("button", { name: "Run step against Testkit…" })).toBeTruthy();
    cleanup();
    show({ types: types(type({ config_schema: { type: "object", properties: {} } })) });
    expect(await screen.findByRole("button", { name: "Run step live…" })).toBeTruthy();
  });

  it("says what will happen before anything is sent, and sends it live only once confirmed", async () => {
    entries = [entry("/trigger/site"), entry("/trigger/api_token", { sensitive: true, prefill: { state: "typed", reason: "sensitive", value: null } })];
    const onStart = vi.fn();
    const p = show({ onStart });
    await userEvent.type(await screen.findByRole("textbox", { name: "site required text" }), "HQ Paris");
    await userEvent.type(screen.getByLabelText(/^api_token/), "hunter2-token");
    await userEvent.click(screen.getByRole("button", { name: "Run step against Mist…" }));
    const dialog = await screen.findByRole("dialog", { name: "Run get_site against Mist" });
    expect(p.onSave).toHaveBeenCalled();
    expect(p.onStart).not.toHaveBeenCalled();
    const text = dialog.textContent ?? "";
    expect(text).toContain("This makes a real request to Mist. It only reads: nothing is changed.");
    const facts = Object.fromEntries(within(dialog).getAllByRole("term").map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]));
    expect(facts).toEqual({
      Connection: "Acme Prod", Cloud: "api.mist.com", "Org ID": "org-9", Operation: "Get site", site: "HQ Paris", api_token: "hidden",
    });  // prettier-ignore
    expect(text).not.toContain("hunter2-token");
    await userEvent.click(within(dialog).getByRole("button", { name: "Run step" }));
    expect(onStart).toHaveBeenCalledTimes(1);
    const frozen = onStart.mock.calls[0]![0] as { revision: number; body: unknown };
    expect(frozen.revision).toBe(14);
    expect(frozen.body).toEqual({
      target: { step_id: "id-get", values: { "/trigger/site": "HQ Paris", "/trigger/api_token": "hunter2-token" }, absent: [] },
      mode: "live",
    });
  });

  it("sends nothing when cancelled, or while a value is missing", async () => {
    entries = [entry("/trigger/site")];
    const p = show();
    await userEvent.click(await screen.findByRole("button", { name: "Run step against Mist…" }));
    expect(screen.getByRole("alert").textContent).toBe("Not run: 1 value is missing.");
    expect(screen.queryByRole("dialog")).toBeNull();
    await userEvent.type(screen.getByRole("textbox", { name: "site required text" }), "HQ");
    await userEvent.click(screen.getByRole("button", { name: "Run step against Mist…" }));
    const dialog = await screen.findByRole("dialog", { name: "Run get_site against Mist" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(p.onStart).not.toHaveBeenCalled();
  });

  it("says a connection it can't find by its absence, never a guess", async () => {
    connections = [];
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Run step against Mist…" }));
    const dialog = await screen.findByRole("dialog", { name: "Run get_site against Mist" });
    expect(within(dialog).getByText("A connection that isn't in this tenant")).toBeTruthy();
  });
});

const field = (kind: string) => ({ type: "string", "x-dewpoint-connection": kind });
const PUT = { id: "id-get", key: "set_site", type: "mist.set_site@1", config: { connection: CONN, site_id: "s-1" } } as unknown as GraphNode;
const writer = (over: Partial<NodeType> = {}) => type({ ref: "mist.set_site@1", type: "mist.set_site", title: "Update site", side_effect: "idempotent", ...over });
const writing = (over: Partial<Parameters<typeof TestTab>[0]> = {}) => show({ node: PUT, types: types(writer()), ...over });
const CONFIRM = "Type the connection's name to confirm";
const refusal = (code: string, message: string, status = 422) => {
  const frozen = { key: "k", revision: 14, body: { target: { step_id: "id-get", values: {}, absent: [] }, mode: "live" as const, confirm: "Acme Prod" } };
  return idle({ local: { kind: "refused", frozen, error: new ApiError(status, code, { error: code, messages: [message] }) } });
};
async function ask(name = "Run set_site against Mist") {
  await userEvent.click(await screen.findByRole("button", { name: LIVE }));
  return screen.findByRole("dialog", { name });
}

describe("running a step that may change something for real, from its Test tab", () => {
  it("is offered for an action of any side effect that names a connection, to someone who may publish", async () => {
    for (const side_effect of ["idempotent", "keyed", "reconcilable", "ambiguous"] as const) {
      writing({ types: types(writer({ side_effect })) });
      expect((await screen.findByRole("button", { name: "Run step against Mist…" })).className).toContain("text-live");
      expect(screen.queryByText(/It only reads/)).toBeNull();
      cleanup();
    }
  });

  it("isn't offered without a connection, or to someone who may not publish; a reading step still is", async () => {
    const none = { ...PUT, config: { site_id: "s-1" } } as unknown as GraphNode;
    for (const over of [{ node: none }, { types: types(writer({ config_schema: { type: "object", properties: {} } })) }, { publisher: false }]) {
      writing(over);
      expect(await screen.findByRole("button", { name: "◌ Simulate step" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: LIVE })).toBeNull();
      cleanup();
    }
    show({ publisher: false });
    expect(await screen.findByRole("button", { name: "Run step against Mist…" })).toBeTruthy();
  });

  it("sends what was typed once it is the connection's name, under a new key each time", async () => {
    entries = [entry("/trigger/api_token", { sensitive: true })];
    const onStart = vi.fn();
    writing({ onStart });
    await userEvent.type(await screen.findByLabelText(/^api_token/), "hunter2-token");
    for (const typed of ["Acme Prod", " Acme Prod "]) {
      const dialog = await ask();
      const facts = Object.fromEntries(within(dialog).getAllByRole("term").map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]));
      expect(facts).toMatchObject({ Connection: "Acme Prod", Operation: "Update site", api_token: "hidden" });
      expect(dialog.textContent).not.toContain("hunter2-token");
      const box = within(dialog).getByRole("textbox", { name: CONFIRM });
      expect(box).toHaveProperty("value", ""); // never filled in, nor left from the last time
      await userEvent.type(box, typed);
      await userEvent.click(within(dialog).getByRole("button", { name: "Run step" }));
    }
    const sent = onStart.mock.calls.map((call) => call[0] as Frozen);
    const target = { step_id: "id-get", values: { "/trigger/api_token": "hunter2-token" }, absent: [] };
    expect(sent.map((f) => f.body)).toEqual([{ target, mode: "live", confirm: "Acme Prod" }, { target, mode: "live", confirm: " Acme Prod " }]);
    expect(new Set(sent.map((f) => f.key)).size).toBe(2);
  });

  it("asks for the first connection that has a value, its fields by name, as the server does", async () => {
    const OTHER = "0b7c8c00-0000-4000-8000-000000000002";
    connections.push({ id: OTHER, name: "Kit Lab", type: "testkit", status: "ok", config: {} });
    const properties = { source: field("mist"), destination: field("testkit"), backup: field("mist") };
    const node = { ...PUT, config: { source: CONN, destination: OTHER, backup: null } } as unknown as GraphNode;
    writing({ node, types: types(writer({ config_schema: { type: "object", properties } })) });
    expect(await screen.findByRole("button", { name: "Run step against Testkit…" })).toBeTruthy();
    const dialog = await ask("Run set_site against Testkit");
    expect(dialog.textContent).toContain("This makes a real request that changes Testkit.");
    await userEvent.type(within(dialog).getByRole("textbox", { name: CONFIRM }), "Acme Prod");
    expect(within(dialog).getByRole("button", { name: "Run step" })).toHaveProperty("disabled", true);
    await userEvent.clear(within(dialog).getByRole("textbox", { name: CONFIRM }));
    await userEvent.type(within(dialog).getByRole("textbox", { name: CONFIRM }), "Kit Lab");
    expect(within(dialog).getByRole("button", { name: "Run step" })).toHaveProperty("disabled", false);
  });

  it("can't be confirmed when its connection isn't in the tenant", async () => {
    connections = [];
    writing();
    const dialog = await ask();
    expect(within(dialog).getByText("A connection that isn't in this tenant")).toBeTruthy();
    await userEvent.type(within(dialog).getByRole("textbox", { name: CONFIRM }), "Acme Prod");
    expect(within(dialog).getByRole("button", { name: "Run step" })).toHaveProperty("disabled", true);
  });

  it("reads the connections again when they couldn't be read, once the dialog is asked for again", async () => {
    let failing = true;
    const answer = vi.mocked(globalThis.fetch).getMockImplementation()!;
    vi.mocked(globalThis.fetch).mockImplementation((input, init) =>
      failing && (input as Request).url.endsWith("/t/t1/connections") ? Promise.resolve(json({ error: "unavailable" }, 503)) : answer(input, init));
    writing();
    const dialog = await ask();
    expect(await within(dialog).findByText(/the connection's name couldn't be read/)).toBeTruthy();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    failing = false;
    expect((await within(await ask()).findAllByText("Acme Prod")).length).toBeGreaterThan(0);
  });

  it("isn't offered again in one click when refused for want of a build", async () => {
    writing({ session: refusal("no_current_build", "No current build has been recorded lately.", 503) });
    expect(await screen.findByText("No current build has been recorded lately.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.getByRole("button", { name: LIVE })).toBeTruthy();
  });

  it("refused for its confirmation, says so and reads the connection's name again", async () => {
    const p = writing();
    const reads = () => vi.mocked(globalThis.fetch).mock.calls.filter(([r]) => new URL((r as Request).url).pathname === "/api/v1/t/t1/connections").length;
    const first = await ask();
    await userEvent.type(within(first).getByRole("textbox", { name: CONFIRM }), "Acme Prod");
    await userEvent.click(within(first).getByRole("button", { name: "Run step" }));
    expect(p.onStart).toHaveBeenCalledTimes(1);
    const before = reads();
    connections = [{ id: CONN, name: "Acme Paris", type: "mist", status: "ok", config: {} }];
    p.again({ session: refusal("live_write_unconfirmed", "What was typed isn't its connection's name.") });
    expect(await screen.findByText("Not run")).toBeTruthy();
    expect(screen.getByText("What was typed isn't its connection's name.")).toBeTruthy();
    await vi.waitFor(() => expect(reads()).toBe(before + 1));
    const dialog = await ask();
    expect((await within(dialog).findAllByText("Acme Paris")).length).toBeGreaterThan(0);
    expect(dialog.textContent).not.toContain("Acme Prod");
  });

  it("refused for naming no connection, says the server's sentence", async () => {
    writing({ session: refusal("live_step_no_connection", "This step names no connection.") });
    expect(await screen.findByText("Not run")).toBeTruthy();
    expect(screen.getByText("This step names no connection.")).toBeTruthy();
  });
});

const ID = "7c1e9a40-3b2d-4e5f-9a1b-2c3d4e5f6a7b";
const request: SimulationRequest = {
  id: ID, workflow_id: "w1", draft_snapshot_id: "s1", draft_revision: 14, target_step_id: "id-get", mode: "live",
  source: "manual", status: "started", reason: null, queued_at: "2026-10-15T10:42:05Z", ended_at: null, admission_checks: [],
};  // prettier-ignore
const summary = (over: Partial<StepSummary> = {}): StepSummary => ({
  step_id: "id-get", key: "get_site", type: "mist.get_site@1", origin: "sent", instances: 1, statuses: { succeeded: 1 }, ports: {},
  final: { attempt: 1, status: "succeeded", output: { name: "HQ Paris" }, effect: null }, ...over,
});  // prettier-ignore
function ended(s: StepSummary, phase: SimulationSession["phase"] = "succeeded"): SimulationSession {
  const state: SimulationState = {
    request, run: { status: phase === "failed" ? "failed" : "succeeded", queued_at: null, started_at: "2026-10-15T10:42:05Z", ended_at: "2026-10-15T10:42:06Z", error: null, iterations: 0 },
    cancel_requested: false, read_back: "kept", input: null, seeds: {},
  };  // prettier-ignore
  return idle({ local: { kind: "admitted", frozen: null, request, latest: false }, state, steps: { given: "seeded", steps: [s] }, phase });
}

describe("a live step's result in its Test tab", () => {
  it("is labelled live, never simulated, and says its request was sent", async () => {
    show({ session: ended(summary()) });
    const result = await screen.findByRole("region", { name: "Result · get_site" });
    expect(within(result).getByText("Live")).toBeTruthy();
    expect(within(result).getByText("sent")).toBeTruthy();
    expect(result.textContent).toContain("This step ran for real, not from a fixture. It only reads: nothing was changed.");
    expect(result.textContent).not.toMatch(/Simulated|Nothing was sent/);
    expect(within(result).getByText(/"name": "HQ Paris"/)).toBeTruthy();
  });

  it("never says a step that may change something only reads, and says when its request may have been sent", async () => {
    writing({ session: ended(summary({ key: "set_site", type: "mist.set_site@1", origin: "may_have_been_sent" }), "failed") });
    const result = await screen.findByRole("region", { name: "Result · set_site" });
    expect(within(result).getByText("Live")).toBeTruthy();
    expect(within(result).getByText("may have been sent")).toBeTruthy();
    expect(result.textContent).toContain("This step ran for real, not from a fixture. It may have changed the system it called.");
    expect(result.textContent).not.toMatch(/only reads|nothing was changed/);
  });

  it("says a failure's code and message without claiming nothing was sent", async () => {
    const failed = summary({
      origin: null, statuses: { failed: 1 },
      final: { attempt: 1, status: "failed", error: { code: "mist.not_found", message: "Mist has no such site." }, output: null, effect: null },
    });
    show({ session: ended(failed, "failed") });
    const result = await screen.findByRole("region", { name: "Result · get_site" });
    expect(result.textContent).toContain("mist.not_found Mist has no such site. 1 attempt.");
    expect(result.textContent).not.toMatch(/Nothing was sent/);
  });

  it("offers a reading step again when it was refused for want of a build", async () => {
    const frozen = { key: "k", revision: 14, body: { target: { step_id: "id-get", values: {}, absent: [] }, mode: "live" as const } };
    const error = new ApiError(503, "no_current_build", { error: "no_current_build", messages: ["No current build has been recorded lately."] });
    const session = idle({ local: { kind: "refused", frozen, error } });
    show({ session });
    await userEvent.click(await screen.findByRole("button", { name: "Try again" }));
    expect(session.checkAgain).toHaveBeenCalledTimes(1);
  });

  it("says a refusal in the server's sentence, as not run", async () => {
    const frozen = { key: "k", revision: 14, body: { target: { step_id: "id-get", values: {}, absent: [] }, mode: "live" as const } };
    const error = new ApiError(409, "connection_unusable", {
      error: "connection_unusable", messages: ["The connection `Acme Prod` failed its last check: verify it on the Connections page first."],
    });
    show({ session: idle({ local: { kind: "refused", frozen, error } }) });
    expect(await screen.findByText("Not run")).toBeTruthy();
    expect(screen.getByText("The connection `Acme Prod` failed its last check: verify it on the Connections page first.")).toBeTruthy();
    expect(screen.queryByText("Not simulated")).toBeNull();
  });
});
