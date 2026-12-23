// SPDX-License-Identifier: Apache-2.0
// The editor's keys: the canvas's (the arrows walk, Shift with them nudges a step, A adds, C connects, Delete
// deletes), Escape while placing a step, and Ctrl or Cmd+Z, which keeps focus in the editor when what held it is
// undone away.
import type { KeyboardEvent } from "react";
import { START, findNode, portsOf } from "../../lib/graph";
import type { GraphDoc, NodeType } from "../../lib/workflows";
import { NAV_KEYS, navModel, pathTo, type NavKey } from "./canvasNav";
import { item } from "./items";
import type { useCanvasNav } from "./useCanvasNav";

export type CanvasNav = ReturnType<typeof useCanvasNav>;

/** What the keys do, each on the canvas item it names where it takes one. */
export interface KeyCommands {
  /** One step back in the draft's history, or forward: the document it made, or null when nothing moved. */
  travel: (forward: boolean) => GraphDoc | null;
  nudge: (nodeId: string, key: NavKey) => void;
  add: (itemId: string) => void;
  remove: (itemId: string) => void;
  connect: (itemId: string) => void;
  cancelPlacing: () => void;
  closePanel: () => void;
}

type Keys = (e: KeyboardEvent<HTMLDivElement>) => void;

/** `panel`: the step whose panel is open; `placing`: whether the next click on the canvas places a step. */
export function editorKeys({ canvas, editable, typeMap, panel, placing, commands }: {
  canvas: CanvasNav; editable: boolean; typeMap: Map<string, NodeType>; panel: string | null; placing: boolean; commands: KeyCommands;
}): { onEditorKey: Keys; onEditorKeyCapture: Keys; onCanvasKey: Keys } {  // prettier-ignore
  const { nav, shown, trail, focus, walk } = canvas;

  /** Escape stops placing first, before it closes a panel or a picker. */
  function onEditorKeyCapture(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key !== "Escape" || !placing) return;
    e.stopPropagation();
    e.preventDefault();
    commands.cancelPlacing();
  }

  function onCanvasKey(e: KeyboardEvent<HTMLDivElement>) {
    if (!(e.target as HTMLElement).dataset.item || e.altKey) return;
    // From the item focus is meant to be on: a key moves focus a frame later (the canvas draws it first), and a key
    // pressed before then (auto-repeat, a quick hand) starts where the last one left it, not where the browser's
    // focus still is.
    const id = shown;
    const plain = !e.ctrlKey && !e.metaKey;
    if (NAV_KEYS.includes(e.key) && plain) {
      e.preventDefault();
      if (e.shiftKey && editable && id.startsWith("node:")) return commands.nudge(id.slice(5), e.key as NavKey);
      return walk(e.key as NavKey);
    }
    if (!editable || !plain) return;
    if (e.key === "a" || e.key === "A") {
      e.preventDefault();
      commands.add(id);
    } else if (e.key === "Delete" || e.key === "Backspace") {
      e.preventDefault();
      commands.remove(id);
    } else if (e.key === "c" || e.key === "C") {
      e.preventDefault();
      commands.connect(id);
    }
  }

  /** Ctrl or Cmd+Z undoes, with Shift redoes. Not while typing, nor behind a dialog. Focus stays in the editor: on
   * the focused item while it survives, else on its nearest surviving item back along the path the keys would take to
   * it, else on the start card. */
  function onEditorKey(e: KeyboardEvent<HTMLDivElement>) {
    if (!(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== "z" || !editable) return;
    const t = e.target as HTMLElement;
    if (t.closest("input, textarea, select, dialog")) return;
    e.preventDefault();
    const after = commands.travel(e.shiftKey);
    if (after === null) return;
    const nextNav = navModel(after, (id) => {
      const n = findNode(after, id);
      return n ? portsOf(n, typeMap.get(n.type)) : [];
    }, editable);  // prettier-ignore
    const panelGone = panel !== null && !findNode(after, panel);
    if (panelGone) commands.closePanel();
    // What had focus: a canvas item; the open panel (left there while its step survives); or something else in the
    // editor (left where it is).
    const inPanel = panel !== null && !t.dataset.item && t.closest("aside") !== null;
    if (inPanel && !panelGone) {
      // Its control may not survive: an undo can rebuild a list or name an entry back, which draws that part afresh.
      // A frame later, a control gone gives focus to its panel's heading, never the page.
      const aside = t.closest("aside");
      requestAnimationFrame(() => {
        if (!t.isConnected && aside?.isConnected) aside.querySelector<HTMLElement>("h2[tabindex]")?.focus();
      });
      return;
    }
    const held = inPanel ? item.node(panel) : (t.dataset.item ?? null);
    if (held === null) return;
    // A surviving item keeps its element and its focus: asking again would steal it back a frame later from
    // wherever the person has since moved it.
    if (nextNav.order.includes(held)) return;
    const back = (trail && trail.at(-1) === held ? trail : pathTo(nav, held)).slice(0, -1).reverse();
    focus(back.find((id) => nextNav.order.includes(id)) ?? START);
  }

  return { onEditorKey, onEditorKeyCapture, onCanvasKey };
}
