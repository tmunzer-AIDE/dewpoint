// SPDX-License-Identifier: Apache-2.0
// The draft's undo history: the document on the canvas, and the steps back and forward from it. Local to the editor.
import { useRef, useState } from "react";
import { begin, record, redo, undo, type History } from "../../lib/history";
import type { GraphDoc } from "../../lib/workflows";

export interface DraftHistory {
  /** The draft as this render draws it. */
  doc: GraphDoc;
  /** The draft as of now: a decision made between renders (an exit awaiting a save) settles against the document
   * that save made, never one captured before it waited. */
  draftNow: () => GraphDoc;
  /** One edit, recorded: edits sharing a field's `mark` are one undo step. */
  commit: (next: GraphDoc, mark?: string) => void;
  /** One step back, or forward with `forward`: the document it made, or null when there is none that way. */
  travel: (forward: boolean) => GraphDoc | null;
}

export function useDraftHistory(initial: () => GraphDoc): DraftHistory {
  const [history, setHistory] = useState<History<GraphDoc>>(() => begin(initial()));
  // Written at once, beside the state that draws it.
  const now = useRef(history);
  const set = (next: History<GraphDoc>) => {
    now.current = next;
    setHistory(next);
  };
  return {
    doc: history.present,
    draftNow: () => now.current.present,
    commit: (next, mark) => set(record(now.current, next, mark)),
    travel: (forward) => {
      const next = forward ? redo(now.current) : undo(now.current);
      if (next === now.current) return null;
      set(next);
      return next.present;
    },
  };
}
