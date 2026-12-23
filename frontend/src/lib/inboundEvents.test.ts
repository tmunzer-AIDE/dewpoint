// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import { size, statusChoices, usageWords } from "./inboundEvents";

it("writes a size as a person reads it", () => {
  expect([0, 512, 1024, 1536, 256 * 1024 * 1024, 1024 ** 3, 5 * 1024 ** 4].map(size)).toEqual(["0 B", "512 B", "1 KB", "1.5 KB", "256 MB", "1 GB", "5120 GB"]);
});

it("offers the dead status to admins only", () => {
  expect(statusChoices(false)).toEqual(["pending", "matched", "unmatched", "cancelled"]);
  expect(statusChoices(true)).toEqual(["pending", "matched", "unmatched", "cancelled", "dead"]);
});

it("says the usage against its maxima", () => {
  expect(
    usageWords({
      pending_events: 2, pending_bytes: 2048, retained_events: 1200, retained_bytes: 3 * 1024 * 1024,
      pending_events_max: 50_000, pending_bytes_max: 256 * 1024 * 1024, retained_events_max: 250_000, retained_bytes_max: 1024 ** 3,
    }),
  ).toEqual(["Waiting: 2 of 50,000 events, 2 KB of 256 MB.", "Kept: 1,200 of 250,000 events, 3 MB of 1 GB."]);
});  // prettier-ignore
