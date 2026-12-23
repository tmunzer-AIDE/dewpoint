// SPDX-License-Identifier: Apache-2.0
// The events a webhook endpoint received (Settings → Webhook endpoints → an endpoint's events): their metadata as the
// generated schema types it, never a payload (the API returns none); the tenant's usage against its maxima; cancelling
// one event or everything an endpoint has waiting.
import { queryOptions } from "@tanstack/react-query";
import { client, ok, type Schemas } from "./client";
import type { Tone } from "./runStatus";

export type InboundEvent = Schemas["InboundEventOut"];
export type EventStatus = InboundEvent["status"];
export type InboundUsage = Schemas["InboundUsageOut"];

/** The API lists an endpoint's newest events, at most this many, with no older page. */
export const LISTED = 100;

/** A status in words and its look, in the runs' colour meanings: waiting dashed, matched ok, dead danger. */
export const EVENT_STATUS: Record<EventStatus, { word: string; tone: Tone }> = {
  pending: { word: "Waiting", tone: "waiting" },
  matched: { word: "Matched", tone: "ok" },
  unmatched: { word: "Unmatched", tone: "neutral" },
  cancelled: { word: "Cancelled", tone: "neutral" },
  dead: { word: "Dead", tone: "danger" },
};

/** The statuses a filter offers: dead events are listed to admins and owners only. */
export const statusChoices = (admin: boolean): EventStatus[] =>
  (Object.keys(EVENT_STATUS) as EventStatus[]).filter((s) => admin || s !== "dead");

export const eventsQuery = (tenantId: string, endpointId: string, status: EventStatus | null) =>
  queryOptions({
    queryKey: ["inbound-events", tenantId, endpointId, status],
    queryFn: () =>
      ok(client.GET("/api/v1/t/{tenant_id}/webhook-endpoints/{endpoint_id}/events", {
        params: { path: { tenant_id: tenantId, endpoint_id: endpointId }, query: { status: status ?? undefined } },
      })),
  });

/** The tenant's waiting and kept events, across its endpoints, against their maxima. */
export const usageQuery = (tenantId: string) =>
  queryOptions({
    queryKey: ["inbound-usage", tenantId],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}/inbound-usage", { params: { path: { tenant_id: tenantId } } })),
  });

/** Cancels a waiting or dead event; one that already ended otherwise is refused (`409 not_cancellable`). */
export const cancelEvent = (tenantId: string, eventId: string) =>
  ok(client.POST("/api/v1/t/{tenant_id}/inbound-events/{event_id}/cancel", { params: { path: { tenant_id: tenantId, event_id: eventId } } }));

/** Cancels every event the endpoint has waiting: how many. */
export const cancelWaiting = (tenantId: string, endpointId: string) =>
  ok(client.POST("/api/v1/t/{tenant_id}/webhook-endpoints/{endpoint_id}/cancel-pending", {
    params: { path: { tenant_id: tenantId, endpoint_id: endpointId } },
  }));

const COUNT = new Intl.NumberFormat("en-GB");
/** A count with its thousands apart: "50,000". */
export const count = (n: number) => COUNT.format(n);

/** A size in bytes as a person reads it: "512 B", "1.5 KB", "256 MB", "1 GB". */
export function size(bytes: number): string {
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${Number(value.toFixed(1))} ${units[unit]}`;
}

/** The usage in a sentence each: what waits to be matched, and what is kept, against the most the tenant may hold. */
export const usageWords = (u: InboundUsage): [waiting: string, kept: string] => [
  `Waiting: ${count(u.pending_events)} of ${count(u.pending_events_max)} events, ${size(u.pending_bytes)} of ${size(u.pending_bytes_max)}.`,
  `Kept: ${count(u.retained_events)} of ${count(u.retained_events_max)} events, ${size(u.retained_bytes)} of ${size(u.retained_bytes_max)}.`,
];
