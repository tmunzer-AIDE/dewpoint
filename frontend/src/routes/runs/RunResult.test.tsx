// SPDX-License-Identifier: Apache-2.0
import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { Values } from "./RunResult";

// The server puts "[redacted]" where a sensitive field's value was, in a step's input and output previews and in a
// run's input read back. The run page shows each as the marker "redacted", never as a value.
it("shows a preview's redacted values as redacted: a field's, one inside an object, one inside a list", () => {
  render(<Values value={{ token: "[redacted]", auth: { user: "nadia", password: "[redacted]" }, keys: ["[redacted]", "k2"] }} none="None." />);
  expect(screen.getAllByRole("term").map((k) => k.textContent)).toEqual(["token", "auth", "keys"]);
  expect(screen.getAllByRole("definition").map((v) => v.textContent)).toEqual([
    "redacted",
    '{ "user": "nadia", "password": "redacted" }',
    '["redacted", "k2"]',
  ]);
  expect(screen.getAllByText("redacted")).toHaveLength(3); // each its own marker, apart from the text around it
});
