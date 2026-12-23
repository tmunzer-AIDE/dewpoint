// SPDX-License-Identifier: Apache-2.0
// The canvas's bar for the editor's simulation (4d-1c; the simulation design §7.3; the Running and ResultCanvas
// boards). While it runs: that nothing is sent, and Cancel. Once ended: the hatched banner (nothing was sent, and what
// that doesn't prove; that flow timers weren't waited, when one wasn't), its status, revision and end, the panel, and
// "Hide the result". Hidden: one bar that brings it back; the simulation, its history, and one running are untouched. A
// result from before the person's edits says so in it (§7.7; the Stale board). A live step run (one step, run for
// real) takes the same bar, in live orange and its own words.
import { Button } from "../../../components/Button";
import { ModeChip } from "../../../components/RunChips";
import { ENDED, type Phase } from "../../../lib/simulations";
import { StatusChip } from "./chips";
import { clock, statusWord } from "./lifecycle";
import { LiveBanner, RanLive, SimBanner } from "./SimBanner";
import { STALE, staleWords, type Stale } from "./stale";

const BAR = "flex flex-wrap items-center gap-3 border-b border-line bg-surface-2 px-5 py-2.5 text-small";

export function ResultBar({ phase, revision, endedAt, notWaited, stale, target, live = false, reads = false, cancelFailed, hidden, onHide, onShow, onPanel, onCancel }: {
  phase: Phase; revision: number; endedAt: string | null; notWaited: boolean; stale: Stale | null;
  target: string | null; // a step test's step, by its key: it ran alone
  live?: boolean; // that one step ran for real: said in live orange, never as a simulation
  reads?: boolean; // and it only reads; else it may change something
  cancelFailed: boolean; // the last cancel didn't go through
  hidden: boolean;
  onHide: () => void; onShow: () => void; onPanel: () => void; onCancel: () => void;
}) {  // prettier-ignore
  const panel = live ? "Live step run" : "Simulation"; // the side panel, by what it shows
  const facts = (
    <>
      {stale && (
        <p className={STALE}>
          <strong>Before your edits:</strong> {staleWords(stale, false)}
        </p>
      )}
      <p className="flex flex-wrap items-center gap-2 text-ink">
        <StatusChip phase={phase} live={live} />
        <span className="grow text-muted">{`revision ${revision}${endedAt ? ` · ${clock(endedAt)}` : ""}`}</span>
        <Button size="sm" onClick={onPanel}>{panel}</Button>
        <Button size="sm" onClick={onHide}>Hide the result</Button>
      </p>
    </>
  );
  if (!ENDED.has(phase)) {
    const going = phase === "cancel_requested" ? "cancel requested" : phase;
    return (
      <div className={BAR}>
        {live ? (
          <span className="grow">
            <ModeChip mode="live" draft={false} /> {`Running ${target ?? "the step"} for real · ${going} · ${reads ? "it only reads" : "it may change the system it calls"}`}
          </span>
        ) : (
          <span className="grow text-sim">{`◌ Simulating · ${going} · nothing is sent`}</span>
        )}
        {cancelFailed && <span className="text-danger">Couldn&apos;t cancel it. Try again.</span>}
        {phase !== "cancel_requested" && <Button size="sm" onClick={onCancel}>Cancel</Button>}
      </div>
    );
  }
  // Nothing ran (the dispatcher gave it up, or it was refused): no result to show or hide, never "Simulated."
  if (phase === "dead" || phase === "refused") {
    return (
      <div className={BAR}>
        <span className="grow">{`${statusWord(phase, live)} · nothing ran · revision ${revision}`}</span>
        <Button size="sm" onClick={onPanel}>{panel}</Button>
      </div>
    );
  }
  if (hidden) {
    return (
      <div className={BAR}>
        <span className="grow">{`${live ? "Live step result" : "Simulation result"} hidden · ${statusWord(phase, live)} · revision ${revision}`}</span>
        <Button size="sm" onClick={onShow}>Show the result</Button>
      </div>
    );
  }
  if (live) {
    return (
      <div className="border-b border-line bg-surface px-5 py-2.5">
        <LiveBanner role="status">
          <RanLive stepKey={target ?? "the step"} reads={reads} />
          {facts}
        </LiveBanner>
      </div>
    );
  }
  return (
    <div className="border-b border-line bg-surface px-5 py-2.5">
      <SimBanner role="status">
        {target ? (
          <p><strong>{`Step test: ${target}.`}</strong> Only this step ran. Nothing was sent.</p>
        ) : (
          <p><strong>Simulated.</strong> Nothing was sent. Results don&apos;t prove the live call will succeed.</p>
        )}
        {notWaited && <p>Flow delays and wait-until weren&apos;t waited; the simulation clock wasn&apos;t advanced.</p>}
        {facts}
      </SimBanner>
    </div>
  );
}
