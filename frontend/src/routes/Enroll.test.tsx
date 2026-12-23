// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRouter } from "@tanstack/react-router";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { registerPasskey } from "../lib/webauthn";
import { routeTree } from "../router";

vi.mock("../lib/webauthn", () => ({ registerPasskey: vi.fn(), authenticatePasskey: vi.fn() }));

it("registers one passkey at a time, and can be tried again when it fails", async () => {
  let fail = () => {};
  vi.mocked(registerPasskey).mockImplementation(() => new Promise((_, reject) => (fail = () => reject(new Error("cancelled")))));
  const router = createRouter({ routeTree, history: createMemoryHistory({ initialEntries: ["/enroll"] }) });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  const passkey = await screen.findByRole<HTMLButtonElement>("button", { name: "Passkey (recommended)" });
  await userEvent.click(passkey);
  await userEvent.click(passkey);
  expect(registerPasskey).toHaveBeenCalledTimes(1);
  fail();
  expect((await screen.findByRole("alert")).textContent).toBe("Passkey setup was cancelled or failed.");
  expect(passkey.disabled).toBe(false);
});
