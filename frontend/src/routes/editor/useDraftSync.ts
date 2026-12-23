// SPDX-License-Identifier: Apache-2.0
// The draft's saving: one saver for the editor's life, and its state as the toolbar draws it.
import { useEffect, useRef, useState, type RefObject } from "react";
import { announce } from "../../lib/announce";
import { ApiError, client, ok } from "../../lib/client";
import { ConflictError, DraftSync, type SyncState } from "../../lib/draftSync";
import type { WorkflowDetail } from "../../lib/workflows";

export interface DraftSaving {
  sync: SyncState;
  /** The saver, null until the editor has mounted and once it has gone. */
  saver: RefObject<DraftSync | null>;
}

/** `onSettled` is called after each save that settles, as the latest render gave it. */
export function useDraftSync(tenantId: string, workflow: WorkflowDetail, onSettled: () => void): DraftSaving {
  const [sync, setSyncState] = useState<SyncState>({
    status: "saved", revision: workflow.draft_revision, unpublished: workflow.unpublished_changes, generation: 0,
    savedGeneration: 0, savedHash: workflow.draft_graph_hash, activeNumber: workflow.active_version_number,
  });  // prettier-ignore
  const saver = useRef<DraftSync | null>(null);
  const settled = useRef(onSettled);
  settled.current = onSettled;
  // A save that failed is said, not only shown (WCAG 4.1.3): the edits made after it would otherwise go on unsaved
  // unnoticed. A conflict has its own alert.
  useEffect(() => {
    if (sync.status === "error") announce("Your latest edits aren't saved. Retry is in the toolbar.");
  }, [sync.status]);
  // Made in an effect, so StrictMode's second mount (main.tsx) gets a live saver: its cleanup disposes the first.
  useEffect(() => {
    const s = new DraftSync({
      revision: workflow.draft_revision,
      unpublished: workflow.unpublished_changes,
      savedHash: workflow.draft_graph_hash,
      activeNumber: workflow.active_version_number,
      onChange: setSyncState,
      onSettled: () => settled.current(),
      save: async (next, revision) => {
        try {
          return await ok(
            client.PUT("/api/v1/t/{tenant_id}/workflows/{workflow_id}/draft", {
              params: { path: { tenant_id: tenantId, workflow_id: workflow.id }, header: { "If-Match": String(revision) } },
              body: next,
            }),
          );
        } catch (e) {
          if (e instanceof ApiError && e.status === 409) throw new ConflictError();
          throw e;
        }
      },
    });
    saver.current = s;
    return () => s.dispose();
  }, [tenantId, workflow]);
  return { sync, saver };
}
