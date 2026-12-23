// SPDX-License-Identifier: Apache-2.0
// Settings → Audit log, Data retention and a webhook endpoint's events in the browser, as the tenant's owner, behind
// nginx, under the served CSP, with axe, light and dark. The endpoint is made through the API and never sent to
// (nothing leaves the stack, D24), so its event list is empty; the retention is raised by a day and put back.
import { expect, expectAccessible, test } from "./gate";
import { accessibleBothWays, api } from "./seed";

test.describe.configure({ mode: "serial" });

const NAME = `Events check ${Date.now().toString(36)}`;

test("the audit log shows what this test did, by action, with its details", async ({ page }) => {
  const seed = await api(page);
  const endpoint = await seed.endpoint(NAME);
  await page.goto(`/t/${seed.tenant}/settings/members`);
  await page.getByRole("navigation", { name: "Settings" }).getByRole("link", { name: "Audit log" }).click();
  await expect(page).toHaveURL(/\/settings\/audit$/);
  await expect(page.getByRole("heading", { name: "Audit log" })).toBeVisible();
  const table = page.getByRole("region", { name: "Audit log" });
  await expect(table.getByRole("row").nth(1)).toBeVisible();
  await accessibleBothWays(page, "settings: the audit log");
  // One action, by its exact name: the endpoint this test made is among its entries.
  await page.getByRole("combobox", { name: "Action" }).fill("webhook_endpoint.create");
  await page.getByRole("button", { name: "Filter" }).click();
  const row = table.getByRole("row").filter({ hasText: `webhook_endpoint ${endpoint.slice(0, 8)}…` });
  await expect(row).toBeVisible();
  await expect(row).toContainText("webhook_endpoint.create");
  await expect(row).toContainText("@"); // who: the signed-in admin's email
  await row.getByRole("button", { name: /^Entry \d+, details$/ }).click();
  await expect(table.getByText(endpoint, { exact: true }).first()).toBeVisible();
  await accessibleBothWays(page, "settings: an audit entry's details");
  await page.getByRole("button", { name: "Show all" }).click();
  await expect(page.getByRole("button", { name: "Show all" })).toHaveCount(0);
  // At 320 px the entries are a list, and the page doesn't scroll sideways.
  await page.setViewportSize({ width: 320, height: 720 });
  await expect(page.getByRole("list", { name: "Audit log" }).getByRole("listitem").first()).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth), "the audit log scrolls sideways at 320 px").toBeLessThanOrEqual(0);
  await expectAccessible(page, "settings: the audit log at 320 px");
});

test("the retention is raised at once, lowered only once confirmed, and put back", async ({ page }) => {
  const seed = await api(page);
  await page.goto(`/t/${seed.tenant}/settings/retention`);
  await expect(page.getByRole("heading", { name: "Data retention" })).toBeVisible();
  const field = page.getByRole("spinbutton", { name: "Days kept" });
  await expect(field).toBeVisible();
  const was = Number(await field.inputValue());
  expect(was).toBeGreaterThanOrEqual(1);
  const raised = was < 365 ? was + 1 : was - 1;
  await accessibleBothWays(page, "settings: data retention");
  try {
    // A day more (a day less first, if it stood at the most): saved at once, or once confirmed.
    await field.fill(String(raised));
    await page.getByRole("button", { name: "Save" }).click();
    if (raised < was) await page.getByRole("button", { name: /^Keep \d+ days?$/ }).click();
    await expect(page.getByText(`Saved: run data is kept for ${raised} ${raised === 1 ? "day" : "days"}.`)).toBeVisible();
    // Back to what it was. Lowering asks first, naming both values.
    await field.fill(String(was));
    await page.getByRole("button", { name: "Save" }).click();
    if (was < raised) {
      const ask = page.getByRole("dialog", { name: `Keep run data for ${was} ${was === 1 ? "day" : "days"} instead of ${raised}?` });
      await expect(ask).toBeVisible();
      await accessibleBothWays(page, "settings: lowering the retention asks first");
      await ask.getByRole("button", { name: /^Keep \d+ days?$/ }).click();
    }
    await expect(page.getByText(`Saved: run data is kept for ${was} ${was === 1 ? "day" : "days"}.`)).toBeVisible();
    await expect(field).toHaveValue(String(was));
  } finally {
    await seed.retention(was); // whatever happened above, the stack keeps its retention
  }
});

test("an endpoint's events open from its row: its name, the tenant's usage, the filter and the cancel of what waits", async ({ page }) => {
  const seed = await api(page);
  await page.goto(`/t/${seed.tenant}/settings/webhooks`);
  await page.getByRole("region", { name: "Webhook endpoints" }).getByRole("link", { name: `${NAME}, events` }).click();
  await expect(page).toHaveURL(/\/settings\/webhooks\/[0-9a-f-]{36}\/events$/);
  await expect(page.getByRole("heading", { name: `Events of ${NAME}` })).toBeVisible();
  await expect(page.getByText(/^Waiting: [\d,]+ of [\d,]+ events, /)).toBeVisible();
  await expect(page.getByText(/^Kept: [\d,]+ of [\d,]+ events, /)).toBeVisible();
  await expect(page.getByText("No event is kept for this endpoint.")).toBeVisible();
  await accessibleBothWays(page, "settings: an endpoint's events, none yet");
  // The owner is offered the dead status too.
  await page.getByRole("combobox", { name: "Status" }).selectOption("Dead");
  await expect(page.getByText("No dead event is kept for this endpoint.")).toBeVisible();
  await page.getByRole("button", { name: "Cancel all waiting…" }).click();
  const ask = page.getByRole("dialog", { name: `Cancel every event ${NAME} has waiting?` });
  await expect(ask).toBeVisible();
  await accessibleBothWays(page, "settings: cancelling what an endpoint has waiting asks first");
  await ask.getByRole("button", { name: "Cancel all waiting" }).click();
  await expect(page.getByText("No event was waiting: nothing was cancelled.")).toBeVisible();
  await page.getByRole("link", { name: "Back to Webhook endpoints" }).click();
  await expect(page.getByRole("heading", { name: "Webhook endpoints" })).toBeVisible();
});
