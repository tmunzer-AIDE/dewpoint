// SPDX-License-Identifier: Apache-2.0
// Settings → Data retention: how many days the tenant keeps its runs, run requests and webhook events after they end.
// Every member reads it (tenant.view); admins and owners set it (tenant.manage), within the bounds the API gives. A
// lower value hides older data at once and it is then deleted, so that change is confirmed first. The API decides
// every write: a value it refuses is said at the field.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Button } from "../components/Button";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Field } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { ApiError } from "../lib/client";
import { days, retentionQuery, setRetention } from "../lib/retention";
import { useDocumentTitle } from "../lib/title";
import { canAdmin, tenantQuery } from "../lib/workflows";

export function RetentionPage({ tenantId }: { tenantId: string }) {
  useDocumentTitle("Data retention");
  const qc = useQueryClient();
  const tenant = useQuery(tenantQuery(tenantId));
  const manage = canAdmin(tenant.data?.role);
  const retention = useQuery(retentionQuery(tenantId));
  const kept = retention.data;
  // What is typed: nothing until the person types, so the field shows the value as read.
  const [typed, setTyped] = useState<string | null>(null);
  const [fieldError, setFieldError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const [lowering, setLowering] = useState<number | null>(null);
  const bounds = kept ? `Enter a whole number of days from ${kept.min_days} to ${kept.max_days}.` : "";

  const save = useMutation({
    mutationFn: (n: number) => setRetention(tenantId, n),
    onMutate: () => { setFieldError(null); setError(null); setDone(null); },
    onSuccess: async (saved) => {
      setLowering(null);
      setTyped(null);
      setDone(`Saved: run data is kept for ${days(saved.runs_days)}.`);
      await qc.invalidateQueries({ queryKey: ["retention", tenantId] });
    },
    onError: (e) => {
      setLowering(null);
      if (e instanceof ApiError && e.status === 422) setFieldError(bounds);
      else if (e instanceof ApiError && e.status === 403) setError("Only this tenant's admins and owners change its retention.");
      else setError("The retention wasn't saved. Try again.");
    },
  });  // prettier-ignore

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!kept) return;
    const text = (typed ?? String(kept.runs_days)).trim();
    setDone(null);
    setError(null);
    if (!/^\d+$/.test(text)) return setFieldError(bounds);
    const n = Number(text);
    if (n === kept.runs_days) return setFieldError(null);
    if (n < kept.runs_days) {
      setFieldError(null);
      return setLowering(n); // asked first: what it hides is then deleted
    }
    save.mutate(n);
  }

  return (
    <div className="flex max-w-2xl flex-col gap-3">
      <div>
        <h2 className="text-body-lg font-semibold">Data retention</h2>
        <p className="mt-0.5 text-small text-muted">How long this tenant keeps its runs, run requests and webhook events after they end.</p>
      </div>
      {retention.isError ? (
        <LoadError what="The retention" />
      ) : !kept ? (
        <p role="status" className="text-body text-muted">Reading the retention…</p>
      ) : (
        <>
          <p className="text-body">
            Run data is kept for <span className="font-semibold">{days(kept.runs_days)}</span> after it ends. Past that, it leaves
            the Runs page and every other screen at once, and the next retention sweep deletes it for good. What hasn&apos;t
            ended (a running run, a waiting event) is never removed.
          </p>
          <p className="text-small text-muted">
            A shorter period hides older data straight away, and the next sweep deletes it. A longer period shows again
            only what hasn&apos;t been deleted yet.
          </p>
          {done && <p role="status" className="text-body">{done}</p>}
          {error && <p role="alert" className="text-body text-danger">{error}</p>}
          {manage ? (
            <form onSubmit={submit} noValidate aria-label="Data retention" className="flex flex-col gap-3 rounded-lg border border-line bg-surface p-4">
              <div className="max-w-56">
                <Field label="Days kept" type="number" inputMode="numeric" min={kept.min_days} max={kept.max_days} step={1}
                  value={typed ?? String(kept.runs_days)} error={fieldError ?? undefined}
                  hint={`From ${kept.min_days} to ${kept.max_days} days. The default is ${kept.default_days}.`}
                  onChange={(e) => { setTyped(e.target.value); setFieldError(null); }} />
              </div>
              <div>
                <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
              </div>
            </form>
          ) : (
            tenant.isSuccess && <p className="text-small text-muted">Changing it needs the admin role.</p>
          )}
        </>
      )}
      <ConfirmDialog
        open={lowering !== null}
        title={kept && lowering !== null ? `Keep run data for ${days(lowering)} instead of ${kept.runs_days}?` : ""}
        confirmLabel={lowering !== null ? `Keep ${days(lowering)}` : "Keep"}
        busy={save.isPending}
        onConfirm={() => { if (lowering !== null) save.mutate(lowering); }}
        onCancel={() => setLowering(null)}
      >
        {kept && lowering !== null &&
          `Runs, run requests and webhook events that ended more than ${days(lowering)} ago are hidden at once and then deleted. Deleted data can't be brought back by raising the period again.`}
      </ConfirmDialog>
    </div>
  );  // prettier-ignore
}
