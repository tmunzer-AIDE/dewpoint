// SPDX-License-Identifier: Apache-2.0
// The editor on its route, for its tests: a stand-in canvas, the API answered from a map a test fills, and the steps
// several test files share. Imported by tests only: the build never reaches it.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Outlet, RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter, redirect } from "@tanstack/react-router";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, vi } from "vitest";
import type { GraphDoc } from "../../lib/workflows";
import type { CanvasProps } from "./Canvas";
import { EditorPage } from "./Editor";
import { typeWith } from "../../test/madeUpTypes";
import { DELAY } from "../../test/nodeTypes";

// Every document the stand-in canvas was handed: what was drawn, and what never was.
const hoisted = vi.hoisted(() => ({ drawn: [] as { doc: GraphDoc; editable: boolean }[] }));
export const drawn = hoisted.drawn;

vi.mock("./Canvas", async () => {
  const { useEffect } = await import("react");
  return {
    Canvas: (props: CanvasProps) => {
      drawn.push({ doc: props.doc, editable: props.editable });
      useEffect(() => {
        if (props.focusRequest) document.querySelector<HTMLElement>(`[data-item="${props.focusRequest.id}"]`)?.focus();
      }, [props.focusRequest]);
      return (
        <div
          role="group"
          aria-label="Workflow steps"
          onKeyDown={props.onKeyDown}
          onFocus={(e) => {
            // As the canvas does: the item that takes focus, by a click, Tab or a key, becomes the tab stop.
            const id = (e.target as HTMLElement).dataset.item;
            if (id) props.onFocusItem(id);
          }}
          data-editable={String(props.editable)}
          data-problems={String(props.problems.size)}
          data-problem-steps={[...props.problems.keys()].join(",")}
          data-conditional={[...props.conditional].join(",")}
          data-simulated={JSON.stringify((props.results ? [...props.results.entries()] : []).map(([k, tags]) => [k, tags.map((t) => t.text)]))}
          data-start-tags={(props.start.tags ?? []).map((t) => t.text).join(",")}
        >
          <button data-item="start" data-summary={props.start.summary} aria-expanded={props.start.open} onClick={props.start.onOpen}>Start</button>
          <button onClick={() => props.onItem({ kind: "after", from: null })}>Add the first step</button>
          {(props.doc.nodes ?? []).map((n) => (
            <span key={n.id}>
              <button data-item={`node:${n.id}`} onClick={() => props.onItem({ kind: "open", node: n.id })}>{n.key}</button>
              <button data-item={`port:${n.id}:out`} onClick={() => props.onItem({ kind: "after", from: { node: n.id, port: "out" } })}>after {n.key}</button>
            </span>
          ))}
          {props.placing && <button onClick={() => props.onPlace({ x: 400, y: 300 })}>place here</button>}
        </div>
      );
    },
  };
});

export const TYPES = [{
  ref: "flow.transform@1", type: "flow.transform", version: 1, kind: "control", state: "active", title: "Transform",
  description: "", ports: ["out"], dynamic_ports: null, config_schema: {}, output_schema: {}, side_effect: "none",
  credentials: [], capabilities: [], retry: { max_attempts: 3, initial_interval_s: 1, backoff: 2, max_interval_s: 60, non_retryable: [] }, timeout_s: 60,
  options: [],
}];  // prettier-ignore

/** A draft of transform steps with these keys, one under the other. */
export const draftWith = (...keys: string[]): GraphDoc => ({
  graph_format: 1,
  nodes: keys.map((key, i) => ({ id: `id-${key}`, key, type: "flow.transform@1", position: { x: 0, y: 140 * (i + 1) } })),
  edges: [],
});

export const WORKFLOW = {
  id: "w1", name: "Nightly", enabled: true, draft_revision: 1, active_version_id: null, active_version_number: null, created_at: "", updated_at: "", unpublished_changes: true, draft_graph_hash: "h1",
  last_run: null, last_simulation: null, runs_24h: { live: 0, simulate: 0 }, needs_attention: [], draft: draftWith(),
  triggers: { schedules: 0, schedules_enabled: 0, webhook_bindings: 0, csv: false },
};  // prettier-ignore

export const BASE = "/api/v1/t/t1/workflows/w1";

export type Answer = () => Response | Promise<Response>;

export const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

export let answers: Map<string, Answer>; // "METHOD path" → its answer: a test sets what it needs

export let sent: { method: string; path: string; headers: Headers; body: unknown }[];

export let downloads: string[];

/** Before each test: nothing drawn or sent yet, and the answers every editor needs. `roleNow` is the role the tenant
 * gives, read when it is asked for, so a test may set it first. */
export function setUp(roleNow: () => string = () => "editor") {
  beforeEach(() => {
    drawn.length = 0;
    sent = [];
    answers = new Map<string, Answer>([
      ["GET /api/v1/node-types", () => json(TYPES)],
      ["GET /api/v1/t/t1", () => json({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role: roleNow() })],
      [`GET ${BASE}`, () => json(WORKFLOW)],
      [`PUT ${BASE}/draft`, () =>
        json({ draft_revision: 2, unpublished_changes: true, graph_hash: "h2", active_version_id: null, active_version_number: null })],
      [`POST ${BASE}/validate`, () => json({ draft_revision: 1, valid: true, diagnostics: [], expressions: [] })],
    ]);
    answers.set(`GET ${BASE}/versions`, () => json([]));
    answers.set(`POST ${BASE}/publish`, () => json({ version_id: "v1", number: 1, warnings: [] }, 201));
    downloads = [];
    Object.assign(URL, { createObjectURL: vi.fn(() => "blob:test"), revokeObjectURL: vi.fn() });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      downloads.push(this.download);
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const request = input as Request;
      const path = new URL(request.url).pathname;
      const text = await request.text();
      sent.push({ method: request.method, path, headers: request.headers, body: text ? JSON.parse(text) : null });
      const answer = answers.get(`${request.method} ${path}`);
      return answer ? answer() : json({ error: "not_found" }, 404);
    });
  });
}

/** The editor on its route, beside the list's; `seed` fills the query cache first, as an earlier visit would. */
export async function show({ seed, at = "/t/t1/workflows/w1" }: { seed?: (qc: QueryClient) => void; at?: string } = {}) {
  const root = createRootRoute({ component: Outlet });
  const list = createRoute({ getParentRoute: () => root, path: "/t/$tenantId/workflows", component: () => <p>list</p> });
  const editor = createRoute({
    getParentRoute: () => root,
    path: "/t/$tenantId/workflows/$workflowId",
    component: () => <EditorPage tenantId="t1" workflowId="w1" />,
  });
  // A page whose loading sends the person straight back to the editor: an exit that never completes.
  const away = createRoute({
    getParentRoute: () => root,
    path: "/away",
    beforeLoad: () => {
      // eslint-disable-next-line @typescript-eslint/only-throw-error -- TanStack Router's redirect is thrown, by design
      throw redirect({ to: "/t/$tenantId/workflows/$workflowId", params: { tenantId: "t1", workflowId: "w1" } });
    },
  });
  const runs = createRoute({ getParentRoute: () => root, path: "/t/$tenantId/runs", component: () => <p>runs</p> });
  const run = createRoute({ getParentRoute: () => root, path: "/t/$tenantId/runs/$runId", component: () => <p>a run</p> });
  const router = createRouter({
    routeTree: root.addChildren([list, editor, away, runs, run]),
    history: createMemoryHistory({ initialEntries: [at] }),
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  seed?.(qc);
  render(
    <QueryClientProvider client={qc}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  await screen.findByRole("group", { name: "Workflow steps" });
  return { router, qc };
}

export async function withTwoSteps() {
  await show();
  await userEvent.click(screen.getByRole("button", { name: "Add the first step" }));
  await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
  await userEvent.click(await screen.findByRole("button", { name: "after transform" }));
  await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
  await screen.findByRole("button", { name: "transform_2" });
}

export const at = (key: string) => drawn.at(-1)!.doc.nodes!.find((n) => n.key === key)!.position;

/** A draft of one step of `type`, with this config, and a transform after it. */
export const oneStep = (type: string, config: Record<string, unknown>, key = "wait") => ({
  graph_format: 1,
  nodes: [
    { id: `id-${key}`, key, type, config, position: { x: 0, y: 140 } },
    { id: "id-transform", key: "transform", type: "flow.transform@1", position: { x: 0, y: 280 } },
  ],
  edges: [],
});  // prettier-ignore

export const stepConfig = (key: string) => drawn.at(-1)!.doc.nodes!.find((n) => n.key === key)!.config;

/** A step whose `routes` declare its ports, as a switch's cases do, held as JSON: route b leads to the transform. */
export const ROUTER = typeWith(
  { type: "object", properties: { routes: { title: "Routes" } } },
  { ref: "acme.router@1", type: "acme.router", title: "Router", ports: ["other"], dynamic_ports: "routes" },
);

export const routed = () => {
  const draft = oneStep("acme.router@1", { routes: [{ port: "a" }, { port: "b" }] }, "route");
  return { ...draft, edges: [{ from: { node: "id-route", port: "b" }, to: { node: "id-transform" } }] };
};

export const steps = () => screen.getByRole("group", { name: "Workflow steps" });

export async function addTransform() {
  await userEvent.click(screen.getByRole("button", { name: "Add the first step" }));
  await userEvent.click(await screen.findByRole("option", { name: /flow\.transform@1/ }));
  await screen.findByRole("button", { name: "transform" });
}

export const valid = (revision: number) => ({ draft_revision: revision, valid: true, diagnostics: [], expressions: [] });

export const invalid = (revision: number, node: string | null) => ({
  draft_revision: revision, valid: false, expressions: [],
  diagnostics: [{ code: "config.invalid", message: "fields needs at least one entry", node, field: "/fields", fix: null, severity: "error" }],
});  // prettier-ignore

/** A version as the list answers it; `hash` is its graph's, which says which draft it holds. */
export const version = (number: number, active: boolean, hash = "h") => ({
  id: `v${number}`, number, published_at: "2026-10-06T10:00:00Z", published_by: null, graph_hash: hash, version_hash: "h",
  cel_profile: "p", engine_abi: 6, node_refs: [], active,
});  // prettier-ignore

export const detail = (number: number, key: string) => ({ ...version(number, false), graph: draftWith(key), expressions: [] });

export async function confirmPublish(number: number) {
  await userEvent.click(await screen.findByRole("button", { name: `Publish v${number}` }));
  const ask = screen.getByRole("dialog", { name: `Publish version ${number}` });
  await userEvent.click(within(ask).getByRole("button", { name: "Publish" }));
  return ask;
}

/** The `wait` step's drawer, its duration holding text that isn't a number: an edit that can't be applied. */
export async function unappliedDuration() {
  answers.set("GET /api/v1/node-types", () => json([...TYPES, DELAY]));
  answers.set(`GET ${BASE}`, () => json({ ...WORKFLOW, draft: oneStep("flow.delay@1", { duration_s: 5 }) }));
  await show();
  await userEvent.click(screen.getByRole("button", { name: "wait" }));
  await userEvent.type(screen.getByLabelText("Duration, in seconds"), "x");
}
