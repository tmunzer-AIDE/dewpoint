// SPDX-License-Identifier: Apache-2.0
// Where focus lands when what held it goes: a panel's Close, or a confirmation whose button an action removed or
// disabled (WCAG 2.4.3). A native dialog returns focus to its opener only while that opener can take it, and a modal
// one keeps it from anything else until it closes: the editor places it, after.
import { useEffect, useRef, useState, type RefObject } from "react";

/** A toolbar button, or a panel's heading (falling back to the button that opens it). */
export type LandOn =
  | "problems" | "versions" | "publish" | "unapplied" | "simulate"
  | "problems-panel" | "versions-panel" | "unapplied-panel" | "triggers-panel" | "simulation-panel";  // prettier-ignore

export interface Landing {
  /** The toolbar's buttons focus can land on: the editor draws them with these. */
  buttons: Record<"problems" | "versions" | "publish" | "unapplied" | "simulate", RefObject<HTMLButtonElement | null>>;
  /** Focus goes to `on`, a frame from now, once what's drawn has settled. */
  land: (on: LandOn) => void;
}

export function useLanding(): Landing {
  const problemsButton = useRef<HTMLButtonElement>(null);
  const versionsButton = useRef<HTMLButtonElement>(null);
  const publishButton = useRef<HTMLButtonElement>(null);
  const unappliedButton = useRef<HTMLButtonElement>(null);
  const simulateButton = useRef<HTMLButtonElement>(null);
  const [landing, setLanding] = useState<{ on: LandOn; n: number } | null>(null);
  const land = (on: LandOn) => setLanding((l) => ({ on, n: (l?.n ?? 0) + 1 }));
  useEffect(() => {
    if (!landing) return;
    const frame = requestAnimationFrame(() => {
      const usable = (el: HTMLElement | null | undefined) => (el && !(el as HTMLButtonElement).disabled ? el : null);
      const target = {
        problems: () => usable(problemsButton.current),
        versions: () => usable(versionsButton.current),
        publish: () => usable(publishButton.current) ?? usable(versionsButton.current),
        "problems-panel": () => document.getElementById("problems-title") ?? usable(problemsButton.current),
        "versions-panel": () => document.getElementById("versions-title") ?? usable(versionsButton.current),
        unapplied: () => usable(unappliedButton.current),
        "unapplied-panel": () => document.getElementById("unapplied-title") ?? usable(unappliedButton.current),
        "triggers-panel": () => document.getElementById("triggers-title"),
        simulate: () => usable(simulateButton.current) ?? usable(versionsButton.current),
        "simulation-panel": () => document.getElementById("simulation-title") ?? usable(simulateButton.current),
      }[landing.on]();
      target?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [landing]);
  return {
    buttons: { problems: problemsButton, versions: versionsButton, publish: publishButton, unapplied: unappliedButton, simulate: simulateButton },
    land,
  };
}
