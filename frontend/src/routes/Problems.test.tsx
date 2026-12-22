// SPDX-License-Identifier: Apache-2.0
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from "@tanstack/react-router";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { NotFound, ScreenError } from "./Problems";

function Broken(): never {
  throw new Error("secret detail: boom");
}

function show(path: string) {
  // The app's root, with the app's own two components (router.tsx), around a screen that throws.
  const root = createRootRoute({ component: Outlet, errorComponent: ScreenError, notFoundComponent: NotFound });
  const home = createRoute({ getParentRoute: () => root, path: "/", component: () => <p>home</p> });
  const broken = createRoute({ getParentRoute: () => root, path: "/broken", component: Broken });
  const router = createRouter({ routeTree: root.addChildren([home, broken]), history: createMemoryHistory({ initialEntries: [path] }) });
  render(<RouterProvider router={router} />);
  return router;
}

afterEach(() => vi.restoreAllMocks());

it("says a screen couldn't be shown when it throws, offers a reload, and keeps the error off the page", async () => {
  const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
  const reload = vi.fn();
  vi.stubGlobal("location", { ...window.location, reload });
  show("/broken");
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("This screen couldn't be shown");
  expect(document.body.textContent).not.toContain("boom");
  expect(logged.mock.calls.some((call) => call.some((part) => part instanceof Error && part.message.includes("boom")))).toBe(true);
  expect(document.title).toBe("Something went wrong · Dewpoint");
  await userEvent.click(screen.getByRole("button", { name: "Reload" }));
  expect(reload).toHaveBeenCalledOnce();
  vi.unstubAllGlobals();
});

it("says an unknown address names no page, with a way back to the start", async () => {
  const router = show("/no/such/page");
  expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("Page not found");
  expect(document.title).toBe("Page not found · Dewpoint");
  await userEvent.click(screen.getByRole("link", { name: "Go to the start" }));
  expect(await screen.findByText("home")).toBeTruthy();
  expect(router.state.location.pathname).toBe("/");
});
