// SPDX-License-Identifier: Apache-2.0
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { GraphNode, NodeType } from "../../../lib/workflows";
import { LiveStepDialog } from "./LiveStepDialog";

const CONN = "0b7c8c00-0000-4000-8000-000000000001";
const NODE = { id: "id-put", key: "set_site", type: "mist.set_site@1", config: { connection: CONN } } as unknown as GraphNode;
const TYPE = {
  ref: "mist.set_site@1", kind: "action", title: "Update site", side_effect: "idempotent",
  config_schema: { type: "object", properties: { connection: { type: "string", "x-dewpoint-connection": "mist" } } },
} as unknown as NodeType;  // prettier-ignore

type Props = Parameters<typeof LiveStepDialog>[0];
function props(over: Partial<Props> = {}): Props {
  return {
    open: true, node: NODE, type: TYPE, target: "Mist", writes: true, connectionName: "Acme Prod", unread: false,
    connections: [{ id: CONN, name: "Acme Prod", type: "mist", status: "ok", config: {} }] as unknown as Props["connections"], kinds: [],
    values: [
      { title: "site", pointer: "/trigger/site", value: "HQ", sensitive: false, absent: false },
      { title: "token", pointer: "/trigger/token", value: undefined, sensitive: true, absent: false },
    ],
    onConfirm: vi.fn(), onCancel: vi.fn(), ...over,
  };  // prettier-ignore
}
const box = () => screen.getByRole("textbox", { name: "Type the connection's name to confirm" });
const run = () => screen.getByRole("button", { name: "Run step" });

describe("the dialog of a step that may change something", () => {
  it("says what it will do and to what, and that it may not be undone", () => {
    render(<LiveStepDialog {...props()} />);
    const text = screen.getByRole("dialog", { name: "Run set_site against Mist" }).textContent ?? "";
    expect(text).toContain("This makes a real request that changes Mist. It may not be possible to undo.");
    expect(text).not.toContain("only reads");
    const facts = Object.fromEntries(screen.getAllByRole("term").map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]));
    expect(facts).toEqual({ Connection: "Acme Prod", Operation: "Update site", site: "HQ", token: "hidden" });
    expect(document.getElementById(box().getAttribute("aria-describedby")!)!.textContent).toBe("Connection name: Acme Prod");
  });

  it("confirms only on the connection's name, its case kept, spaces around it left out", async () => {
    const p = props();
    render(<LiveStepDialog {...p} />);
    expect(run()).toHaveProperty("disabled", true);
    for (const wrong of ["acme prod", "Acme", "Acme  Prod", "   "]) {
      await userEvent.clear(box());
      await userEvent.type(box(), `${wrong}{Enter}`);
      expect(run()).toHaveProperty("disabled", true);
    }
    expect(p.onConfirm).not.toHaveBeenCalled();
    await userEvent.clear(box());
    await userEvent.type(box(), " Acme Prod ");
    expect(run()).toHaveProperty("disabled", false);
    await userEvent.click(run());
    expect(p.onConfirm).toHaveBeenCalledExactlyOnceWith(" Acme Prod ");
  });

  it("is confirmed by Enter once the name matches, and forgets what was typed", async () => {
    const p = props();
    render(<LiveStepDialog {...p} />);
    await userEvent.type(box(), "Acme Prod{Enter}");
    expect(p.onConfirm).toHaveBeenCalledExactlyOnceWith("Acme Prod");
    expect(box()).toHaveProperty("value", "");
    await userEvent.type(box(), "Acme Prod");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(p.onCancel).toHaveBeenCalledTimes(1);
    expect(box()).toHaveProperty("value", "");
  });

  it("holds again when the name changes under what was typed, and never takes a blank name", async () => {
    const p = props();
    const { rerender } = render(<LiveStepDialog {...p} />);
    await userEvent.type(box(), "Acme Prod");
    rerender(<LiveStepDialog {...p} connectionName="Acme Paris" />);
    expect(run()).toHaveProperty("disabled", true);
    rerender(<LiveStepDialog {...p} connectionName="" />);
    await userEvent.clear(box());
    expect(run()).toHaveProperty("disabled", true);
  });
});

it("says why it can't be confirmed while the connection's name isn't known", () => {
  const hint = () => document.getElementById(box().getAttribute("aria-describedby")!)!.textContent;
  const { rerender } = render(<LiveStepDialog {...props({ connectionName: "", connections: [] })} />);
  expect(hint()).toBe("It can't be confirmed: its connection isn't in this tenant.");
  rerender(<LiveStepDialog {...props({ connectionName: "", connections: undefined })} />);
  expect(hint()).toBe("It can't be confirmed yet: the connection's name is being read.");
  rerender(<LiveStepDialog {...props({ connectionName: "", connections: undefined, unread: true })} />);
  expect(hint()).toBe("It can't be confirmed: the connection's name couldn't be read. Cancel, then try again.");
});

it("asks a step that only reads for nothing typed", async () => {
  const p = props({ writes: false });
  render(<LiveStepDialog {...p} />);
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.getByText("This makes a real request to Mist. It only reads: nothing is changed.")).toBeTruthy();
  await userEvent.click(run());
  expect(p.onConfirm).toHaveBeenCalledExactlyOnceWith(undefined);
});
