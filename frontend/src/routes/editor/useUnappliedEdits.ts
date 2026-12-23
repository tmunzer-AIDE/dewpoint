// SPDX-License-Identifier: Apache-2.0
// What's typed in a panel but not in the draft: the editor's, never a control's, so a tab, a toggle or a closed
// drawer keeps it. Each is applied when it can be (focus left its control, Enter, or everything at once before an
// exit, an export, a publication), and kept with its reason when it can't.
import { useRef, useState } from "react";
import { admission, setConfig, setOptions, valueAt, type Changed } from "../../lib/config";
import { csvProblem } from "../../lib/csv";
import { findNode } from "../../lib/graph";
import type { Path } from "../../lib/schemaForm";
import {
  TRIGGERS, applyAll, applyUnapplied, baseOf, droppedWhy, isStale, lineageOf, unappliedId, within, type Unapplied, type UnappliedKind,
} from "../../lib/unapplied";  // prettier-ignore
import type { GraphDoc, GraphEdge, GraphNode, NodeType } from "../../lib/workflows";
import { CANT, type DrawerActions } from "./drawer/context";
import type { PanelActions } from "./triggers/context";

/** A change that takes ports away, to be asked about: the document it makes, the edges that go with the ports, and
 * the unapplied edits it applies. */
export type PortsQuestion = { next: GraphDoc; dropped: GraphEdge[]; release: string[] };

export interface UnappliedEdits {
  /** The edits, as drawn. */
  unapplied: ReadonlyMap<string, Unapplied>;
  /** The edits as of now: written at once, so a decision made between renders reads every keystroke. */
  pending: () => ReadonlyMap<string, Unapplied>;
  /** Forget these edits: applied, or discarded on purpose. */
  drop: (ids: string[]) => void;
  /** Every edit that can be applied, applied as one undo step; those that can't, returned with their reasons. */
  settleAll: () => Unapplied[];
  /** A rename's word on formulas, for its step's drawer while the draft is the one the rename made. */
  renamed: { doc: GraphDoc; node: string; text: string } | null;
  /** What a step's drawer may do to the draft. */
  stepActions: (nodeId: string) => DrawerActions;
  /** What the Triggers panel may do to the draft: never a write a save would refuse (the graph's admission, its CSV
   * declaration); what can't be written yet is held as a step's is. */
  triggersActions: () => PanelActions;
}

export function useUnappliedEdits({ draftNow, typeOf, change, askPorts }: {
  draftNow: () => GraphDoc;
  typeOf: (node: GraphNode) => NodeType | undefined;
  /** One edit to the draft, said unless `message` is null, sharing an undo step with those of its `mark`: whether it
   * landed (the draft may be read only by now). */
  change: (next: GraphDoc, message: string | null, then?: string, mark?: string) => boolean;
  askPorts: (question: PortsQuestion) => void;
}): UnappliedEdits {  // prettier-ignore
  // The ref is the record, written at once; the state draws it.
  const unappliedRef = useRef<ReadonlyMap<string, Unapplied>>(new Map());
  const [unapplied, setUnapplied] = useState(unappliedRef.current);
  const setRecord = (next: ReadonlyMap<string, Unapplied>) => {
    unappliedRef.current = next;
    setUnapplied(next);
  };
  const keep = (u: Unapplied) => setRecord(new Map(unappliedRef.current).set(u.id, u));
  const drop = (ids: string[]) => {
    if (!ids.some((id) => unappliedRef.current.has(id))) return;
    const next = new Map(unappliedRef.current);
    for (const id of ids) next.delete(id);
    setRecord(next);
  };
  // Kept when the rename is applied with the rest, and said in no other step's drawer.
  const [renamed, setRenamed] = useState<{ doc: GraphDoc; node: string; text: string } | null>(null);

  /** A panel's change to the draft. Refused when the graph's format would refuse it; asked first when it takes ports
   * away; else recorded, and the unapplied edits it carries released. Why it wasn't made, or null (made, or asked). */
  function writeDraft(changed: Changed, how: { mark?: string; release?: string[]; said?: string | null } = {}): string | null {
    const refused = admission(changed.doc);
    if (refused !== null) return refused;
    if (changed.dropped.length > 0) {
      askPorts({ next: changed.doc, dropped: changed.dropped, release: how.release ?? [] });
      return null;
    }
    if (!change(changed.doc, how.said ?? null, undefined, how.mark)) return CANT;
    drop(how.release ?? []);
    return null;
  }

  /** One unapplied edit applied now (focus left its control, Enter): why it stays unapplied, or null. A name moves its
   * entry, so what's typed inside the entry is applied with it, first, or the name waits. */
  function applyEdit(id: string): string | null {
    const u = unappliedRef.current.get(id);
    if (!u) return null;
    if (u.kind === "name") return restructureStep(u.node, u.pointer);
    const now = draftNow();
    const node = findNode(now, u.node);
    const result = applyUnapplied(now, u, node ? typeOf(node) : undefined);
    // Asked before it takes ports away: until the answer, and after a Cancel, its control says why.
    const why =
      "problem" in result ? result.problem
      : result.dropped.length > 0 ? (writeDraft(result, { release: [id] }) ?? droppedWhy(result.dropped, result.doc))
      : writeDraft(result, { release: [id], said: result.said });  // prettier-ignore
    if (why !== null) keep({ ...u, why });
    else if (!("problem" in result) && result.note !== null) setRenamed({ doc: result.doc, node: u.node, text: result.note });
    return why;
  }

  /** The unapplied edits at `pointer` and below in a step applied; then, with `then`, what `make` makes of the value
   * at `path` written: one undo step. An edit that can't be applied stops it, said at its control. */
  function restructureStep(nodeId: string, pointer: string, then?: { path: Path; make: (current: unknown) => unknown }): string | null {
    const now = draftNow();
    const { doc: settled, applied, left } = applyAll(now, unappliedRef.current.values(), typeOf, within(nodeId, pointer));
    for (const u of left) keep(u);
    if (left.length > 0) return left[0]!.why;
    let changed: Changed = { doc: settled, dropped: [] };
    const node = findNode(settled, nodeId);
    if (then && node) {
      const current = valueAt(node.config ?? {}, then.path);
      const made = then.make(current);
      if (made !== current) changed = setConfig(settled, nodeId, then.path, made, typeOf(node));
    }
    if (changed.doc === now) return null;
    return writeDraft(changed, { release: applied.map((u) => u.id) });
  }

  function stepActions(nodeId: string): DrawerActions {
    const id = (kind: UnappliedKind, pointer: string) => unappliedId(nodeId, kind, pointer);
    const stepType = () => {
      const node = findNode(draftNow(), nodeId);
      return node ? typeOf(node) : undefined;
    };
    return {
      set: (path, value, mark) => writeDraft(setConfig(draftNow(), nodeId, path, value, stepType()), { mark }),
      options: (options, mark) => writeDraft(setOptions(draftNow(), nodeId, options, stepType()), { mark }),
      held: (kind, pointer) => unapplied.get(id(kind, pointer)),
      hold: (kind, pointer, holding) => {
        // What it's typed over is recorded when the edit begins, and kept while it's typed.
        const was = unappliedRef.current.get(id(kind, pointer));
        const u: Unapplied = { ...holding, id: id(kind, pointer), node: nodeId, kind, pointer, base: "", lineage: [] };
        keep({ ...u, base: was?.base ?? baseOf(draftNow(), u), lineage: was?.lineage ?? lineageOf(draftNow(), u) });
      },
      release: (kind, pointer) => drop([id(kind, pointer)]),
      discard: (pointer) => drop([...unappliedRef.current.values()].filter(within(nodeId, pointer)).map((u) => u.id)),
      apply: (kind, pointer) => applyEdit(id(kind, pointer)),
      stale: (kind, pointer) => {
        const u = unappliedRef.current.get(id(kind, pointer));
        return u !== undefined && isStale(draftNow(), u);
      },
      rebase: (kind, pointer) => {
        const u = unappliedRef.current.get(id(kind, pointer));
        if (u) keep({ ...u, base: baseOf(draftNow(), u), lineage: lineageOf(draftNow(), u), why: null });
      },
      restructure: (pointer, then) => restructureStep(nodeId, pointer, then),
    };
  }

  function triggersActions(): PanelActions {
    const id = (kind: UnappliedKind, pointer: string) => unappliedId(TRIGGERS, kind, pointer);
    return {
      update: (make, said = null, mark) => {
        const now = draftNow();
        const next = make(now);
        if (next === now) return null;
        const refused = csvProblem(next.settings?.csv);
        return refused ?? writeDraft({ doc: next, dropped: [] }, { mark, said });
      },
      held: (kind, pointer) => unapplied.get(id(kind, pointer)),
      hold: (kind, pointer, holding) => {
        const was = unappliedRef.current.get(id(kind, pointer));
        const u: Unapplied = { ...holding, id: id(kind, pointer), node: TRIGGERS, kind, pointer, base: "", lineage: [] };
        keep({ ...u, base: was?.base ?? baseOf(draftNow(), u), lineage: was?.lineage ?? lineageOf(draftNow(), u) });
      },
      release: (kind, pointer) => drop([id(kind, pointer)]),
      apply: (kind, pointer) => applyEdit(id(kind, pointer)),
      discard: (pointer) => drop([...unappliedRef.current.values()].filter(within(TRIGGERS, pointer)).map((u) => u.id)),
      stale: (kind, pointer) => {
        const u = unappliedRef.current.get(id(kind, pointer));
        return u !== undefined && isStale(draftNow(), u);
      },
      rebase: (kind, pointer) => {
        const u = unappliedRef.current.get(id(kind, pointer));
        if (u) keep({ ...u, base: baseOf(draftNow(), u), lineage: lineageOf(draftNow(), u), why: null });
      },
    };
  }

  function settleAll(): Unapplied[] {
    const all = [...unappliedRef.current.values()];
    // The latest document, not the render's: after a save was awaited, a render's own is older.
    const { doc: next, applied, left, note } = applyAll(draftNow(), all, typeOf, () => true);
    for (const u of left) keep(u);
    if (applied.length === 0) return left;
    if (!change(next, applied.length === 1 ? "Applied an edit" : `Applied ${applied.length} edits`)) return all;
    drop(applied.map((u) => u.id));
    if (note !== null) setRenamed({ doc: next, ...note });
    return left;
  }

  return { unapplied, pending: () => unappliedRef.current, drop, settleAll, renamed, stepActions, triggersActions };
}
