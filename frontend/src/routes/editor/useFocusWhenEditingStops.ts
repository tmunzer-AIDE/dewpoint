// SPDX-License-Identifier: Apache-2.0
// When editing stops (a conflict, an exit, a publication), what only editing offers stops with it. Focus held by what's
// gone (a dialog, a "+", Auto layout, Add step, a panel's buttons) goes to what's drawn: a panel's heading when it was
// in the panel, else the canvas item it was on, or, for a "+", its step.
import { useEffect, useRef, type FocusEvent, type RefObject } from "react";
import { START } from "../../lib/graph";
import type { CanvasNav } from "./editorKeys";
import { item } from "./items";

/** `onStopped` closes what only editing offers (an open dialog, placing) as editing stops, and says whether a dialog
 * was open. The editor's root takes `root` and `onFocus`. */
export function useFocusWhenEditingStops(canvas: CanvasNav, editable: boolean, onStopped: () => boolean): {
  root: RefObject<HTMLDivElement | null>;
  onFocus: (e: FocusEvent<HTMLDivElement>) => void;
} {  // prettier-ignore
  const { nav, focusId, focus } = canvas;
  const root = useRef<HTMLDivElement>(null);
  const lastFocus = useRef<{ inPanel: boolean } | null>(null);
  const wasEditable = useRef(editable);

  /** Where `id` falls back to when it isn't drawn (a "+" on a read-only canvas): the step it belongs to (an edge's or a
   * port's source, the step an entry "+" stands before), else the start card. */
  function nearestDrawn(id: string): string {
    if (nav.order.includes(id)) return id;
    const at = id.indexOf(":");
    const kind = id.slice(0, at);
    const node = kind === "edge" || kind === "port" ? id.slice(at + 1).split(":")[0] : kind === "entry" ? id.slice(at + 1) : null;
    const step = node ? item.node(node) : null;
    return step !== null && nav.order.includes(step) ? step : START;
  }

  useEffect(() => {
    if (wasEditable.current === editable) return;
    wasEditable.current = editable;
    if (editable) return;
    const dialog = onStopped();
    const back = nearestDrawn(focusId);
    if (dialog) return focus(back);
    requestAnimationFrame(() => {
      const active = document.activeElement;
      if (lastFocus.current === null || (active && active !== document.body && root.current?.contains(active))) return;
      const heading = lastFocus.current.inPanel ? root.current?.querySelector<HTMLElement>("aside h2[tabindex='-1']") : null;
      if (heading) heading.focus();
      else focus(back);
    });
  }, [editable]); // once, as editing stops: the state of the render it stopped in
  return { root, onFocus: (e) => (lastFocus.current = { inPanel: (e.target as HTMLElement).closest("aside") !== null }) };
}
