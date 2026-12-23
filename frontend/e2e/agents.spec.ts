// SPDX-License-Identifier: Apache-2.0
// What an AI agent meets behind nginx, up to a consent: the challenge that sends it to sign in, the discovery documents,
// the token endpoint, and the pages a person sees. No consent is given here: the API reads an agent's description from
// public HTTPS addresses only, and nothing leaves the stack. The API's tests cover the exchange from Allow on.
import { expect, expectAccessible, test } from "./gate";
import { accessibleBothWays, api } from "./seed";

const SCOPES = ["read", "draft", "run"];

test("an agent without a token is told where to sign in", async ({ request, baseURL }) => {
  const { origin } = new URL(baseURL!);
  const answer = await request.post("/mcp", { data: { jsonrpc: "2.0", id: 1, method: "tools/list" } });
  expect(answer.status()).toBe(401);
  expect(answer.headers()["www-authenticate"]).toBe(
    `Bearer resource_metadata="${origin}/.well-known/oauth-protected-resource/mcp", scope="${SCOPES.join(" ")}"`,
  );
  expect((await request.get("/mcp")).status()).toBe(405); // the API's own answer: the app would send its page
});

test("the discovery documents describe this deployment", async ({ request, baseURL }) => {
  const { origin } = new URL(baseURL!);
  for (const path of ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"]) {
    const resource = await request.get(path);
    expect(resource.status(), path).toBe(200);
    expect(await resource.json(), path).toEqual({
      resource: `${origin}/mcp`,
      authorization_servers: [origin],
      scopes_supported: SCOPES,
      bearer_methods_supported: ["header"],
    });
  }
  const server = await request.get("/.well-known/oauth-authorization-server");
  expect(server.status()).toBe(200);
  const metadata = (await server.json()) as Record<string, unknown>;
  expect(metadata).toMatchObject({
    issuer: origin,
    authorization_endpoint: `${origin}/oauth/authorize`,
    token_endpoint: `${origin}/oauth/token`,
    response_types_supported: ["code"],
    grant_types_supported: ["authorization_code", "refresh_token"],
    code_challenge_methods_supported: ["S256"],
    token_endpoint_auth_methods_supported: ["none"],
    client_id_metadata_document_supported: true,
    scopes_supported: SCOPES,
  });
  expect(metadata).not.toHaveProperty("registration_endpoint");
});

test("the token endpoint refuses a code it never gave", async ({ request, baseURL }) => {
  const answer = await request.post("/oauth/token", {
    form: {
      grant_type: "authorization_code",
      code: "never-given",
      code_verifier: "never-given",
      client_id: "https://127.0.0.1/agent.json",
      redirect_uri: "http://localhost/callback",
      resource: `${new URL(baseURL!).origin}/mcp`,
    },
  });
  expect(answer.status()).toBe(400);
  expect(await answer.json()).toEqual({ error: "invalid_grant" });
});

test("the consent page allows nothing to an app whose description can't be fetched", async ({ page, baseURL }) => {
  const query = new URLSearchParams({
    response_type: "code",
    client_id: "https://127.0.0.1/agent.json", // refused by the egress guard before anything is sent
    redirect_uri: "http://localhost/callback",
    code_challenge: "A".repeat(43),
    code_challenge_method: "S256",
    resource: `${new URL(baseURL!).origin}/mcp`,
    state: "agents-spec",
  });
  await page.goto(`/oauth/authorize?${query.toString()}`);
  await expect(page.getByRole("heading", { name: "Connect an app" })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveText(
    "Dewpoint couldn't fetch the app's description from its publisher, so it can't tell who is asking.",
  );
  await expect(page.getByRole("button", { name: "Allow" })).toHaveCount(0);
  await expect(page).toHaveURL(/\/oauth\/authorize\?/); // sent nowhere
  await accessibleBothWays(page, "agents: a consent request refused");
});

test("Connected apps gives the address to connect to, and lists none", async ({ page, baseURL }) => {
  const seed = await api(page);
  await page.goto(`/t/${seed.tenant}/settings/members`);
  await page.getByRole("navigation", { name: "Settings" }).getByRole("link", { name: "Connected apps" }).click();
  await expect(page).toHaveURL(/\/settings\/apps$/);
  await expect(page.getByRole("heading", { name: "Connected apps" })).toBeVisible();
  await expect(page.getByText(`${new URL(baseURL!).origin}/mcp`, { exact: true })).toBeVisible();
  await expect(page.getByText("No app is connected.")).toBeVisible();
  await accessibleBothWays(page, "agents: connected apps, none yet");
  await page.setViewportSize({ width: 320, height: 720 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth), "connected apps scrolls sideways at 320 px").toBeLessThanOrEqual(0);
  await expectAccessible(page, "agents: connected apps at 320 px");
});
