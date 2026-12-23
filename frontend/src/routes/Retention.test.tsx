// SPDX-License-Identifier: Apache-2.0
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { fakeApi, json } from "./editor/drawer/harness";
import { RetentionPage } from "./Retention";

const BOUNDS = { min_days: 1, max_days: 365, default_days: 30 };
const tenant = (role: string) => () => json({ id: "t1", name: "Acme", slug: "acme", require_passkey: false, role });

/** The API as it keeps a retention: a PUT sets what the next GET reads, unless `put` answers otherwise. */
function api(role: string, days = 30, put?: () => Response) {
  let kept = days;
  const answers: Parameters<typeof fakeApi>[0] = {
    "GET /api/v1/t/t1": tenant(role),
    "GET /api/v1/t/t1/retention": () => json({ runs_days: kept, ...BOUNDS }),
  };
  const sent = fakeApi(answers);
  answers["PUT /api/v1/t/t1/retention"] = () => {
    if (put) return put();
    kept = (sent.at(-1)!.body as { runs_days: number }).runs_days;
    return json({ runs_days: kept });
  };
  return { sent, puts: () => sent.filter((r) => r.method === "PUT").map((r) => r.body) };
}

function show() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RetentionPage tenantId="t1" />
    </QueryClientProvider>,
  );
}
const field = () => screen.getByRole<HTMLInputElement>("spinbutton", { name: "Days kept" });
afterEach(() => vi.restoreAllMocks());

it("says how long run data is kept and what that means, with the API's bounds on the field", async () => {
  api("admin");
  show();
  expect((await screen.findByText(/Run data is kept for/)).textContent).toContain("Run data is kept for 30 days after it ends.");
  expect(screen.getByText(/A shorter period hides older data straight away, and the next sweep deletes it\./)).toBeTruthy();
  expect(field().value).toBe("30");
  expect([field().min, field().max]).toEqual(["1", "365"]);
  expect(screen.getByText("From 1 to 365 days. The default is 30.")).toBeTruthy();
  expect(document.title).toBe("Data retention · Dewpoint");
});

it("saves a longer period at once, and says so", async () => {
  const { puts } = api("owner");
  show();
  await userEvent.clear(await screen.findByRole("spinbutton", { name: "Days kept" }));
  await userEvent.type(field(), "90");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect((await screen.findByRole("status")).textContent).toBe("Saved: run data is kept for 90 days.");
  expect(puts()).toEqual([{ runs_days: 90 }]);
  expect(screen.queryByRole("dialog")).toBeNull();
  await vi.waitFor(() => expect(screen.getByText(/Run data is kept for/).textContent).toContain("90 days"));
  expect(field().value).toBe("90");
});

it("asks before a shorter period, naming the old and the new, and sends nothing when it's kept", async () => {
  const { puts } = api("admin");
  show();
  await userEvent.clear(await screen.findByRole("spinbutton", { name: "Days kept" }));
  await userEvent.type(field(), "7");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  const dialog = screen.getByRole("dialog", { name: "Keep run data for 7 days instead of 30?" });
  expect(dialog.textContent).toContain("ended more than 7 days ago are hidden at once and then deleted");
  expect(puts()).toEqual([]);
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(puts()).toEqual([]);
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await userEvent.click(screen.getByRole("button", { name: "Keep 7 days" }));
  expect((await screen.findByRole("status")).textContent).toBe("Saved: run data is kept for 7 days.");
  expect(puts()).toEqual([{ runs_days: 7 }]);
});

it("writes one day in the singular", async () => {
  api("admin", 2);
  show();
  await userEvent.clear(await screen.findByRole("spinbutton", { name: "Days kept" }));
  await userEvent.type(field(), "1");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByRole("dialog", { name: "Keep run data for 1 day instead of 2?" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Keep 1 day" })).toBeTruthy();
});

it("says a value the API refuses (422) at the field", async () => {
  const { puts } = api("admin", 30, () => json({ detail: [{ type: "less_than_equal", loc: ["body", "runs_days"] }] }, 422));
  show();
  await userEvent.clear(await screen.findByRole("spinbutton", { name: "Days kept" }));
  await userEvent.type(field(), "400");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(field().getAttribute("aria-invalid")).toBe("true"));
  expect(puts()).toEqual([{ runs_days: 400 }]);
  expect(screen.getByText("Enter a whole number of days from 1 to 365.").id).toBe(`${field().id}-err`);
  expect(field().getAttribute("aria-describedby")).toContain(`${field().id}-err`);
  expect(field().value).toBe("400");
  await userEvent.type(field(), "{Backspace}");
  expect(field().getAttribute("aria-invalid")).toBe("false");
});

it("refuses what isn't a whole number without asking the API, and sends nothing for the same value", async () => {
  const { puts } = api("admin");
  show();
  await userEvent.click(await screen.findByRole("button", { name: "Save" }));
  expect(field().getAttribute("aria-invalid")).toBe("false");
  await userEvent.clear(field());
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(field().getAttribute("aria-invalid")).toBe("true");
  await userEvent.type(field(), "1.5");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(field().getAttribute("aria-invalid")).toBe("true");
  expect(puts()).toEqual([]);
});

it("says so when the API refuses the role, or fails", async () => {
  let status = 403;
  api("admin", 30, () => json({ error: status === 403 ? "forbidden" : "internal" }, status));
  show();
  await userEvent.clear(await screen.findByRole("spinbutton", { name: "Days kept" }));
  await userEvent.type(field(), "60");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Only this tenant's admins and owners change its retention.");
  status = 500;
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(screen.getByRole("alert").textContent).toBe("The retention wasn't saved. Try again."));
});

it.each(["editor", "operator", "viewer"])("shows a %s the value, read only", async (role) => {
  api(role, 14);
  show();
  expect((await screen.findByText(/Run data is kept for/)).textContent).toContain("14 days");
  expect(await screen.findByText("Changing it needs the admin role.")).toBeTruthy();
  expect(screen.queryByRole("spinbutton")).toBeNull();
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
});

it("says so when the retention can't be loaded", async () => {
  fakeApi({ "GET /api/v1/t/t1": tenant("admin"), "GET /api/v1/t/t1/retention": () => json({ error: "internal" }, 500) });
  show();
  expect((await screen.findByRole("alert")).textContent).toContain("The retention couldn't be loaded");
  expect(screen.queryByRole("form")).toBeNull();
});
