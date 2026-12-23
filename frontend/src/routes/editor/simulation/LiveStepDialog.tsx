// SPDX-License-Identifier: Apache-2.0
// Before a step is run for real from its Test tab: what will happen, said plainly before anything is sent: the
// connection it opens (a Mist one with its cloud and org), the operation, and the values it is given as they were
// entered (a sensitive one never shown). A step that only reads says so, and asks for nothing more. One that may change
// something says that, and holds its live button until its connection's name is typed; the server checks it again.
import { useState } from "react";
import { ConfirmDialog } from "../../../components/ConfirmDialog";
import { Field } from "../../../components/Field";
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
  return labelOf(connectionFields(type)[0]?.kind, kinds);
}

/** The connection whose name confirms a step that may change something, as the server picks it: that of the first
 * connection field that has a value, by field name; null when the step names none. */
export function confirming(node: GraphNode, type: NodeType): { id: string; kind: string } | null {
  const config = (node.config ?? {}) as Record<string, unknown>;
  const named = connectionFields(type).flatMap(({ name, kind }) => {
    const id = config[name];
    return typeof id === "string" && id !== "" ? [{ name, id, kind }] : [];
  });
  named.sort((a, b) => (a.name < b.name ? -1 : 1));
  return named[0] ?? null;
}

/** A kind of connection, as a person reads it; null for none, or one whose label isn't read yet. */
export function labelOf(kind: string | undefined, kinds: ConnectionType[] | undefined): string | null {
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

export function LiveStepDialog({ open, node, type, target, writes, connectionName, unread, connections, kinds, values, onConfirm, onCancel }: {
  open: boolean; node: GraphNode; type: NodeType; target: string | null;
  writes: boolean; connectionName: string; // it may change something: this name must be typed; "" when it isn't known
  unread: boolean; // the connections couldn't be read
  connections: Connection[] | undefined; kinds: ConnectionType[] | undefined; values: LiveValue[];
  onConfirm: (confirm?: string) => void; onCancel: () => void;
}) {  // prettier-ignore
  const [typed, setTyped] = useState("");
  const matches = typed.trim() !== "" && typed.trim() === connectionName.trim();
  const held = writes && !matches;
  const unknown = connections ? "It can't be confirmed: its connection isn't in this tenant."
    : unread ? "It can't be confirmed: the connection's name couldn't be read. Cancel, then try again."
    : "It can't be confirmed yet: the connection's name is being read.";  // prettier-ignore
  const confirm = () => {
    if (held) return;
    setTyped("");
    onConfirm(writes ? typed : undefined);
  };
  const config = (node.config ?? {}) as Record<string, unknown>;
  const facts: [string, string][] = [];
  for (const f of connectionFields(type)) {
    const id = config[f.name];
    if (writes && !id) continue; // an optional one it doesn't name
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
      confirmDisabled={held} onConfirm={confirm}
      onCancel={() => {
        setTyped("");
        onCancel();
      }}
    >
      <p className="text-ink">
        {writes
          ? `This makes a real request that changes ${target ?? "the system it calls"}. It may not be possible to undo.`
          : `${target ? `This makes a real request to ${target}.` : "This runs the step for real, not as a simulation."} It only reads: nothing is changed.`}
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
      {writes && (
        // Enter in the field confirms, once the name matches.
        <form
          className="mt-4 text-ink"
          onSubmit={(e) => {
            e.preventDefault();
            confirm();
          }}
        >
          <Field
            label="Type the connection's name to confirm" value={typed} onChange={(e) => setTyped(e.target.value)}
            autoComplete="off" autoCapitalize="none" spellCheck={false}
            hint={connectionName === "" ? unknown : <>Connection name: <span className="font-semibold break-words whitespace-pre-wrap text-ink">{connectionName}</span></>}
          />
        </form>
      )}
    </ConfirmDialog>
  );
}
