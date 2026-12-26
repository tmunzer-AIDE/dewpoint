// SPDX-License-Identifier: Apache-2.0
// The workflow API's shapes and queries (sub-project 4, slice 4b): types from the generated schema (B1), never
// written by hand.
import { queryOptions } from "@tanstack/react-query";
import { client, ok, type Schemas } from "./client";
import { inputFieldOf } from "./input";

export type WorkflowRow = Schemas["WorkflowOut"];
export type WorkflowDetail = Schemas["WorkflowDetailOut"];
export type GraphDoc = Schemas["Graph"];
export type GraphNode = Schemas["GraphNode"];
export type GraphEdge = Schemas["Edge"];
export type NodeType = Schemas["NodeTypeOut"];
export type Diagnostic = Schemas["DiagnosticOut"];
export type Validation = Schemas["ValidationOut"];
export type Expression = Schemas["ExpressionOut"];
export type VersionRow = Schemas["VersionOut"];
export type VersionDetail = Schemas["VersionDetailOut"];
export type WorkflowDocument = Schemas["WorkflowDocument"];

const tenantPath = (tenantId: string) => ({ params: { path: { tenant_id: tenantId } } });
const workflowPath = (tenantId: string, workflowId: string) => ({
  params: { path: { tenant_id: tenantId, workflow_id: workflowId } },
});

export const workflowsQuery = (tenantId: string) =>
  queryOptions({
    queryKey: ["workflows", tenantId],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}/workflows", tenantPath(tenantId))),
  });

/** The tenant's archived workflows, under the list's own key: a change to either list refreshes both. */
export const archivedWorkflowsQuery = (tenantId: string) =>
  queryOptions({
    queryKey: ["workflows", tenantId, "archived"],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}/workflows", { params: { path: { tenant_id: tenantId }, query: { archived: true } } })),
  });

export const workflowQuery = (tenantId: string, workflowId: string) =>
  queryOptions({
    queryKey: ["workflow", tenantId, workflowId],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}", workflowPath(tenantId, workflowId))),
    // No staleTime: the editor reads it afresh on every entry and seeds itself once (Task 13, 4b ruling 23).
  });

export const versionsQuery = (tenantId: string, workflowId: string) =>
  queryOptions({
    queryKey: ["versions", tenantId, workflowId],
    queryFn: () =>
      ok(client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}/versions", workflowPath(tenantId, workflowId))),
  });

export const nodeTypesQuery = queryOptions({
  queryKey: ["node-types"],
  queryFn: () => ok(client.GET("/api/v1/node-types")),
  staleTime: 5 * 60_000,
});

export const tenantQuery = (tenantId: string) =>
  queryOptions({
    queryKey: ["tenant", tenantId],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}", tenantPath(tenantId))),
  });

// The roles that hold workflow.edit and workflow.publish (backend/src/dewpoint/core/authz/permissions.py: editor and
// above). The UI only hides what the API would refuse: the API decides every write.
const EDITORS = new Set(["owner", "admin", "editor"]);
export const canEdit = (role?: string | null) => !!role && EDITORS.has(role);
export const canPublish = (role?: string | null) => !!role && EDITORS.has(role);
// The roles that hold tenant.manage and audit.view (admin and owner): the audit log, the retention, a webhook event's
// cancel.
const ADMINS = new Set(["owner", "admin"]);
export const canAdmin = (role?: string | null) => !!role && ADMINS.has(role);

const DATE = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short" });

/** How long ago `iso` was, in words, then as a date. */
export function since(iso: string, now: number = Date.now()): string {
  const minutes = Math.floor((now - Date.parse(iso)) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)} h ago`;
  if (minutes < 48 * 60) return "yesterday";
  return DATE.format(new Date(iso));
}

/** One reason an export refused (B12; 4b ruling 18), as the API answers it. */
export type PortableProblem = { reason: string; binding: string | null; node: string | null; field: string | null };

/** Why a workflow can't be exported as a portable file, as a clause ("it has …"): its steps named when `keyOf`
 * knows them (the editor), not on the list, which holds no graph; outside the steps, a start form's field by its name
 * (a picker's connection, the 4f-3 design §5.9), a schema, an output or a CSV column by its own, else the failure
 * handler. A reason it doesn't know is left out; with no other, the clause names none. */
export function notPortable(problems: PortableProblem[], keyOf?: (nodeId: string) => string): string {
  const settings = (field: string | null) => {
    const input = field === null ? null : inputFieldOf(field);
    if (input !== null) return `the start form's field ${input}`;
    if (field?.startsWith("/settings/input_schema")) return "the input schema";
    if (field?.startsWith("/settings/vars_schema")) return "the variables' schema";
    const at = /^\/settings\/(outputs|csv\/columns)\/([^/]+)/.exec(field ?? "");
    if (at === null) return "the failure handler";
    const name = at[2]!.replaceAll("~1", "/").replaceAll("~0", "~");
    return at[1] === "outputs" ? `the workflow's output ${name}` : `the CSV column ${Number(name) + 1}`;
  };
  const names = (reason: string) =>
    problems.filter((p) => p.reason === reason).map((p) => (p.node === null ? settings(p.field) : keyOf ? keyOf(p.node) : p.node));
  const clause = (text: string, reason: string) => {
    const found = names(reason);
    return found.length === 0 ? null : keyOf ? `${text} (${found.join(", ")})` : text;
  };
  const why = [
    clause("steps of a type this server doesn't know", "unknown_type"),
    clause("something other than an id where a connection or workflow goes", "unexpected_value"),
    // A picker's connection travels at its field's pointer, which a site holds to 200 characters (F2).
    clause("a field whose name is too long to carry its connection", "name_too_long"),
    clause("two steps sharing an id", "duplicate_node"),
    // A value written into a field marked sensitive, which the file would carry (ledger M25): named, never quoted.
    clause("a sensitive value written into a step", "sensitive_literal"),
    clause("values that couldn't be checked for sensitive fields", "sensitive_unchecked"),
  ].filter((c): c is string => c !== null);
  return why.length === 0 ? "it can't be exported as it is" : `it has ${why.join(", and ")}`;
}

/** What makes such a file exportable, when a sentence says it: a start form's field's name short enough (F2). */
export function portableHint(problems: PortableProblem[]): string | null {
  return problems.some((p) => p.reason === "name_too_long") ? "A name of 137 characters or fewer exports." : null;
}
