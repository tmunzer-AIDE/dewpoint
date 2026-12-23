// SPDX-License-Identifier: Apache-2.0
// Settings → Audit log, for the tenant's admins and owners (audit.view): what was done in the tenant, newest first,
// with who did it, the action, what it was done to, and its details as text. One action can be asked for by its exact
// name. Older entries are read a page at a time. Anyone else is told they have no access: the API would refuse them.
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useId, useState, type FormEvent } from "react";
import { Button } from "../components/Button";
import { Field } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { Table, Td, Th } from "../components/Table";
import { When } from "../components/When";
import { PAGE, auditQuery, detailRows, target, who, type AuditEntry } from "../lib/audit";
import { ApiError } from "../lib/client";
import { useNarrow } from "../lib/media";
import { useDocumentTitle } from "../lib/title";
import { canAdmin, tenantQuery } from "../lib/workflows";

/** An entry in full: its number, the whole ids the row shortens, and each detail as text (never as markup). */
function Details({ entry }: { entry: AuditEntry }) {
  const rows: [string, string][] = [["Entry", String(entry.seq)]];
  if (entry.actor_id) rows.push(["Actor id", entry.actor_id]);
  if (entry.target_id) rows.push(["Target id", entry.target_id]);
  const details = detailRows(entry.details);
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-small">
      {rows.map(([key, value]) => (
        <Fragment key={key}>
          <dt className="text-muted">{key}</dt>
          <dd className="font-mono break-all">{value}</dd>
        </Fragment>
      ))}
      {details.map(([key, value]) => (
        <Fragment key={`detail:${key}`}>
          <dt className="font-mono text-muted">{key}</dt>
          <dd className="font-mono break-all whitespace-pre-wrap">{value}</dd>
        </Fragment>
      ))}
      {details.length === 0 && (
        <>
          <dt className="text-muted">Details</dt>
          <dd>None recorded.</dd>
        </>
      )}
    </dl>
  );
}

export function AuditLogPage({ tenantId }: { tenantId: string }) {
  useDocumentTitle("Audit log");
  const qc = useQueryClient();
  const tenant = useQuery(tenantQuery(tenantId));
  const allowed = canAdmin(tenant.data?.role);
  const [action, setAction] = useState<string | null>(null);
  const [typed, setTyped] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const log = useInfiniteQuery({ ...auditQuery(tenantId, action), enabled: allowed });
  const narrow = useNarrow();
  const suggestions = useId();
  const entries = log.data?.pages.flat() ?? [];
  // The actions seen in the whole log as read so far, offered as the field is typed in.
  const known = [...new Set((qc.getQueryData(auditQuery(tenantId, null).queryKey)?.pages.flat() ?? []).map((e) => e.action))].sort();
  const refused = log.error instanceof ApiError && log.error.status === 403;

  function filter(e: FormEvent) {
    e.preventDefault();
    setOpen(null);
    setAction(typed.trim() || null);
  }
  function showAll() {
    setTyped("");
    setOpen(null);
    setAction(null);
  }

  const heading = (
    <div>
      <h2 className="text-body-lg font-semibold">Audit log</h2>
      <p className="mt-0.5 text-small text-muted">What was done in this tenant, and by whom. Entries are never changed or removed.</p>
    </div>
  );
  if (tenant.isError) {
    return (
      <div className="flex flex-col gap-2.5">
        {heading}
        <LoadError what="The audit log" />
      </div>
    );
  }
  if ((tenant.isSuccess && !allowed) || refused) {
    return (
      <div className="flex flex-col gap-2.5">
        {heading}
        <p className="text-body">You don&apos;t have access to the audit log. This tenant&apos;s admins and owners can read it.</p>
      </div>
    );
  }

  const detailsButton = (e: AuditEntry) => (
    <Button size="sm" aria-label={`Entry ${e.seq}, details`} aria-expanded={open === e.seq} onClick={() => setOpen(open === e.seq ? null : e.seq)}>
      Details
    </Button>
  );
  return (
    <div className="flex flex-col gap-3">
      {heading}
      <form onSubmit={filter} aria-label="Filter the audit log" className="flex max-w-md flex-col gap-2">
        <Field label="Action" value={typed} list={suggestions} autoComplete="off" spellCheck={false} maxLength={64}
          hint="The action's exact name, like member.add." onChange={(e) => setTyped(e.target.value)} />
        <datalist id={suggestions}>
          {known.map((a) => <option key={a} value={a} />)}
        </datalist>
        <div className="flex flex-wrap gap-2">
          <Button size="md" type="submit">Filter</Button>
          {action !== null && <Button size="md" onClick={showAll}>Show all</Button>}
        </div>
      </form>
      {log.isPending ? (
        <p role="status" className="text-body text-muted">Reading the audit log…</p>
      ) : log.isLoadingError ? (
        <p className="flex flex-wrap items-center gap-3">
          <span role="alert" className="text-body text-danger">The audit log couldn&apos;t be read.</span>
          <Button size="sm" onClick={() => void log.refetch()}>Try again</Button>
        </p>
      ) : entries.length === 0 ? (
        <p className="text-body text-muted">{action === null ? "Nothing is recorded yet." : `No entry has the action ${action}.`}</p>
      ) : narrow ? (
        <ul aria-label="Audit log" className="flex flex-col">
          {entries.map((e) => (
            <li key={e.seq} className="flex flex-col items-start gap-1 border-t border-line py-2.5 first:border-t-0">
              <span className="font-mono text-small break-all">{e.action}</span>
              <span className="break-all">{who(e)}</span>
              <span className="text-small text-muted"><When iso={e.at} /> · {target(e)}</span>
              {detailsButton(e)}
              {open === e.seq && <Details entry={e} />}
            </li>
          ))}
        </ul>
      ) : (
        <Table label="Audit log">
          <thead>
            <tr><Th>Time</Th><Th>Who</Th><Th>Action</Th><Th>Target</Th><Th><span className="sr-only">Details</span></Th></tr>
          </thead>
          <tbody>
            {entries.map((e) => (
              <Fragment key={e.seq}>
                <tr>
                  <Td className="text-small whitespace-nowrap"><When iso={e.at} /></Td>
                  <Td>{who(e)}</Td>
                  <Td className="font-mono text-small">{e.action}</Td>
                  <Td className="text-small">{target(e)}</Td>
                  <Td className="text-right">{detailsButton(e)}</Td>
                </tr>
                {open === e.seq && (
                  <tr>
                    <Td colSpan={5}><Details entry={e} /></Td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </Table>
      )}
      {log.hasNextPage ? (
        <div className="flex flex-wrap items-center gap-3">
          {/* Never disabled while it reads: a disabled button drops the keyboard's focus to the page. */}
          <Button size="md" aria-disabled={log.isFetchingNextPage || undefined} onClick={() => { if (!log.isFetchingNextPage) void log.fetchNextPage(); }}>
            Load more
          </Button>
          <span className="text-small text-muted">
            {log.isFetchingNextPage
              ? "Reading older entries…"
              : log.isFetchNextPageError
                ? "Older entries couldn't be read. Try again."
                : `The ${PAGE} most recent first.`}
          </span>
        </div>
      ) : (
        entries.length > 0 && <p className="text-small text-muted">No older entries.</p>
      )}
    </div>
  );  // prettier-ignore
}
