// SPDX-License-Identifier: Apache-2.0
// The saved draft's check: asked for on opening and after each save, with what only a publication found, and what
// the canvas and the panels draw from the two.
import { useEffect, useMemo, useRef, useState } from "react";
import { client, ok } from "../../lib/client";
import type { SyncState } from "../../lib/draftSync";
import { idKey } from "../../lib/graph";
import { canEdit, type Diagnostic } from "../../lib/workflows";
import { checkState, lastOf, type Check, type CheckState } from "./check";
import type { PublishProblems } from "./ProblemsPanel";
import type { Problems } from "./StepCard";

export const NO_DIAGNOSTICS: Diagnostic[] = []; // one empty list, so a memo over it holds
type Validation = ReturnType<typeof lastOf>;

export interface DraftCheck {
  /** Where the check stands against the draft as saved and edited now. */
  checked: CheckState;
  /** The last answer, current or not. */
  last: Validation;
  /** The last answer while it is current, else null: badges and the step panel's problems are current only. */
  trusted: Validation;
  /** What only publish found, with the snapshot it was found in; whether that snapshot is still the draft. */
  publishProblems: PublishProblems | null;
  publishCurrent: boolean;
  /** What publish found, while current; else none. */
  published: Diagnostic[];
  /** Per step, by its identity (`idKey`): its problems, its formulas evaluated separately, and whether it may not run. */
  problems: Map<string, Problems>;
  separate: Map<string, number>;
  conditional: Set<string>;
  /** The problems counted on the toolbar: a stale publish finding never counts. */
  count: number;
  /** Check the saved draft again (validate needs workflow.edit: a viewer's asks nothing). */
  validate: () => Promise<void>;
  /** What a publication found, or null once one went through. */
  found: (problems: PublishProblems | null) => void;
}

export function useDraftCheck(tenantId: string, workflowId: string, role: string | null, sync: SyncState): DraftCheck {
  // An editor checks on opening: its first frame already says so, never "Not checked" for an instant.
  const [check, setCheck] = useState<Check>(() => (canEdit(role) ? { status: "checking", last: null } : { status: "unchecked" }));
  const [publishProblems, setPublishProblems] = useState<PublishProblems | null>(null);
  const asked = useRef(0); // the newest check asked for: an older one's answer or failure says nothing

  /** Its answer names the revision it checked. */
  const validate = useRef(async () => {});
  validate.current = async () => {
    if (!canEdit(role)) return;
    const n = ++asked.current;
    setCheck((c) => ({ status: "checking", last: lastOf(c) }));
    try {
      const answer = await ok(
        client.POST("/api/v1/t/{tenant_id}/workflows/{workflow_id}/validate", {
          params: { path: { tenant_id: tenantId, workflow_id: workflowId } },
        }),
      );
      if (n === asked.current) setCheck({ status: "done", last: answer });
    } catch {
      if (n === asked.current) setCheck((c) => ({ status: "failed", last: lastOf(c) }));
    }
  };
  useEffect(() => void validate.current(), []);

  const checked = checkState(check, sync);
  const last = lastOf(check);
  const trusted = checked === "current" ? last : null;
  // What only publish found is current only for the snapshot it was found in: the same saved revision, and no edit
  // since (a pending edit leaves the revision as it was, never the generation).
  const publishCurrent =
    publishProblems !== null && publishProblems.revision === sync.revision &&
    publishProblems.generation === sync.generation && sync.generation === sync.savedGeneration;  // prettier-ignore
  const published = publishCurrent && publishProblems ? publishProblems.diagnostics : NO_DIAGNOSTICS;
  // Keyed by the step's identity (`idKey`): the server names steps by their canonical ids, the draft as authored.
  const problems = useMemo(() => {
    const counts = new Map<string, Problems>();
    for (const d of [...(trusted?.diagnostics ?? []), ...published]) {
      if (!d.node) continue;
      const c = counts.get(idKey(d.node)) ?? { errors: 0, warnings: 0 };
      counts.set(idKey(d.node), d.severity === "error" ? { ...c, errors: c.errors + 1 } : { ...c, warnings: c.warnings + 1 });
    }
    return counts;
  }, [trusted, published]);
  const separate = useMemo(() => {
    const counts = new Map<string, number>();
    for (const x of trusted?.expressions ?? []) {
      if (x.node && x.mode === "activity") counts.set(idKey(x.node), (counts.get(idKey(x.node)) ?? 0) + 1);
    }
    return counts;
  }, [trusted]);
  // The steps that may not run, from the current check: a badge on each.
  const conditional = useMemo(() => new Set((trusted?.conditional_steps ?? []).map(idKey)), [trusted]);
  const count = (last?.diagnostics.length ?? 0) + published.length;
  return {
    checked, last, trusted, publishProblems, publishCurrent, published, problems, separate, conditional, count,
    validate: () => validate.current(),
    found: setPublishProblems,
  };  // prettier-ignore
}
