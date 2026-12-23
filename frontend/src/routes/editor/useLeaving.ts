// SPDX-License-Identifier: Apache-2.0
// Leaving the editor is one transaction. Its one decision: save what's pending; when that can't be done (a failed
// save, a conflict, an edit that can't be applied), ask the person. The router's blocker awaits it for every
// navigation (the breadcrumb, the rail, the palette, the tenant switcher); sign-out and an ended session ask it
// through `leaving`. Exits that overlap share the decision in flight, so one answer settles every one of them.
// Once an exit is agreed to, the document is held until the exit completes (the editor unmounts) or is withdrawn (a
// sign-out that failed): no edit can land after the consent and be discarded under it, and the navigation that
// follows sign-out doesn't ask again. Every exit that joins a decision holds the document in its own right: one
// withdrawn gives it back only when no other still holds it (a router exit sent back here must not release a
// sign-out that joined it).
import { useBlocker, useMatch, useRouter } from "@tanstack/react-router";
import { useEffect, useRef, useState, type RefObject } from "react";
import type { DraftSync } from "../../lib/draftSync";
import { guardLeaving } from "../../lib/leaving";
import type { Unapplied } from "../../lib/unapplied";

type Exit = "router" | "guard";

export interface Leaving {
  /** An exit was agreed to: no edit until it completes or is withdrawn. As drawn. */
  held: boolean;
  /** The same, as of now: written at once, for an edit that asks between renders. */
  agreed: () => boolean;
  /** The person is being asked whether to leave without saving. */
  asked: boolean;
  /** Their answer. */
  answer: (leave: boolean) => void;
}

export function useLeaving({ saver, pending, settle }: {
  saver: RefObject<DraftSync | null>;
  /** Whether something is typed in a panel and not in the draft, as of now. */
  pending: () => boolean;
  /** Every such edit that can be applied, applied: those left. */
  settle: () => readonly Unapplied[];
}): Leaving {  // prettier-ignore
  const [held, setHeld] = useState(false);
  const [leaveQuestion, setLeaveQuestion] = useState<((leave: boolean) => void) | null>(null);
  const deciding = useRef<Promise<boolean> | null>(null);
  const agreed = useRef(false);
  const holders = useRef(new Set<Exit>()); // the exits the consent stands for
  const joined = useRef(new Set<Exit>()); // the exits waiting on the decision in flight
  const waiting = useRef(pending);
  waiting.current = pending;
  const unsaved = () => (saver.current?.unsaved ?? false) || waiting.current();
  const decide = useRef<(by: Exit) => Promise<boolean>>(() => Promise.resolve(true));
  decide.current = (by) => {
    joined.current.add(by); // recorded before it shares the decision, whichever exit came first
    if (deciding.current) return deciding.current;
    const ask = () => new Promise<boolean>((resolve) => setLeaveQuestion(() => resolve));
    const run = (async () => {
      // Settling and saving are one transaction: what's typed but not applied goes in where it can, then the save is
      // awaited; anything typed meanwhile goes round again. The person is asked when an edit can't be applied or the
      // save fails. Nothing is left unasked when this answers "leave".
      for (;;) {
        if (agreed.current) return true;
        if (settle().length > 0) return ask();
        const s = saver.current;
        if (!s?.unsaved) return true; // settled just now, synchronously: nothing typed since
        if (!(await s.flush().then(() => true, () => false))) return ask();
      }
    })().then((leave) => {
      deciding.current = null;
      const exits = [...joined.current];
      joined.current = new Set();
      if (leave) {
        for (const exit of exits) holders.current.add(exit);
        agreed.current = true;
        setHeld(true);
      }
      return leave;
    });
    deciding.current = run;
    return run;
  };
  /** An exit that didn't happen gives up its own hold; the document is the person's again once none holds it. */
  function withdraw(exit: Exit) {
    holders.current.delete(exit);
    if (holders.current.size > 0) return;
    agreed.current = false;
    setHeld(false);
  }
  useEffect(
    () =>
      guardLeaving({
        unsaved,
        decide: () => decide.current("guard"),
        stayed: () => withdraw("guard"), // the sign-out it agreed to failed
      }),
    [],
  );
  // Only a navigation away from this editor is an exit: one that keeps it (a hash, a query) asks nothing and holds
  // nothing. A router exit agreed to that never completes (its destination sends the person back here) gives the
  // document back once the router settles here again; a sign-out's hold is released only by its own `stayed`.
  // "This editor" is its route and its params, never the path's spelling (a trailing slash, an encoding).
  const own = useMatch({ strict: false });
  const home = useRef({ routeId: own.routeId, params: own.params });
  const isHome = (routeId: string, params: Record<string, unknown>) =>
    routeId === home.current.routeId && Object.entries(home.current.params).every(([k, v]) => params[k] === v);
  const router = useRouter();
  useBlocker({
    shouldBlockFn: async ({ next }) => !isHome(next.routeId, next.params as Record<string, unknown>) && !(await decide.current("router")),
    enableBeforeUnload: unsaved,
  });
  useEffect(
    () =>
      router.subscribe("onResolved", () => {
        const at = router.state.matches.at(-1);
        if (!holders.current.has("router") || !at || !isHome(at.routeId, at.params)) return;
        withdraw("router");
      }),
    [router],
  );
  const answer = (leave: boolean) => {
    leaveQuestion?.(leave);
    setLeaveQuestion(null);
  };
  return { held, agreed: () => agreed.current, asked: leaveQuestion !== null, answer };
}
