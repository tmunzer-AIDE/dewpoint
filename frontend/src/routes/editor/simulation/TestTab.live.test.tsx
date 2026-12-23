// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../../lib/client";
import type { SeedContract, SeedEntry, SimulationRequest, SimulationState, StepSummary } from "../../../lib/simulations";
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
    blocked: false, onSave: vi.fn(() => Promise.resolve(14)), onStart: vi.fn(), onSimulateWorkflow: vi.fn(), onGoTo: vi.fn(),
    onShowProblems: vi.fn(), attemptsOf: () => 3, ...over,
  };  // prettier-ignore
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <TestTab {...props} />
    </QueryClientProvider>,
  );
  return props;
}

const LIVE = /^Run step (against|live)/;

describe("running a step that only reads for real, from its Test tab", () => {
  it("offers nothing for a step that may change something, a control step, or a type it doesn't know", async () => {
    for (const t of [type({ side_effect: "idempotent" }), type({ kind: "control" }), null]) {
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
