// SPDX-License-Identifier: Apache-2.0
// A simulation's result on the draft's canvas: tags beside each step, under the banner, until "Hide the result"; and,
// once the draft has moved on from the one it ran, what changed since.
import { useQuery } from "@tanstack/react-query";
import { useCallback, useMemo, useState } from "react";
import type { SyncState } from "../../../lib/draftSync";
import { findNode, idKey } from "../../../lib/graph";
import { ENDED, draftSnapshotQuery, type StepSummary } from "../../../lib/simulations";
import type { GraphDoc, NodeType } from "../../../lib/workflows";
import { tagsOf, type SimTag } from "./results";
import { changesOf, staleOf, type Changes, type Stale } from "./stale";
import type { SimulationSession } from "./useSimulation";

export interface ResultOnCanvas {
  /** The simulation's id, or null when there is none. */
  id: string | null;
  /** Its result is on the canvas: there is one, for someone who may simulate, and it isn't hidden. */
  shown: boolean;
  /** "Hide the result" hides this simulation's only: the next one shows again. */
  hide: () => void;
  show: () => void;
  /** The attempts a step is said "of": its own limit, else its type's. */
  attemptsOf: (s: StepSummary) => number | null;
  /** Why the result is from before the person's edits, once it ended; else null. */
  stale: Stale | null;
  /** The draft it ran, read once it is stale; and which steps changed since, are new since, or are gone. */
  ran: GraphDoc | null;
  changes: Changes | null;
  /** The tags beside each step, by its identity (`idKey`). */
  tags: Map<string, SimTag[]>;
}

/** `simulator`: whether the person may simulate here (never on a version's view). */
export function useResultOnCanvas({ tenantId, workflowId, simulation, simulator, doc, typeMap, sync }: {
  tenantId: string;
  workflowId: string;
  simulation: SimulationSession;
  simulator: boolean;
  doc: GraphDoc;
  typeMap: Map<string, NodeType>;
  sync: SyncState;
}): ResultOnCanvas {  // prettier-ignore
  const simulationId = simulation.state?.request.id ?? null;
  const [hiddenFor, setHiddenFor] = useState<string | null>(null);
  const resultShown = simulator && simulationId !== null && simulation.phase !== null && hiddenFor !== simulationId;
  const attemptsOf = useCallback(
    (s: StepSummary) => findNode(doc, s.step_id)?.options?.max_attempts ?? typeMap.get(s.type)?.retry.max_attempts ?? null,
    [doc, typeMap],
  );
  // Before the person's edits: once it ended, when the server's draft moved on or an edit here isn't saved; then the
  // draft it ran (its snapshot, read once) says which steps changed since, are new since, or are gone.
  const simulationEnded = simulation.phase !== null && ENDED.has(simulation.phase);
  const stale = simulationEnded && simulation.state ? staleOf(simulation.state.request.draft_revision, sync) : null;
  const snapshotId = simulation.state?.request.draft_snapshot_id ?? null;
  const snapshot = useQuery({ ...draftSnapshotQuery(tenantId, workflowId, snapshotId ?? ""), enabled: snapshotId !== null && stale !== null });
  const ran = snapshotId !== null && snapshot.data?.id === snapshotId ? snapshot.data.graph : null;
  const changes = useMemo(() => (stale && ran ? changesOf(ran, doc) : null), [stale, ran, doc]);
  const tags = useMemo(() => {
    const tags = new Map<string, SimTag[]>();
    if (!resultShown) return tags;
    for (const s of simulation.steps?.steps ?? []) {
      if (!findNode(doc, s.step_id)) continue; // no longer in the draft: the panel says so
      const since: SimTag[] = changes?.changed.has(idKey(s.step_id)) ? [{ text: "changed since", kind: "note" }] : [];
      tags.set(idKey(s.step_id), [...tagsOf(s, { maxAttempts: attemptsOf(s), ended: simulationEnded }), ...since]);
    }
    const from = simulation.state?.request.draft_revision;
    for (const id of changes?.added ?? []) tags.set(id, [{ text: `new since revision ${from}: no result`, kind: "note" }]);
    return tags;
  }, [resultShown, simulation.steps, simulation.state, simulationEnded, doc, changes, attemptsOf]);
  return { id: simulationId, shown: resultShown, hide: () => setHiddenFor(simulationId), show: () => setHiddenFor(null), attemptsOf, stale, ran, changes, tags };
}
