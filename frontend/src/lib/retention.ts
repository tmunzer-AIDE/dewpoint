// SPDX-License-Identifier: Apache-2.0
// A tenant's data retention (Settings → Data retention): how many days its runs, requests and webhook events are kept
// after they end, with the bounds the API gives for a new value.
import { queryOptions } from "@tanstack/react-query";
import { client, ok, type Schemas } from "./client";

export type Retention = Schemas["RetentionOut"];

export const retentionQuery = (tenantId: string) =>
  queryOptions({
    queryKey: ["retention", tenantId],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}/retention", { params: { path: { tenant_id: tenantId } } })),
  });

/** Sets the days kept: the API refuses a value outside its bounds (422) and a role below admin (403). */
export const setRetention = (tenantId: string, days: number) =>
  ok(client.PUT("/api/v1/t/{tenant_id}/retention", { params: { path: { tenant_id: tenantId } }, body: { runs_days: days } }));

/** "1 day", "30 days". */
export const days = (n: number) => `${n} ${n === 1 ? "day" : "days"}`;
