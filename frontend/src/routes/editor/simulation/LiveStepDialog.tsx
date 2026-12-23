// SPDX-License-Identifier: Apache-2.0
// Before a step is run for real from its Test tab: what will happen, said plainly before anything is sent. Only a step
// that reads is offered this, so there is no typed confirmation: the connection it opens (a Mist one with its cloud
// and org), the operation, the values it is given as they were entered (a sensitive one never shown), and that the
// request is real and only reads. Cancel, or the live button.
import { ConfirmDialog } from "../../../components/ConfirmDialog";
import type { Schemas } from "../../../lib/client";
import { sameId } from "../../../lib/graph";
import type { GraphNode, NodeType } from "../../../lib/workflows";

type Connection = Schemas["ConnectionOut"];
type ConnectionType = Schemas["ConnectionTypeOut"];

/** The connection fields a node type declares, each with the kind of connection it takes. */
export function connectionFields(type: NodeType): { name: string; kind: string }[] {
  const props = (type.config_schema as { properties?: Record<string, Record<string, unknown>> }).properties ?? {};
  return Object.entries(props).flatMap(([name, prop]) => {
    const kind = prop?.["x-dewpoint-connection"];
    return typeof kind === "string" ? [{ name, kind }] : [];
  });
}

/** What a live step runs against, as its button and dialog say it: Mist, another connection type by its label, or
 * null when the step names no connection (or its type's label isn't read yet). */
export function targetOf(type: NodeType, kinds: ConnectionType[] | undefined): string | null {
  const kind = connectionFields(type)[0]?.kind;
  if (kind === undefined) return null;
  return kind === "mist" ? "Mist" : (kinds?.find((k) => k.key === kind)?.label ?? null);
}

/** A value as it was entered, for reading back: text as it is, anything else as JSON. */
const entered = (v: unknown) => (typeof v === "string" ? v : JSON.stringify(v));

export interface LiveValue {
  title: string;
  pointer: string;
  /** What was entered; a sensitive value is never given here. */
  value: unknown;
  sensitive: boolean;
  absent: boolean;
}

export function LiveStepDialog({ open, node, type, target, connections, kinds, values, onConfirm, onCancel }: {
  open: boolean; node: GraphNode; type: NodeType; target: string | null;
  connections: Connection[] | undefined; kinds: ConnectionType[] | undefined; values: LiveValue[];
  onConfirm: () => void; onCancel: () => void;
}) {  // prettier-ignore
  const config = (node.config ?? {}) as Record<string, unknown>;
  const facts: [string, string][] = [];
  for (const f of connectionFields(type)) {
    const id = config[f.name];
    const found = typeof id === "string" ? connections?.find((c) => sameId(c.id, id)) : undefined;
    facts.push(["Connection", found ? found.name : connections ? "A connection that isn't in this tenant" : "Not read yet"]);
    if (found && f.kind === "mist") {
      const cloud = found.config.cloud;
      const org = found.config.org_id;
      if (typeof cloud === "string") facts.push(["Cloud", kinds?.find((k) => k.key === "mist")?.clouds?.[cloud] ?? cloud]);
      if (typeof org === "string") facts.push(["Org ID", org]);
    }
  }
  facts.push(["Operation", type.title]);
  return (
    <ConfirmDialog
      open={open} tone="live" title={target ? `Run ${node.key} against ${target}` : `Run ${node.key} live`} confirmLabel="Run step"
      onConfirm={onConfirm} onCancel={onCancel}
    >
      <p className="text-ink">
        {target ? `This makes a real request to ${target}.` : "This runs the step for real, not as a simulation."} It only reads: nothing is changed.
      </p>
      <dl className="mt-3 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-small">
        {facts.map(([k, v], i) => (
          <div key={i} className="contents">
            <dt className="text-muted">{k}</dt>
            <dd className="break-words text-ink">{v}</dd>
          </div>
        ))}
      </dl>
      <h3 className="mt-3 text-small font-semibold text-ink">Values it is given</h3>
      {values.length === 0 ? (
        <p className="text-small">None: it reads no values from before it.</p>
      ) : (
        <dl className="mt-1 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-small">
          {values.map((v) => (
            <div key={v.pointer} className="contents">
              <dt className="text-muted" title={v.pointer}>{v.title}</dt>
              <dd className="break-words text-ink">{v.sensitive ? "hidden" : v.absent ? "absent" : entered(v.value)}</dd>
            </div>
          ))}
        </dl>
      )}
    </ConfirmDialog>
  );
}
