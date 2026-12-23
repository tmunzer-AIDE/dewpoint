// SPDX-License-Identifier: Apache-2.0
// Settings → Webhook endpoints → an endpoint's events: the newest events the endpoint received, as metadata only (the
// API never returns a payload): when, what became of each, why, how often it was tried, the runs it started and its
// size; the tenant's waiting and kept events against their maxima. Every member reads; dead events are listed to
// admins and owners, who can also cancel a waiting or dead event, or everything the endpoint has waiting
// (tenant.manage). The API decides every write.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { Button, LINK_BUTTON } from "../components/Button";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Select } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { ToneChip } from "../components/RunChips";
import { Table, Td, Th } from "../components/Table";
import { When } from "../components/When";
import { ApiError } from "../lib/client";
import {
  EVENT_STATUS, LISTED, cancelEvent, cancelWaiting, eventsQuery, size, statusChoices, usageQuery, usageWords, type EventStatus, type InboundEvent,
} from "../lib/inboundEvents";  // prettier-ignore
import { useNarrow } from "../lib/media";
import { useDocumentTitle } from "../lib/title";
import { endpointsQuery } from "../lib/triggers";
import { when } from "../lib/when";
import { canAdmin, tenantQuery } from "../lib/workflows";

const cancellable = (e: InboundEvent) => e.status === "pending" || e.status === "dead";

/** Why a cancel was refused, in words. */
function refusal(e: unknown): string {
  if (e instanceof ApiError && e.code === "not_cancellable") {
    const body = typeof e.body === "object" && e.body !== null ? (e.body as Record<string, unknown>) : {};
    const now = EVENT_STATUS[body.status as EventStatus]?.word.toLowerCase();
    return `That event can't be cancelled any more${now ? `: it is ${now}` : ""}. Nothing was changed.`;
  }
  if (e instanceof ApiError && e.status === 404) return "That event is no longer kept. Nothing was changed.";
  if (e instanceof ApiError && e.status === 403) return "Only this tenant's admins and owners cancel events.";
  return "That didn't work. Try again.";
}

function Status({ event }: { event: InboundEvent }) {
  return <ToneChip tone={EVENT_STATUS[event.status].tone}>{EVENT_STATUS[event.status].word}</ToneChip>;
}

export function WebhookEventsPage({ tenantId, endpointId }: { tenantId: string; endpointId: string }) {
  const qc = useQueryClient();
  const tenant = useQuery(tenantQuery(tenantId));
  const admin = canAdmin(tenant.data?.role);
  const endpoints = useQuery(endpointsQuery(tenantId));
  const endpoint = endpoints.data?.endpoints.find((e) => e.id === endpointId);
  const [status, setStatus] = useState<EventStatus | null>(null);
  const events = useQuery(eventsQuery(tenantId, endpointId, status));
  const usage = useQuery(usageQuery(tenantId));
  const narrow = useNarrow();
  const [cancelling, setCancelling] = useState<InboundEvent | null>(null);
  const [cancellingAll, setCancellingAll] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  useDocumentTitle(endpoint ? `Events of ${endpoint.name}` : "Webhook events");
  const list = events.data?.events ?? [];

  // What a cancel changes: the events listed, the tenant's usage, and the endpoint's waiting count on its own page.
  const refresh = () =>
    Promise.all([
      qc.invalidateQueries({ queryKey: ["inbound-events", tenantId, endpointId] }),
      qc.invalidateQueries({ queryKey: ["inbound-usage", tenantId] }),
      qc.invalidateQueries({ queryKey: ["endpoints", tenantId] }),
    ]);
  const cancel = useMutation({
    mutationFn: (e: InboundEvent) => cancelEvent(tenantId, e.id),
    onMutate: () => { setError(null); setDone(null); },
    onSuccess: () => setDone("The event was cancelled."),
    onError: (e) => setError(refusal(e)),
    onSettled: () => { setCancelling(null); return refresh(); },
  });  // prettier-ignore
  const cancelAll = useMutation({
    mutationFn: () => cancelWaiting(tenantId, endpointId),
    onMutate: () => { setError(null); setDone(null); },
    onSuccess: (out) => setDone(out.cancelled === 0 ? "No event was waiting: nothing was cancelled." : `${out.cancelled === 1 ? "1 waiting event was" : `${out.cancelled} waiting events were`} cancelled.`),
    onError: (e) => setError(refusal(e)),
    onSettled: () => { setCancellingAll(false); return refresh(); },
  });  // prettier-ignore

  const cancelButton = (e: InboundEvent) =>
    admin && cancellable(e) ? (
      <Button size="sm" variant="danger-outline" aria-label={`Cancel the event received ${e.received_at ? when(e.received_at) : "at an unknown time"}`} onClick={() => setCancelling(e)}>
        Cancel
      </Button>
    ) : null;
  const runs = (e: InboundEvent) => (e.request_count === null ? "—" : e.request_count);
  const back = (
    <Link to="/t/$tenantId/settings/webhooks" params={{ tenantId }} className={`${LINK_BUTTON} self-start`}>Back to Webhook endpoints</Link>
  );

  if (endpoints.isSuccess && !endpoint) {
    return (
      <div className="flex flex-col gap-3">
        <h2 className="text-body-lg font-semibold">Webhook events</h2>
        <p className="text-body">This tenant has no such endpoint.</p>
        {back}
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      <div>
        <h2 className="text-body-lg font-semibold">{endpoint ? `Events of ${endpoint.name}` : "Webhook events"}</h2>
        <p className="mt-0.5 text-small text-muted">
          What this endpoint received, newest first. An event&apos;s content is never shown.
        </p>
      </div>
      {back}
      {usage.data && (
        <div className="text-small">
          <p className="text-muted">Across all of this tenant&apos;s endpoints:</p>
          {usageWords(usage.data).map((words) => <p key={words}>{words}</p>)}
        </div>
      )}
      {usage.isError && <p className="text-small text-muted">The tenant&apos;s usage couldn&apos;t be read.</p>}
      <div className="flex flex-wrap items-end gap-3">
        <div className="min-w-0 basis-48">
          <Select label="Status" value={status ?? ""} onChange={(e) => setStatus((e.target.value || null) as EventStatus | null)}>
            <option value="">All</option>
            {statusChoices(admin).map((s) => <option key={s} value={s}>{EVENT_STATUS[s].word}</option>)}
          </Select>
        </div>
        {admin && <Button variant="danger-outline" onClick={() => setCancellingAll(true)}>Cancel all waiting…</Button>}
      </div>
      {done && <p role="status" className="text-body">{done}</p>}
      {error && <p role="alert" className="text-body text-danger">{error}</p>}
      {events.isPending ? (
        <p role="status" className="text-body text-muted">Reading the events…</p>
      ) : events.isError ? (
        <LoadError what="The events" />
      ) : list.length === 0 ? (
        <p className="text-body text-muted">
          {status === null ? "No event is kept for this endpoint." : `No ${EVENT_STATUS[status].word.toLowerCase()} event is kept for this endpoint.`}
        </p>
      ) : narrow ? (
        <ul aria-label="Events" className="flex flex-col">
          {list.map((e) => (
            <li key={e.id} className="flex flex-col items-start gap-1 border-t border-line py-2.5 first:border-t-0">
              <span className="flex flex-wrap items-center gap-2">
                {e.received_at && <When iso={e.received_at} />}
                <Status event={e} />
              </span>
              {e.reason && <span className="font-mono text-small break-all">{e.reason}</span>}
              <span className="text-small text-muted">
                {e.attempts === 1 ? "1 attempt" : `${e.attempts} attempts`}
                {e.next_attempt_at && <>, next <When iso={e.next_attempt_at} /></>}
                {e.request_count !== null && ` · ${e.request_count === 1 ? "1 run" : `${e.request_count} runs`} started`}
                {` · ${size(e.size_bytes)}`}
              </span>
              {cancelButton(e)}
            </li>
          ))}
        </ul>
      ) : (
        <Table label="Events">
          <thead>
            <tr>
              <Th>Received</Th><Th>Status</Th><Th>Reason</Th><Th>Attempts</Th><Th>Next attempt</Th><Th>Runs started</Th><Th>Size</Th>
              {admin && <Th><span className="sr-only">Actions</span></Th>}
            </tr>
          </thead>
          <tbody>
            {list.map((e) => (
              <tr key={e.id}>
                <Td className="text-small whitespace-nowrap">{e.received_at ? <When iso={e.received_at} /> : "—"}</Td>
                <Td><Status event={e} /></Td>
                <Td className="font-mono text-small">{e.reason ?? "—"}</Td>
                <Td className="font-mono text-small">{e.attempts}</Td>
                <Td className="text-small whitespace-nowrap">{e.next_attempt_at ? <When iso={e.next_attempt_at} /> : "—"}</Td>
                <Td className="font-mono text-small">{runs(e)}</Td>
                <Td className="font-mono text-small whitespace-nowrap">{size(e.size_bytes)}</Td>
                {admin && <Td className="text-right">{cancelButton(e)}</Td>}
              </tr>
            ))}
          </tbody>
        </Table>
      )}
      {list.length >= LISTED && <p className="text-small text-muted">Only the newest {LISTED} events are listed. Older ones are kept but not shown.</p>}
      <ConfirmDialog
        open={cancelling !== null}
        title="Cancel this event?"
        confirmLabel="Cancel the event"
        cancelLabel="Keep it"
        busy={cancel.isPending}
        onConfirm={() => { if (cancelling) cancel.mutate(cancelling); }}
        onCancel={() => setCancelling(null)}
      >
        {cancelling?.status === "dead"
          ? "The dead event is marked cancelled. It started no run and never will."
          : "The event stops waiting: it is never matched and starts no run. This can't be undone."}
      </ConfirmDialog>
      <ConfirmDialog
        open={cancellingAll}
        title={`Cancel every event ${endpoint?.name ?? "this endpoint"} has waiting?`}
        confirmLabel="Cancel all waiting"
        cancelLabel="Keep them"
        busy={cancelAll.isPending}
        onConfirm={() => cancelAll.mutate()}
        onCancel={() => setCancellingAll(false)}
      >
        Every event waiting to be matched is cancelled, including any not listed here. None of them starts a run. This
        can&apos;t be undone.
      </ConfirmDialog>
    </div>
  );  // prettier-ignore
}
