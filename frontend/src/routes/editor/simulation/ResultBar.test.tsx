// SPDX-License-Identifier: Apache-2.0
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ResultBar } from "./ResultBar";

const props = (over: Partial<Parameters<typeof ResultBar>[0]> = {}) => ({
  phase: "succeeded" as const, revision: 14, endedAt: "2026-10-15T10:42:19Z", notWaited: false, hidden: false, stale: null, target: null, cancelFailed: false,
  onHide: vi.fn(), onShow: vi.fn(), onPanel: vi.fn(), onCancel: vi.fn(), ...over,
});  // prettier-ignore

describe("the canvas's bar for a simulation (§7.3; the ResultCanvas and Running boards)", () => {
  it("says while it runs that nothing is sent, and offers Cancel", async () => {
    const p = props({ phase: "running", endedAt: null });
    render(<ResultBar {...p} />);
    expect(screen.getByText("◌ Simulating · running · nothing is sent")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(p.onCancel).toHaveBeenCalled();
  });

  it("says once it ended that nothing was sent and what that doesn't prove, and when a timer wasn't waited", async () => {
    const p = props({ notWaited: true });
    render(<ResultBar {...p} />);
    expect(screen.getByRole("status").textContent).toContain("Simulated. Nothing was sent. Results don't prove the live call will succeed.");
    expect(screen.getByText("Flow delays and wait-until weren't waited; the simulation clock wasn't advanced.")).toBeTruthy();
    expect(screen.getByText(`revision 14 · ${new Date("2026-10-15T10:42:19Z").toLocaleTimeString("en-GB")}`)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Simulation" }));
    expect(p.onPanel).toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Hide the result" }));
    expect(p.onHide).toHaveBeenCalled();
  });

  it("says a result is from before the person's edits (§7.7; the Stale board)", () => {
    render(<ResultBar {...props({ stale: { kind: "revision", from: 14, to: 16 } })} />);
    const note = screen.getByText("Before your edits:").parentElement!;
    expect(note.textContent).toBe("Before your edits: this result is for revision 14; the draft is at revision 16.");
    expect(note.className).toMatch(/border-warn-line/);
  });

  it("says a step test ran the step alone (§7.3; the TestResult board)", () => {
    render(<ResultBar {...props({ target: "notify" })} />);
    expect(screen.getByText("Step test: notify.").parentElement?.textContent).toBe("Step test: notify. Only this step ran. Nothing was sent.");
    expect(screen.queryByText("Simulated.")).toBeNull();
  });

  it("says when a cancel didn't go through (the review's 3)", () => {
    render(<ResultBar {...props({ phase: "running", endedAt: null, cancelFailed: true })} />);
    expect(screen.getByText("Couldn't cancel it. Try again.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
  });

  it("says a simulation that couldn't start ran nothing, never that it was simulated (the review's 4)", async () => {
    const p = props({ phase: "dead" });
    render(<ResultBar {...p} />);
    expect(screen.getByText("Couldn't start · nothing ran · revision 14")).toBeTruthy();
    expect(screen.queryByText("Simulated.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Hide the result" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Simulation" }));
    expect(p.onPanel).toHaveBeenCalled();
  });

  it("once hidden, is one bar that brings the result back", async () => {
    const p = props({ hidden: true });
    render(<ResultBar {...p} />);
    expect(screen.getByText("Simulation result hidden · Succeeded · revision 14")).toBeTruthy();
    expect(screen.queryByText(/Nothing was sent/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show the result" }));
    expect(p.onShow).toHaveBeenCalled();
  });
});

describe("the canvas's bar for a live step run", () => {
  it("says while it runs that the step runs live and only reads", () => {
    render(<ResultBar {...props({ phase: "running", endedAt: null, target: "get_site", live: true, reads: true })} />);
    expect(screen.getByText("Running get_site for real · running · it only reads")).toBeTruthy();
    expect(screen.getByText("Live")).toBeTruthy();
    expect(screen.queryByText(/Simulating|nothing is sent/)).toBeNull();
  });

  it("labels its result live, never simulated, and opens its panel by its name", async () => {
    const p = props({ target: "get_site", live: true, reads: true });
    render(<ResultBar {...p} />);
    const bar = screen.getByRole("status");
    expect(bar.textContent).toContain("Live Live step run: get_site. This step ran for real, not from a fixture. It only reads: nothing was changed.");
    expect(bar.textContent).not.toMatch(/Simulated|Nothing was sent/);
    await userEvent.click(screen.getByRole("button", { name: "Live step run" }));
    expect(p.onPanel).toHaveBeenCalled();
  });

  it("never says one that may change something only reads", () => {
    render(<ResultBar {...props({ phase: "running", endedAt: null, target: "set_site", live: true })} />);
    expect(screen.getByText("Running set_site for real · running · it may change the system it calls")).toBeTruthy();
    render(<ResultBar {...props({ target: "set_site", live: true })} />);
    expect(screen.getByRole("status").textContent).toContain("It may have changed the system it called.");
    expect(screen.queryByText(/only reads/)).toBeNull();
  });

  it("says a hidden or refused one in its own words", () => {
    render(<ResultBar {...props({ target: "get_site", live: true, hidden: true })} />);
    expect(screen.getByText("Live step result hidden · Succeeded · revision 14")).toBeTruthy();
    render(<ResultBar {...props({ phase: "refused", target: "get_site", live: true })} />);
    expect(screen.getByText("Not run · nothing ran · revision 14")).toBeTruthy();
  });
});
