// SPDX-License-Identifier: Apache-2.0
// A tenant's connections, of every type the plugins declare: listed, added, edited (its secret replaced or kept),
// verified and deleted. A type's form is its config schema's fields, then its secret's.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useRef, useState } from "react";
import { Button } from "../components/Button";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Field, Select } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { StatusBadge } from "../components/StatusBadge";
import { Table, Td, Th } from "../components/Table";
import { ApiError, client, ok, type Schemas } from "../lib/client";
import { fieldsOf, sentValues, startValues, summary, type ConnectionField, type FormValues } from "../lib/connectionForm";
import { connectionTypesQuery, connectionsQuery } from "../lib/connections";
import { useDocumentTitle } from "../lib/title";

type Connection = Schemas["ConnectionOut"];
type ConnectionType = Schemas["ConnectionTypeOut"];

/** What a refusal's body may name: the fields refused, or the workflows that use the connection. */
const named = (e: unknown, key: "fields" | "workflows"): string[] => {
  const body = e instanceof ApiError && typeof e.body === "object" && e.body !== null ? (e.body as Record<string, unknown>) : {};
  return Array.isArray(body[key]) ? (body[key] as unknown[]).filter((v): v is string => typeof v === "string") : [];
};

/** A choice as it's shown: a Mist cloud by its host. */
const shownChoice = (type: ConnectionType | undefined, field: string, value: string): string =>
  (field === "cloud" ? type?.clouds?.[value] : undefined) ?? value;

function FormFields({ fields, values, refused, type, prefix, secret, keeps, onChange }: {
  fields: ConnectionField[]; values: FormValues; refused: ReadonlySet<string>; type: ConnectionType; prefix: string;
  secret?: boolean; keeps?: boolean; onChange: (name: string, value: string) => void;
}) {  // prettier-ignore
  return fields.map((f) => {
    const error = refused.has(f.name) ? "Check this value." : undefined;
    // A field that may stay empty says so, but for a stored secret, whose hint says what leaving it empty does.
    const label = f.required || f.kind === "choice" || keeps ? f.label : `${f.label} (optional)`;
    const common = { label, error, value: values[f.name] ?? "", "data-testid": `${prefix}-${f.name}` };
    if (f.kind === "choice") {
      return (
        <Select key={f.name} {...common} hint={f.hint ?? undefined} onChange={(e) => onChange(f.name, e.target.value)}>
          {!f.required && <option value="">Default</option>}
          {f.options.map((o) => <option key={o} value={o}>{shownChoice(type, f.name, o)}</option>)}
        </Select>
      );
    }
    const stored = secret ? "Stored encrypted. It is never shown again." : null;
    const kept = keeps ? "Leave empty to keep the stored one." : null;
    const hint = [kept, f.hint, stored].filter(Boolean).join(" ") || undefined;
    return (
      <Field key={f.name} {...common} hint={hint} required={f.required && !keeps} type={secret ? "password" : "text"}
        autoComplete="off" inputMode={f.kind === "integer" ? "numeric" : undefined}
        onChange={(e) => onChange(f.name, e.target.value)} />
    );
  });
}

/** The add form, or the edit form of `editing`. A new mount each time it opens: what was typed is forgotten. */
function ConnectionForm({ tenantId, types, editing, onSaved, onCancel }: {
  tenantId: string; types: ConnectionType[]; editing: Connection | null; onSaved: () => void; onCancel: () => void;
}) {
  // A new connection starts as a Mist one, the type every deployment has; the list is in the types' own order.
  const [typeKey, setTypeKey] = useState(editing?.type ?? (types.find((t) => t.key === "mist") ?? types[0])?.key ?? "");
  const type = types.find((t) => t.key === typeKey);
  const configFields = useMemo(() => fieldsOf(type?.config_schema), [type]);
  const secretFields = useMemo(() => fieldsOf(type?.secret_schema), [type]);
  const [name, setName] = useState(editing?.name ?? "");
  const [config, setConfig] = useState<FormValues>(() => startValues(configFields, editing?.config));
  const [secret, setSecret] = useState<FormValues>(() => startValues(secretFields));
  const [error, setError] = useState<string | null>(null);
  const [refused, setRefused] = useState<ReadonlySet<string>>(new Set());

  function chooseType(key: string) {
    const next = types.find((t) => t.key === key);
    setTypeKey(key);
    setConfig(startValues(fieldsOf(next?.config_schema)));
    setSecret(startValues(fieldsOf(next?.secret_schema)));
    setRefused(new Set());
  }

  const save = useMutation({
    mutationFn: () => {
      const sentSecret = sentValues(secretFields, secret);
      if (editing) {
        return ok(client.PATCH("/api/v1/t/{tenant_id}/connections/{connection_id}", {
          params: { path: { tenant_id: tenantId, connection_id: editing.id } },
          // The secret goes only when one was typed: left empty, the stored one stays.
          body: { name, config: sentValues(configFields, config), ...(Object.keys(sentSecret).length > 0 ? { secret: sentSecret } : {}) },
        }));
      }
      return ok(client.POST("/api/v1/t/{tenant_id}/connections", {
        params: { path: { tenant_id: tenantId } },
        body: { type: typeKey, name, config: sentValues(configFields, config), secret: sentSecret },
      }));
    },
    onSuccess: onSaved,
    onError: (e) => {
      const code = e instanceof ApiError ? e.code : "";
      setRefused(new Set(code === "invalid" ? named(e, "fields") : []));
      setError(
        code === "name_taken" ? "A connection with this name exists."
        : code === "secret_required" ? "Its destination changed: enter the secret again."
        : e instanceof ApiError && e.status === 403 ? "You don't have permission to manage connections."
        : "Check the fields and try again.",
      );
    },
  });

  const title = editing ? `Edit ${editing.name}` : "Add connection";
  if (!type) return null;
  return (
    <form aria-label={title} className="flex flex-col gap-3.5 self-start rounded-lg border border-line bg-surface p-5"
      onSubmit={(e) => { e.preventDefault(); setError(null); save.mutate(); }}>
      <h2 className="text-body-lg font-semibold">{title}</h2>
      {editing ? <p className="text-small text-muted">{type.label}</p> : (
        <Select label="Type" value={typeKey} onChange={(e) => chooseType(e.target.value)} data-testid="conn-type">
          {types.map((t) => <option key={t.key} value={t.key}>{t.label}</option>)}
        </Select>
      )}
      <Field label="Name" required autoFocus maxLength={100} value={name} onChange={(e) => setName(e.target.value)}
        data-testid="conn-name" />
      <FormFields fields={configFields} values={config} refused={refused} type={type} prefix="conn-config"
        onChange={(field, value) => setConfig((v) => ({ ...v, [field]: value }))} />
      <FormFields fields={secretFields} values={secret} refused={refused} type={type} prefix="conn-secret" secret
        keeps={!!editing} onChange={(field, value) => setSecret((v) => ({ ...v, [field]: value }))} />
      {error && <p role="alert" className="text-body text-danger">{error}</p>}
      <div className="flex gap-2">
        <Button variant="primary" type="submit" disabled={save.isPending} data-testid="conn-save">Save</Button>
        <Button onClick={onCancel}>Cancel</Button>
      </div>
    </form>
  );
}

export function ConnectionsPage({ tenantId }: { tenantId: string }) {
  const qc = useQueryClient();
  const path = { tenant_id: tenantId };
  const list = useQuery(connectionsQuery(tenantId));
  const types = useQuery(connectionTypesQuery());
  const typeOf = (key: string) => types.data?.find((t) => t.key === key);
  // What is open beside the list: the add form, a connection's edit form, or nothing. Its opener gets focus back.
  const [open, setOpen] = useState<{ editing: Connection | null; opens: number } | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const [removing, setRemoving] = useState<Connection | null>(null);
  const [removeError, setRemoveError] = useState<string | null>(null);
  const [verifyError, setVerifyError] = useState<string | null>(null);
  useDocumentTitle("Connections");
  const refresh = () => qc.invalidateQueries({ queryKey: ["connections", tenantId] });

  function show(editing: Connection | null, from: HTMLElement) {
    opener.current = from;
    setOpen((was) => ({ editing, opens: (was?.opens ?? 0) + 1 }));
  }
  function close() {
    setOpen(null);
    opener.current?.focus();
  }

  const verify = useMutation({
    mutationFn: (id: string) =>
      ok(client.POST("/api/v1/t/{tenant_id}/connections/{connection_id}/verify", {
        params: { path: { ...path, connection_id: id } },
      })),
    onMutate: () => setVerifyError(null),
    onSuccess: refresh,
    onError: async (e) => {
      setVerifyError(
        e instanceof ApiError && e.code === "changed_during_verification"
          ? "The connection was edited while it was being verified. The result was discarded; verify again."
          : "Verification could not be completed.",
      );
      await refresh();
    },
  });
  const remove = useMutation({
    mutationFn: (id: string) =>
      ok(client.DELETE("/api/v1/t/{tenant_id}/connections/{connection_id}", { params: { path: { ...path, connection_id: id } } })),
    onSuccess: async () => {
      setRemoving(null);
      if (open?.editing && open.editing.id === removing?.id) setOpen(null);
      await refresh();
    },
    onError: (e) => {
      const workflows = named(e, "workflows");
      setRemoveError(
        !(e instanceof ApiError) || e.code !== "connection_in_use" ? "The connection couldn't be deleted."
        : workflows.length > 0 ? `It's used by ${workflows.length === 1 ? "an enabled workflow" : "enabled workflows"}: ${workflows.join(", ")}. Disable ${workflows.length === 1 ? "it" : "them"} or choose another connection there first.`
        : "A run that hasn't started yet uses it. Try again once it has started.",
      );
    },
  });

  return (
    <section className="flex flex-col gap-4 p-6">
      <h1 className="text-h1 font-semibold">Connections</h1>
      {verifyError && <p role="alert" className="text-body text-danger">{verifyError}</p>}
      <div className={`grid grid-cols-1 gap-5 ${open ? "xl:grid-cols-[minmax(0,1fr)_400px]" : ""}`}>
        <div className="flex min-w-0 flex-col gap-2.5">
          <div className="flex flex-wrap items-end justify-between gap-4">
            <p className="text-small text-muted">The accounts and destinations a workflow's steps use. Secrets are stored encrypted and never shown.</p>
            <Button variant="primary" size="md" disabled={!types.data?.length} data-testid="conn-add"
              onClick={(e) => show(null, e.currentTarget)}>
              Add connection
            </Button>
          </div>
          {list.isError ? <LoadError what="The connections" /> : <Table label="Connections">
            <thead>
              <tr><Th>Name</Th><Th>Type</Th><Th>Details</Th><Th>Status</Th><Th><span className="sr-only">Actions</span></Th></tr>
            </thead>
            <tbody>
              {list.data?.map((c) => {
                const type = typeOf(c.type);
                return (
                  <tr key={c.id} data-testid="conn-row">
                    <Td className="font-medium">{c.name}</Td>
                    <Td>{type?.label ?? c.type}</Td>
                    <Td className="font-mono text-small">
                      {summary(fieldsOf(type?.config_schema), c.config, (field, value) => shownChoice(type, field, value))}
                    </Td>
                    <Td className="whitespace-nowrap"><StatusBadge status={c.status} detail={c.status_detail} privilege={c.privilege} /></Td>
                    <Td className="text-right">
                      <span className="inline-flex justify-end gap-2">
                        <Button size="sm" aria-label={`Verify ${c.name}`} onClick={() => verify.mutate(c.id)} disabled={verify.isPending}>Verify</Button>
                        <Button size="sm" aria-label={`Edit ${c.name}`} disabled={!type} onClick={(e) => show(c, e.currentTarget)}>Edit</Button>
                        <Button size="sm" aria-label={`Delete ${c.name}`} onClick={() => { setRemoveError(null); setRemoving(c); }}>Delete</Button>
                      </span>
                    </Td>
                  </tr>
                );
              })}
              {list.data?.length === 0 && (
                <tr><Td colSpan={5} className="text-muted">No connection yet.</Td></tr>
              )}
            </tbody>
          </Table>}
        </div>
        {open && types.data && (
          <ConnectionForm key={open.opens} tenantId={tenantId} types={types.data} editing={open.editing} onCancel={close}
            onSaved={() => { close(); void refresh(); }} />
        )}
      </div>
      <ConfirmDialog open={removing !== null} title="Delete this connection?" confirmLabel="Delete" busy={remove.isPending}
        onConfirm={() => { if (removing) { setRemoveError(null); remove.mutate(removing.id); } }}
        onCancel={() => setRemoving(null)}>
        <p>
          <span className="font-medium">{removing?.name}</span> and its stored secret are removed. A workflow that still
          names it fails at that step until it's given another connection.
        </p>
        {removeError && <p role="alert" className="mt-3 text-danger">{removeError}</p>}
      </ConfirmDialog>
    </section>
  );
}
