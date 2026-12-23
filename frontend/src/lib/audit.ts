// SPDX-License-Identifier: Apache-2.0
// A tenant's audit log (Settings → Audit log): the API's entries as the generated schema types them, read newest first
// a page at a time, and how an entry reads: who did it, what it was done to, its details as text.
import { infiniteQueryOptions } from "@tanstack/react-query";
import { client, ok, type Schemas } from "./client";

export type AuditEntry = Schemas["AuditEntryOut"];

/** The entries a page holds. */
export const PAGE = 50;

/** The log newest first, of one action when `action` names it exactly; each older page starts before the last entry
 * read. A page that isn't full is the last. */
export const auditQuery = (tenantId: string, action: string | null) =>
  infiniteQueryOptions({
    queryKey: ["audit", tenantId, action],
    queryFn: ({ pageParam }) =>
      ok(client.GET("/api/v1/t/{tenant_id}/audit", {
        params: { path: { tenant_id: tenantId }, query: { limit: PAGE, before_seq: pageParam ?? undefined, action: action ?? undefined } },
      })),
    initialPageParam: null as number | null,
    getNextPageParam: (last: AuditEntry[]) => (last.length === PAGE ? (last.at(-1)?.seq ?? null) : null),
  });  // prettier-ignore

/** An id cut to its first eight characters; a short one whole. */
export const shortId = (id: string) => (id.length > 12 ? `${id.slice(0, 8)}…` : id);

/** Who did it: their email; "System" when nobody did; the start of their id when the account no longer exists. */
export function who(entry: Pick<AuditEntry, "actor_id" | "actor_email">): string {
  if (entry.actor_email) return entry.actor_email;
  return entry.actor_id ? shortId(entry.actor_id) : "System";
}

/** What it was done to: its type and the start of its id, either left out when empty. */
export const target = (entry: Pick<AuditEntry, "target_type" | "target_id">): string =>
  [entry.target_type, shortId(entry.target_id)].filter(Boolean).join(" ") || "—";

/** An entry's details as rows of text, by key: a string as it is, anything else as JSON. Always shown as text. */
export const detailRows = (details: AuditEntry["details"]): [key: string, value: string][] =>
  Object.keys(details)
    .sort()
    .map((key) => [key, typeof details[key] === "string" ? details[key] : JSON.stringify(details[key])]);
