// SPDX-License-Identifier: Apache-2.0
// The workflows list (screen 1a; 4b rulings 4-7): each workflow's state at a glance, filters, the enable switch for
// publishers, export, a copy, and archiving: an archived workflow is off and listed apart, until restored. No delete. 4c-3b adds the Trigger column (ruling 68: what starts
// it besides a person) and, under a workflow's name, why it needs attention. 4e-2 adds Start… on each row that can start,
// for the roles that hold run.start: the run form, then the new run's page.
import * as Dropdown from "@radix-ui/react-dropdown-menu";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { Button } from "../components/Button";
import { MoreIcon } from "../components/icons";
import { LoadError } from "../components/LoadError";
import { Segmented } from "../components/Segmented";
import { Switch } from "../components/Switch";
import { Table, Td, Th } from "../components/Table";
import { announce } from "../lib/announce";
import { ApiError, client, ok } from "../lib/client";
import { downloadJson, fileName } from "../lib/download";
import { canStart, startable } from "../lib/runForm";
import { RUN_STATUS, type Tone } from "../lib/runStatus";
import { useDocumentTitle } from "../lib/title";
import { attentionWords, triggerColumn } from "../lib/triggers";
import { archivedWorkflowsQuery, canEdit, canPublish, notPortable, portableHint, since, tenantQuery, workflowsQuery, type PortableProblem, type WorkflowRow } from "../lib/workflows";
import { NewWorkflow } from "./NewWorkflow";
import { useLand } from "./runs/landing";
import { LazyRunForm } from "./runs/LazyRuns";

type Filter = "all" | "published" | "unpublished" | "attention";

// Never published counts as unpublished changes (4b ruling 6): the server says so in `unpublished_changes`.
const FILTERS: { value: Filter; label: string; keep: (w: WorkflowRow) => boolean }[] = [
  { value: "all", label: "All", keep: () => true },
  { value: "published", label: "Published", keep: (w) => w.active_version_id !== null },
  { value: "unpublished", label: "Unpublished changes", keep: (w) => w.unpublished_changes },
  { value: "attention", label: "Needs attention", keep: (w) => w.needs_attention.length > 0 },
];

// A run's status in every run's words (the runs design §5.5), its dot repeating them.
const DOT: Record<Tone, string> = { waiting: "bg-line-strong", running: "bg-accent", ok: "bg-ok", danger: "bg-danger", neutral: "bg-line-strong" };

function Version({ w }: { w: WorkflowRow }) {
  if (w.active_version_number === null) return <span className="text-muted">Not published</span>;
  return (
    <span className="font-mono text-small">
      v{w.active_version_number}
      {w.unpublished_changes && <span className="font-sans text-muted"> · unpublished changes</span>}
    </span>
  );
}

// Each run's link a 24 px target at least (WCAG 2.5.8): the two sit one above the other, closer than that apart.
const RUN_LINK = "inline-flex min-h-[24px] items-center underline underline-offset-2";

/** The last live run, what attention follows; the last simulation apart, in the simulation colour (4b ruling 7). Each
 * links to its run's page (the runs design §5.1). */
function LastRun({ tenantId, w }: { tenantId: string; w: WorkflowRow }) {
  const live = w.last_run;
  const simulated = w.last_simulation;
  if (!live && !simulated) return <span className="text-muted">No runs yet</span>;
  return (
    <span className="flex flex-col gap-0.5 text-small">
      {live ? (
        <span className="inline-flex items-center gap-2">
          <span aria-hidden="true" className={`size-2 rounded-sm ${DOT[RUN_STATUS[live.status].tone]}`} />
          <Link to="/t/$tenantId/runs/$runId" params={{ tenantId, runId: live.id }} className={RUN_LINK}>
            {RUN_STATUS[live.status].word} · {since(live.at)}
          </Link>
        </span>
      ) : (
        <span className="text-muted">No live runs yet</span>
      )}
      {simulated && (
        <Link to="/t/$tenantId/runs/$runId" params={{ tenantId, runId: simulated.id }} className={`${RUN_LINK} self-start text-sim`}>
          Simulated: {RUN_STATUS[simulated.status].word} · {since(simulated.at)}
        </Link>
      )}
    </span>
  );
}

export function WorkflowsPage({ tenantId, startNew = false }: { tenantId: string; startNew?: boolean }) {
  useDocumentTitle("Workflows");
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [archived, setArchived] = useState(false); // which list is shown: the workflows in use, or the archived ones
  const inUse = useQuery(workflowsQuery(tenantId));
  const putAway = useQuery({ ...archivedWorkflowsQuery(tenantId), enabled: archived });
  const list = archived ? putAway : inUse;
  const tenant = useQuery(tenantQuery(tenantId));
  const [filter, setFilter] = useState<Filter>("all");
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(startNew);
  const [starting, setStarting] = useState<WorkflowRow | null>(null);
  const land = useLand(tenantId);

  function closeNew() {
    setCreating(false);
    if (startNew) void navigate({ to: "/t/$tenantId/workflows", params: { tenantId }, search: {} });
  }

  const toggle = useMutation({
    mutationFn: (w: { id: string; name: string; enabled: boolean }) =>
      ok(
        client.PATCH("/api/v1/t/{tenant_id}/workflows/{workflow_id}", {
          params: { path: { tenant_id: tenantId, workflow_id: w.id } },
          body: { enabled: w.enabled },
        }),
      ),
    onMutate: () => setError(null),
    onSuccess: async (_, w) => {
      announce(`${w.name} switched ${w.enabled ? "on" : "off"}`);
      await qc.invalidateQueries({ queryKey: ["workflows", tenantId] });
    },
    onError: (e, w) => {
      const first = e instanceof ApiError && e.code === "not_enableable"
        ? (e.body as { diagnostics?: { message: string }[] }).diagnostics?.[0]?.message
        : undefined;  // prettier-ignore
      setError(first ? `${w.name} can't be switched on: ${first}` : `${w.name} couldn't be switched. Try again.`);
    },
  });

  const shelve = useMutation({
    mutationFn: (w: { id: string; name: string; archive: boolean }) =>
      ok(
        client.POST(w.archive ? "/api/v1/t/{tenant_id}/workflows/{workflow_id}/archive" : "/api/v1/t/{tenant_id}/workflows/{workflow_id}/restore", {
          params: { path: { tenant_id: tenantId, workflow_id: w.id } },
        }),
      ),
    onMutate: () => setError(null),
    onSuccess: async (_, w) => {
      announce(w.archive ? `${w.name} archived: it's off, and listed under Archived` : `${w.name} restored: it's off until you switch it on`);
      await qc.invalidateQueries({ queryKey: ["workflows", tenantId] });
    },
    onError: (_, w) => setError(`${w.name} couldn't be ${w.archive ? "archived" : "restored"}. Try again.`),
  });

  /** A new workflow with the same draft, named "<name> copy" (then "copy 2"…): unpublished, with no trigger of its own. */
  async function duplicate(w: WorkflowRow) {
    setError(null);
    try {
      const path = { tenant_id: tenantId };
      const source = await ok(client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}", { params: { path: { ...path, workflow_id: w.id } } }));
      for (let n = 1; n <= 5; n++) {
        const name = `${w.name} copy${n === 1 ? "" : ` ${n}`}`.slice(0, 100);
        try {
          const made = await ok(client.POST("/api/v1/t/{tenant_id}/workflows", { params: { path }, body: { name, draft: source.draft } }));
          await qc.invalidateQueries({ queryKey: ["workflows", tenantId] });
          void navigate({ to: "/t/$tenantId/workflows/$workflowId", params: { tenantId, workflowId: made.id } });
          return;
        } catch (e) {
          if (!(e instanceof ApiError && e.code === "name_taken")) throw e;
        }
      }
      setError(`${w.name} has several copies already. Rename one, then try again.`);
    } catch {
      setError(`${w.name} couldn't be duplicated. Try again.`);
    }
  }

  async function exportOne(w: WorkflowRow) {
    try {
      const doc = await ok(
        client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}/export", {
          params: { path: { tenant_id: tenantId, workflow_id: w.id } },
        }),
      );
      downloadJson(fileName(w.name, ".dewpoint.json"), doc);
    } catch (e) {
      if (e instanceof ApiError && e.code === "not_portable") {
        const problems = (e.body as { problems: PortableProblem[] }).problems;
        const hint = portableHint(problems);
        setError(`${w.name} can't be exported as a portable file: ${notPortable(problems)}.${hint ? ` ${hint}` : ""} Open it to download the draft as it is.`);
        return;
      }
      setError(`${w.name} couldn't be exported. Try again.`);
    }
  }

  const rows = list.data ?? [];
  const named = rows.filter((w) => w.name.toLowerCase().includes(text.trim().toLowerCase()));
  const shown = archived ? named : named.filter(FILTERS.find((f) => f.value === filter)!.keep);
  const editor = canEdit(tenant.data?.role);
  const publisher = canPublish(tenant.data?.role);
  const starter = canStart(tenant.data?.role);

  return (
    <section className="flex flex-col gap-4 p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-h1 font-semibold">Workflows</h1>
        {canEdit(tenant.data?.role) && (
          <Button variant="primary" size="md" onClick={() => setCreating(true)} data-testid="workflow-new">
            New workflow
          </Button>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <label className="flex min-w-0 flex-1 basis-56 flex-col gap-1 sm:max-w-80">
          <span className="sr-only">Filter by name</span>
          <input
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder="Filter by name"
            className="min-h-9 w-full rounded-lg border border-line-control bg-surface px-3 text-body placeholder:text-muted"
          />
        </label>
        {!archived && (
          <Segmented
            label="Show"
            value={filter}
            onChange={setFilter}
            options={FILTERS.map((f) => ({ value: f.value, label: f.label, count: named.filter(f.keep).length }))}
          />
        )}
        <Button size="md" aria-pressed={archived} onClick={() => { setError(null); setArchived(!archived); }}>
          {archived ? "Back to workflows" : "Archived"}
        </Button>
      </div>
      {error && <p role="alert" className="text-body text-danger">{error}</p>}
      {list.isError ? (
        <LoadError what="The workflows" />
      ) : (
        <Table label={archived ? "Archived workflows" : "Workflows"}>
          <thead>
            <tr>
              <Th>Name</Th><Th>Trigger</Th><Th>Version</Th><Th>Last run</Th><Th>Last 24 h</Th><Th>Enabled</Th>
              <Th><span className="sr-only">Actions</span></Th>
            </tr>
          </thead>
          <tbody>
            {shown.map((w) => (
              <tr key={w.id}>
                <Td>
                  <span className="flex flex-col gap-0.5">
                    <Link to="/t/$tenantId/workflows/$workflowId" params={{ tenantId, workflowId: w.id }} className="font-medium text-accent-ink">
                      {w.name}
                    </Link>
                    {attentionWords(w.needs_attention) && <span className="text-small text-danger">{attentionWords(w.needs_attention)}</span>}
                  </span>
                </Td>
                <Td className="text-small">{triggerColumn(w.triggers)}</Td>
                <Td><Version w={w} /></Td>
                <Td><LastRun tenantId={tenantId} w={w} /></Td>
                <Td className="font-mono text-small">
                  {w.runs_24h.live}
                  {w.runs_24h.simulate > 0 && <span className="font-sans text-sim"> +{w.runs_24h.simulate} simulated</span>}
                </Td>
                <Td>
                  {archived ? (
                    <span className="text-small text-muted">Archived {w.archived_at ? since(w.archived_at) : ""}</span>
                  ) : publisher ? (
                    <Switch
                      checked={w.enabled}
                      label={`Enable ${w.name}`}
                      disabled={toggle.isPending}
                      onCheckedChange={(enabled) => toggle.mutate({ id: w.id, name: w.name, enabled })}
                    />
                  ) : (
                    <span className="text-small">{w.enabled ? "On" : "Off"}</span>
                  )}
                </Td>
                <Td>
                  <div className="flex items-center justify-end gap-2">
                    {archived && publisher && (
                      <Button size="sm" aria-label={`Restore ${w.name}`} disabled={shelve.isPending} onClick={() => shelve.mutate({ id: w.id, name: w.name, archive: false })}>Restore</Button>
                    )}
                    {!archived && starter && startable(w) && (
                      <Button size="sm" aria-haspopup="dialog" aria-label={`Start a run of ${w.name}`} onClick={() => setStarting(w)}>Start…</Button>
                    )}
                    <Dropdown.Root modal={false}>
                      <Dropdown.Trigger aria-label={`Actions for ${w.name}`} className="inline-grid min-h-8 place-items-center rounded-md border border-line-strong bg-surface px-2 text-small text-ink hover:bg-surface-hover">
                        <MoreIcon />
                      </Dropdown.Trigger>
                      <Dropdown.Portal>
                        <Dropdown.Content align="end" sideOffset={4} className="min-w-40 rounded-lg border border-line bg-surface p-1 shadow-dialog">
                          <Dropdown.Item
                            onSelect={() => void navigate({ to: "/t/$tenantId/workflows/$workflowId", params: { tenantId, workflowId: w.id } })}
                            className="cursor-pointer rounded-md px-3 py-2 text-body data-[highlighted]:bg-accent-soft data-[highlighted]:text-accent-ink"
                          >
                            Open
                          </Dropdown.Item>
                          <Dropdown.Item
                            onSelect={() => void exportOne(w)}
                            className="cursor-pointer rounded-md px-3 py-2 text-body data-[highlighted]:bg-accent-soft data-[highlighted]:text-accent-ink"
                          >
                            Export
                          </Dropdown.Item>
                          {editor && (
                            <Dropdown.Item onSelect={() => void duplicate(w)} className="cursor-pointer rounded-md px-3 py-2 text-body data-[highlighted]:bg-accent-soft data-[highlighted]:text-accent-ink">
                              Duplicate
                            </Dropdown.Item>
                          )}
                          {publisher && !archived && (
                            <Dropdown.Item onSelect={() => shelve.mutate({ id: w.id, name: w.name, archive: true })} className="cursor-pointer rounded-md px-3 py-2 text-body data-[highlighted]:bg-accent-soft data-[highlighted]:text-accent-ink">
                              Archive
                            </Dropdown.Item>
                          )}
                        </Dropdown.Content>
                      </Dropdown.Portal>
                    </Dropdown.Root>
                  </div>
                </Td>
              </tr>
            ))}
            {list.data && shown.length === 0 && (
              <tr>
                <Td colSpan={7} className="text-muted">
                  {rows.length > 0 ? "No workflow matches." : archived ? "No archived workflow." : "No workflows yet."}
                </Td>
              </tr>
            )}
          </tbody>
        </Table>
      )}
      <p className="text-small text-muted">
        By hand is always possible once published; the Trigger column names what else starts it. A disabled workflow keeps its versions and its
        history; nothing starts it. An archived one is disabled and listed apart, until it's restored.
      </p>
      {/* Asked for by the address (?new) too: opened only once the role is known to create one. */}
      {creating && canEdit(tenant.data?.role) && <NewWorkflow tenantId={tenantId} onClose={closeNew} />}
      {starting && <LazyRunForm tenantId={tenantId} workflow={starting} onStarted={land} onClose={() => setStarting(null)} />}
    </section>
  );
}
