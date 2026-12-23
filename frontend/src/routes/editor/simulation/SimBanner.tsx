// SPDX-License-Identifier: Apache-2.0
// What a simulation is, said wherever one is started or shown (D2, D3; §7.1, §7.3): slate with the hatch, never live
// orange. The hatch sits only behind slate text (`text-sim`), which holds 4.5:1 over it.
import type { ReactNode } from "react";
import { ModeChip } from "../../../components/RunChips";

export function SimBanner({ children, role }: { children: ReactNode; role?: "status" }) {
  return (
    <div role={role} className="hatch-sim flex flex-col gap-1.5 rounded-lg border border-sim bg-sim-bg px-3 py-2 text-small text-sim">
      {children}
    </div>
  );
}

/** What a live step run is, wherever one is shown: live orange (D3), as a run's page says a request was sent. */
export function LiveBanner({ children, role }: { children: ReactNode; role?: "status" }) {
  return (
    <div role={role} className="flex flex-col gap-1.5 rounded-lg border border-live bg-live-bg px-3 py-2 text-small text-ink">
      {children}
    </div>
  );
}

/** A live step run's own words: it ran for real, and whether it only read (`reads`) or may have changed something. */
export function RanLive({ stepKey, reads }: { stepKey?: string; reads: boolean }) {
  return (
    <p>
      <ModeChip mode="live" draft={false} />{" "}
      {stepKey ? <strong>{`Live step run: ${stepKey}. `}</strong> : null}
      This step ran for real, not from a fixture. {reads ? "It only reads: nothing was changed." : "It may have changed the system it called."}
    </p>
  );
}
