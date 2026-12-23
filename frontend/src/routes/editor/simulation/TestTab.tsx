// SPDX-License-Identifier: Apache-2.0
// A step's Test tab (4d-1c; the simulation design §7.6; the TestTab, TestResult and TestOther boards), beside Setup and
// Options, for editors: the values the step reads, its seed contract, read at the draft's saved revision; a step that
// can't run alone says why, in the server's words, and offers the workflow's simulation instead. A draft with problems
// is read once they're fixed, as admission reads it. "◌ Simulate step" saves first; when the save moved the draft, the
// contract is read again and shown before anything is sent: a new revision is never paired with an older contract.
// Under it, for an action, "Run step against Mist…" runs the step for real with the same values, once a dialog has said
// what will happen. One that may change something needs a connection, whose name the dialog asks to be typed, and
// someone who may publish; any other step shows nothing there.
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Button } from "../../../components/Button";
import { ApiError } from "../../../lib/client";
import { connectionTypesQuery, connectionsQuery } from "../../../lib/connections";
import { sameId } from "../../../lib/graph";
import { freeze, seedContractQuery, type Frozen, type StepSummary } from "../../../lib/simulations";
import type { GraphDoc, GraphNode, NodeType } from "../../../lib/workflows";
import { LatestResult } from "./LatestResult";
import { onlyReads } from "./lifecycle";
import { LiveStepDialog, confirming, labelOf, targetOf, type LiveValue } from "./LiveStepDialog";
import { Refusal } from "./Refusal";
import { SeedField } from "./SeedField";
import { collect, initialOf, titleOf, type SeedInput } from "./seeds";
import { StepResult } from "./StepResult";
import { resendable, type SimulationSession } from "./useSimulation";

export interface TestTabProps {
  tenantId: string;
  workflowId: string;
  node: GraphNode;
  doc: GraphDoc;
  types: Map<string, NodeType>;
  revision: number; // the draft's saved revision: the contract is read at it
  session: SimulationSession;
  blocked: boolean; // Simulate waits: a conflict, a save, a simulation not ended
  publisher: boolean; // may publish: a step that may change something is run for real by no one else
  onSave: () => Promise<number | null>; // the edits settled and saved: the revision saved, else null (the editor says why)
  onStart: (frozen: Frozen) => void;
  onSimulateWorkflow: () => void;
  onGoTo: (stepId: string) => void;
  onShowProblems: () => void;
  attemptsOf: (s: StepSummary) => number | null;
  iteration?: { key: string; n: number } | null; // the iteration the Simulation panel's "Open" asked for
}

const missingWords = (not: string, n: number) => `${not}: ${n} ${n === 1 ? "value is" : "values are"} missing.`;
const unreadWords = (not: string, n: number) => `${not}: ${n} ${n === 1 ? "value isn't" : "values aren't"} valid JSON.`;

export function TestTab(props: TestTabProps) {
  const { tenantId, workflowId, node, doc, types, revision, session, blocked, publisher, onSave, onStart, onSimulateWorkflow, onGoTo, onShowProblems, attemptsOf } = props;
  const latest = <LatestResult tenantId={tenantId} workflowId={workflowId} session={session} node={node} attemptsOf={attemptsOf} iteration={props.iteration ?? null} />;
  // The contract at the saved revision; while a newer one is read, the older stays shown (it's never sent with it).
  const contract = useQuery({ ...seedContractQuery(tenantId, workflowId, node.id, revision), placeholderData: keepPreviousData });
  const [inputs, setInputs] = useState<Record<string, SeedInput>>({});
  const [checked, setChecked] = useState<{ missing: string[]; problems: Record<string, string> } | null>(null);
  const [moved, setMoved] = useState<{ to: number; before: Set<string> } | null>(null); // a save moved the draft
  const [tried, setTried] = useState<"simulate" | "live">("simulate"); // which button the values were last checked for
  // A live run asked for, held until its dialog is confirmed: nothing is sent before.
  const [asking, setAsking] = useState<{ revision: number; values: Record<string, unknown>; absent: string[] } | null>(null);
  // An action runs for real from here: one that only reads; or one that may change something, on a named connection.
  const type = types.get(node.type);
  const reads = onlyReads(type);
  const confirmed = publisher && type?.kind === "action" && !reads ? confirming(node, type) : null;
  const writes = confirmed !== null;
  const connections = useQuery({ ...connectionsQuery(tenantId), enabled: reads || writes });
  const kinds = useQuery({ ...connectionTypesQuery(), enabled: reads || writes });
  // Refused for what was typed: the connection may have been renamed, so its name is read again for the next dialog.
  const qc = useQueryClient();
  const unconfirmed = session.local.kind === "refused" && session.local.error.code === "live_write_unconfirmed" ? session.local.error : null;
  useEffect(() => {
    if (unconfirmed) void qc.invalidateQueries({ queryKey: connectionsQuery(tenantId).queryKey });
  }, [unconfirmed, qc, tenantId]);
  if (contract.isPending) return <p className="text-small text-muted">Reading the values it reads…</p>;
  if (contract.isError) {
    const e = contract.error;
    if (e instanceof ApiError && e.code === "invalid") {
      return <Refusal error={e} doc={doc} heading={null} onGoTo={onGoTo} onShowProblems={onShowProblems} onTryAgain={() => void contract.refetch()} />;
    }
    if (e instanceof ApiError && e.status === 404) {
      return <p className="text-small text-muted">This step isn&apos;t in the saved draft yet: its values are read once it&apos;s saved.</p>;
    }
    return (
      <p className="flex flex-wrap items-center gap-2 text-small">
        The values it reads couldn&apos;t be read.
        <Button size="sm" onClick={() => void contract.refetch()}>Read them again</Button>
      </p>
    );
  }
  const c = contract.data;
  if (c.refused !== null) {
    return (
      <>
        <p className="text-small">{c.refused}</p>
        <div>
          <Button variant="simulate" size="md" onClick={onSimulateWorkflow}>◌ Simulate workflow</Button>
        </div>
        {latest}
      </>
    );
  }
  // The values the server refused for this step's test, on their fields; one with no field, above them.
  const local = session.local;
  // This step's own test: sent, or read since.
  const sending = local.kind === "submitting" || local.kind === "unknown" ? local.frozen.body.target?.step_id : undefined;
  const tested = session.state?.request.target_step_id ?? sending;
  const mine = typeof tested === "string" && sameId(tested, node.id);
  const refused = local.kind === "refused" && local.frozen.body.target && sameId(local.frozen.body.target.step_id, node.id) ? local.error : null;
  const refusedLive = local.kind === "refused" && local.frozen.body.mode === "live";
  const not = (live: boolean) => (live ? "Not run" : "Not simulated");
  const seedProblems = refused && Array.isArray((refused.body as { problems?: unknown } | null)?.problems)
    ? ((refused.body as { problems: { pointer: string; message: string }[] }).problems)
    : null;  // prettier-ignore
  const pointers = new Set(c.entries.map((e) => e.pointer));
  const added = moved && moved.to === c.draft_revision ? c.entries.filter((e) => !moved.before.has(e.pointer)).length : 0;
  const errorOf = (pointer: string) =>
    checked?.problems[pointer] ?? seedProblems?.find((p) => p.pointer === pointer)?.message ?? null;
  const missing = checked ? checked.missing.filter((p) => p in checked.problems).length : 0;
  const unread = checked ? Object.keys(checked.problems).length - missing : 0;

  /** The edits saved and the values read, for either button: null when something stops it, which is then shown. */
  async function ready(how: "simulate" | "live") {
    setChecked(null);
    setTried(how);
    const saved = await onSave();
    if (saved === null) return null;
    if (saved !== c.draft_revision) {
      setMoved({ to: saved, before: pointers });
      return null;
    }
    const out = collect(c, inputs, node.key);
    if ("problems" in out) {
      setChecked(out);
      return null;
    }
    setMoved(null);
    return { revision: saved, values: out.values, absent: out.absent };
  }

  async function simulate() {
    const got = await ready("simulate");
    if (got) onStart(freeze(got.revision, { target: { step_id: node.id, values: got.values, absent: got.absent } }));
  }

  /** The live run is only asked here: the dialog says what will happen, and its confirm sends it. */
  async function askLive() {
    if (connections.isError) void connections.refetch(); // its name is needed: read again
    const got = await ready("live");
    if (got) setAsking(got);
  }

  const target = confirmed ? labelOf(confirmed.kind, kinds.data) : type && reads ? targetOf(type, kinds.data) : null;
  const connectionName = confirmed ? (connections.data?.find((k) => sameId(k.id, confirmed.id))?.name ?? "") : "";
  const liveValues: LiveValue[] = asking
    ? c.entries.filter((e) => e.pointer in asking.values || asking.absent.includes(e.pointer)).map((e) => ({
        title: titleOf(e.pointer, doc, types, node.id), pointer: e.pointer, sensitive: e.sensitive,
        value: e.sensitive ? undefined : asking.values[e.pointer], absent: asking.absent.includes(e.pointer),
      }))
    : [];  // prettier-ignore

  return (
    <>
      <p className="text-small">
        Runs <span className="font-mono">{node.key}</span> alone, with these values in place of what the steps before it would give.
        Simulating it sends nothing.
      </p>
      {moved && moved.to === c.draft_revision && (
        <p role="status" className="text-small">
          {`Saving moved the draft to revision ${moved.to}${added > 0 ? `, and ${node.key} now reads ${added === 1 ? "one more value" : `${added} more values`}` : ""}. Check the values, then ${tried === "live" ? "run it" : "simulate"}.`}
        </p>
      )}
      {refused && !seedProblems && (
        <Refusal error={refused} doc={doc} heading={not(refusedLive)} onGoTo={onGoTo} onShowProblems={onShowProblems} onTryAgain={local.kind === "refused" && resendable(local.frozen) ? () => void session.checkAgain() : undefined} />
      )}
      {seedProblems && seedProblems.some((p) => !pointers.has(p.pointer)) && (
        <div className="flex flex-col gap-1 text-small">
          <p className="font-semibold">{not(refusedLive)}</p>
          {seedProblems.filter((p) => !pointers.has(p.pointer)).map((p) => <p key={p.pointer}>{`${p.pointer}: ${p.message}`}</p>)}
        </div>
      )}
      {(missing > 0 || unread > 0) && (
        <p role="alert" className="text-small text-danger">{missing > 0 ? missingWords(not(tried === "live"), missing) : unreadWords(not(tried === "live"), unread)}</p>
      )}
      <section aria-labelledby="test-values" className="flex flex-col gap-4">
        <div className="flex items-baseline justify-between gap-3">
          <h3 id="test-values" className="text-small font-semibold">Values it reads</h3>
          <span className="text-meta text-muted">{`revision ${c.draft_revision}`}</span>
        </div>
        {c.entries.length === 0 && <p className="text-small text-muted">It reads no values from before it.</p>}
        {c.entries.map((e) => (
          <SeedField
            key={e.pointer} entry={e} title={titleOf(e.pointer, doc, types, node.id)} input={inputs[e.pointer] ?? initialOf(e)}
            error={errorOf(e.pointer)} isNew={moved && moved.to === c.draft_revision && !moved.before.has(e.pointer) ? moved.to : null}
            onChange={(input) => {
              setInputs({ ...inputs, [e.pointer]: input });
              if (checked?.problems[e.pointer]) setChecked({ ...checked, problems: Object.fromEntries(Object.entries(checked.problems).filter(([p]) => p !== e.pointer)) });
            }}
          />
        ))}
      </section>
      <div className="flex flex-col items-start gap-1.5">
        <Button variant="simulate" size="md" disabled={blocked} onClick={() => void simulate()}>◌ Simulate step</Button>
        <p className="text-small text-muted">{`Each value is checked against what ${node.key} reads.`}</p>
        {type && (reads || writes) && (
          <>
            <Button variant="live-outline" size="md" disabled={blocked} onClick={() => void askLive()}>
              {target ? `Run step against ${target}…` : "Run step live…"}
            </Button>
            <p className="text-small text-muted">{`Runs ${node.key} for real with the same values${writes ? ", once you type its connection's name." : ". It only reads."}`}</p>
          </>
        )}
      </div>
      {type && (reads || writes) && (
        <LiveStepDialog
          open={asking !== null} node={node} type={type} target={target} writes={writes} connectionName={connectionName} unread={connections.isError} connections={connections.data} kinds={kinds.data} values={liveValues}
          onCancel={() => setAsking(null)}
          onConfirm={(confirm) => {
            if (asking === null) return;
            const { revision, values, absent } = asking;
            setAsking(null);
            onStart(freeze(revision, { target: { step_id: node.id, values, absent }, mode: "live", ...(confirm === undefined ? {} : { confirm }) }));
          }}
        />
      )}
      {mine && <StepResult session={session} stepKey={node.key} reads={reads} attemptsOf={attemptsOf} />}
      {latest}
    </>
  );
}
