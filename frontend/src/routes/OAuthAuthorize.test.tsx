// SPDX-License-Identifier: Apache-2.0
// The consent page at its own address, inside the app: what it shows, and what each answer sends.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRouter } from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { routeTree } from "../router";

const SESSION = {
  auth_methods: ["password", "totp"], csrf_token: "csrf-test", state: "active",
  user: { id: "u1", email: "ops@example.com", is_platform_admin: false },
};  // prettier-ignore
const REQUEST = {
  client_id: "https://claude.ai/oauth/client.json",
  redirect_uri: "http://localhost:4123/callback",
  response_type: "code",
  code_challenge: "challenge-for-tests",
  code_challenge_method: "S256",
  resource: "https://dewpoint.example/mcp",
  scope: "read draft run",
  state: "12345678901234567890", // digits a number can't hold
};
const ADDRESS = `/oauth/authorize?${new URLSearchParams(REQUEST).toString()}`;
const ACME = { id: "t1", name: "Acme", role: "editor", scopes: ["read", "draft", "run"] };
const LAB = { id: "t2", name: "Lab", role: "viewer", scopes: ["read"] };
const FACTS = {
  client: { name: "Claude Code", host: "claude.ai:8443" }, redirect_host: "agent.example", loopback: false,
  scopes: ["read", "draft", "run"], tenants: [ACME], second_factor: true,
};  // prettier-ignore
const BACK = "https://agent.example/callback?code=made-in-a-test";

type Answer = [body: unknown, status?: number];
let checked: Answer;
let decided: Answer[]; // each decision's answer in turn; the last one stays
let sent: { path: string; body: unknown }[];
/** Answers to hold back, by path, until the promise settles. */
let holding: Map<string, Promise<void>>;
const assign = vi.fn();

function hold(path: string): () => void {
  let release = () => {};
  holding.set(path, new Promise((resolve) => (release = resolve)));
  return release;
}
/** Long enough for whatever an answer sets off to have been sent. */
const settle = () => act(() => new Promise<void>((settled) => setTimeout(settled, 50)));

beforeEach(() => {
  checked = [FACTS];
  decided = [[{ redirect: BACK }]];
  sent = [];
  holding = new Map();
  assign.mockReset();
  vi.stubGlobal("location", { origin: window.location.origin, href: window.location.href, assign });
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const request = input as Request;
    const path = new URL(request.url).pathname;
    const answer = ([body, status = 200]: Answer) => new Response(JSON.stringify(body), { status });
    if (request.method === "POST") sent.push({ path, body: await request.json() });
    await holding.get(path);
    if (path === "/api/v1/auth/session") return answer([SESSION]);
    if (path === "/api/v1/tenants" || path === "/api/v1/auth/passkeys") return answer([[]]);
    if (path === "/api/v1/oauth/authorize/check") return answer(checked);
    if (path === "/api/v1/oauth/authorize") return answer(decided.length > 1 ? decided.shift()! : decided[0]!);
    if (path === "/api/v1/auth/mfa/totp/reauth") return answer([SESSION]);
    return answer([{ error: "unexpected" }, 500]);
  });
});
afterEach(() => vi.unstubAllGlobals());

function show(address = ADDRESS) {
  const router = createRouter({ routeTree, history: createMemoryHistory({ initialEntries: [address] }) });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const shown = () => screen.findByRole("heading", { level: 1, name: "Claude Code wants to use Dewpoint as you" });
const box = (name: string) => screen.getByRole<HTMLInputElement>("checkbox", { name });
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const decisions = () => sent.filter((r) => r.path === "/api/v1/oauth/authorize").map((r) => r.body);

it("says who asks, where the answer goes, and what it may do", async () => {
  show();
  await shown();
  expect(sent).toEqual([{ path: "/api/v1/oauth/authorize/check", body: REQUEST }]);
  expect(screen.getByText("Published by claude.ai:8443")).toBeTruthy();
  expect(screen.getByText("Answers to agent.example")).toBeTruthy();
  expect(screen.queryByText(/program on this computer/)).toBeNull();
  expect(screen.getByLabelText<HTMLSelectElement>("Tenant").value).toBe("t1");
  expect(screen.getByText("workflows, versions, runs and their steps, connections (never secrets)")).toBeTruthy();
  expect(screen.getByText("create workflows, save and validate drafts")).toBeTruthy();
  expect(screen.getByText("simulate a draft; start and cancel published workflows")).toBeTruthy();
  expect([box("Read").checked, box("Read").disabled]).toEqual([true, true]);
  expect([box("Draft").checked, box("Draft").disabled]).toEqual([true, false]);
  expect([box("Run").checked, box("Run").disabled]).toEqual([true, false]);
  expect(screen.getByText("It can't publish, change connections or triggers, or manage people.")).toBeTruthy();
  expect(assign).not.toHaveBeenCalled();
});

it("names a loopback address this computer, with a warning", async () => {
  checked = [{ ...FACTS, redirect_host: "localhost", loopback: true }];
  show();
  await shown();
  expect(screen.getByText("Answers to this computer (localhost)")).toBeTruthy();
  expect(screen.getByText("Any program on this computer could receive the answer.")).toBeTruthy();
});

it("shows a client's name as text only", async () => {
  checked = [{ ...FACTS, client: { name: "<img src=x>", host: "claude.ai" } }];
  show();
  expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("<img src=x> wants to use Dewpoint as you");
  expect(document.querySelector("img")).toBeNull();
});

it("shows only the scopes asked for", async () => {
  checked = [{ ...FACTS, scopes: ["read"] }];
  show();
  await shown();
  expect(screen.getAllByRole("checkbox")).toHaveLength(1);
});

it("sends Allow's tenant and scopes with the request unchanged, then goes where the answer says", async () => {
  show();
  await shown();
  await userEvent.click(box("Run"));
  await userEvent.click(button("Allow"));
  await waitFor(() => expect(assign.mock.calls).toEqual([[BACK]]));
  expect(decisions()).toEqual([{ ...REQUEST, decision: "allow", tenant_id: "t1", scopes: ["read", "draft"] }]);
  expect(button("Allow").disabled).toBe(true); // one answer
});

it("leaves out what the address leaves out", async () => {
  show("/oauth/authorize?client_id=https%3A%2F%2Fclaude.ai%2Fc&redirect_uri=http%3A%2F%2Flocalhost%2F&state=");
  await shown();
  expect(sent[0]!.body).toEqual({ client_id: "https://claude.ai/c", redirect_uri: "http://localhost/", state: "" });
});

it("sends a refusal on Cancel, then goes where the answer says", async () => {
  decided = [[{ redirect: "https://agent.example/callback?error=access_denied" }]];
  show();
  await shown();
  await userEvent.click(button("Cancel"));
  await waitFor(() => expect(assign.mock.calls).toEqual([["https://agent.example/callback?error=access_denied"]]));
  expect(decisions()).toEqual([{ ...REQUEST, decision: "deny", scopes: [] }]);
});

it("has the person choose among several tenants, each with the scopes their role can use", async () => {
  checked = [{ ...FACTS, tenants: [ACME, LAB] }];
  show();
  await shown();
  const picker = screen.getByLabelText<HTMLSelectElement>("Tenant");
  expect(picker.value).toBe("");
  expect(button("Allow").disabled).toBe(true);
  await userEvent.selectOptions(picker, "Lab");
  expect([box("Draft").checked, box("Draft").disabled]).toEqual([false, true]);
  expect(screen.getAllByText("Your role in Lab (viewer) can't do this.")).toHaveLength(2);
  await userEvent.click(button("Allow"));
  await waitFor(() => expect(assign).toHaveBeenCalled());
  expect(decisions()).toEqual([{ ...REQUEST, decision: "allow", tenant_id: "t2", scopes: ["read"] }]);
});

it("gives a scope back when a tenant whose role can use it is chosen", async () => {
  checked = [{ ...FACTS, tenants: [ACME, LAB] }];
  show();
  await shown();
  await userEvent.selectOptions(screen.getByLabelText("Tenant"), "Lab");
  await userEvent.selectOptions(screen.getByLabelText("Tenant"), "Acme");
  expect([box("Draft").checked, box("Draft").disabled]).toEqual([true, false]);
  expect(screen.queryByText(/can't do this/)).toBeNull();
});

it("offers no Allow to a person in no tenant", async () => {
  checked = [{ ...FACTS, tenants: [] }];
  show();
  await shown();
  expect(screen.getByText("You're not a member of any tenant yet.")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  expect(button("Cancel")).toBeTruthy();
});

it("never approves on its own: Allow has no focus, and Enter elsewhere sends nothing", async () => {
  show();
  await shown();
  expect(document.activeElement).toBe(document.body);
  await userEvent.keyboard("{Enter}");
  box("Draft").focus();
  await userEvent.keyboard("{Enter}");
  expect(decisions()).toEqual([]);
});

it("never follows a check's redirect by itself: it names the host, and goes there on a click", async () => {
  // Anyone can publish a client: a link with a bad parameter must not turn Dewpoint into an open redirector.
  const refused = "https://agent.example:8443/callback?error=invalid_scope";
  checked = [{ redirect: refused }];
  show();
  expect(await screen.findByText("This request can't be completed.")).toBeTruthy();
  await new Promise((settled) => setTimeout(settled, 50));
  expect(assign).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  const back = button("Return to agent.example:8443");
  expect(document.activeElement).not.toBe(back);
  await userEvent.click(back);
  expect(assign.mock.calls).toEqual([[refused]]);
});

it.each([
  [{ error: "invalid_client", reason: "unreachable" }, 400, /couldn't fetch the app's description/],
  [{ error: "invalid_client", reason: "id_mismatch" }, 400, /description isn't valid \(id_mismatch\)/],
  [{ error: "invalid_redirect_uri" }, 400, /address the app didn't list/],
  [{ error: "rate_limited" }, 429, "Too many attempts. Try again in a few minutes."],
  [{ error: "http_error" }, 500, /couldn't be loaded/],
])("says why a request is refused, with no button: %j", async (body, status, sentence) => {
  checked = [body, status];
  show();
  const alert = await screen.findByText(sentence);
  const page = within(alert.closest("section")!);
  expect(page.queryAllByRole("button")).toEqual([]);
  expect(assign).not.toHaveBeenCalled();
});

it("asks nothing of the API for an address without a client or a redirect URI", async () => {
  show("/oauth/authorize?client_id=https%3A%2F%2Fclaude.ai%2Fc");
  expect(await screen.findByText(/address is incomplete/)).toBeTruthy();
  expect(sent).toEqual([]);
});

it("takes the page's place when the decision itself finds the client refused", async () => {
  decided = [[{ error: "invalid_client", reason: "unreachable" }, 400]];
  show();
  await shown();
  await userEvent.click(button("Allow"));
  expect(await screen.findByText(/couldn't fetch the app's description/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

it("asks for the second factor again, then sends the same decision", async () => {
  decided = [[{ error: "reauth_required" }, 403], [{ redirect: BACK }]];
  show();
  await shown();
  await userEvent.click(box("Run"));
  await userEvent.click(button("Allow"));
  await screen.findByRole("form", { name: "Confirm it's you" });
  expect(box("Draft").disabled).toBe(true); // what was allowed is what is sent
  await userEvent.type(screen.getByLabelText("Authenticator code"), "123456");
  await userEvent.click(button("Confirm"));
  await waitFor(() => expect(assign.mock.calls).toEqual([[BACK]]));
  const decision = { ...REQUEST, decision: "allow", tenant_id: "t1", scopes: ["read", "draft"] };
  expect(decisions()).toEqual([decision, decision]);
});

it("sends nothing more when the second factor isn't given, and puts no focus on Allow", async () => {
  decided = [[{ error: "reauth_required" }, 403]];
  show();
  await shown();
  await userEvent.click(button("Allow"));
  const prompt = within(await screen.findByRole("form", { name: "Confirm it's you" }));
  await userEvent.click(prompt.getByRole("button", { name: "Cancel" }));
  expect(button("Allow").disabled).toBe(false);
  expect(document.activeElement).toBe(await shown());
  expect(decisions()).toHaveLength(1);
});

const NEEDS_FACTOR =
  "Connecting an app needs a second factor on your account (a passkey or an authenticator app). Add one under Account security, then come back.";

it("sends a person with no second factor to Account security", async () => {
  checked = [{ ...FACTS, second_factor: false }];
  show();
  await shown();
  const link = screen.getByRole("link", { name: "Account security" });
  expect(link.getAttribute("href")).toBe("/account/security");
  expect(link.closest("p")!.textContent).toBe(NEEDS_FACTOR);
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

it("says a second factor is needed, with no link, when only the decision finds none", async () => {
  decided = [[{ error: "second_factor_required" }, 403]];
  show();
  await shown();
  await userEvent.click(button("Allow"));
  expect(await screen.findByText(NEEDS_FACTOR)).toBeTruthy();
  expect(screen.queryByRole("link", { name: "Account security" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

it("asks for a passkey with the app's own prompt when the tenant requires one", async () => {
  decided = [[{ error: "step_up_required" }, 403]];
  show();
  await shown();
  await userEvent.click(button("Allow"));
  expect(await screen.findByText("This tenant requires a passkey. Confirm with your passkey to continue.")).toBeTruthy();
  expect(button("Use passkey")).toBeTruthy();
  expect(button("Allow").disabled).toBe(false);
  expect(assign).not.toHaveBeenCalled();
});

it("says a tenant left meanwhile can't be used, and never picks the one that remains", async () => {
  checked = [{ ...FACTS, tenants: [ACME, LAB] }];
  decided = [[{ error: "not_found" }, 404]];
  show();
  await shown();
  await userEvent.selectOptions(screen.getByLabelText("Tenant"), "Lab");
  checked = [FACTS];
  await userEvent.click(button("Allow"));
  expect((await screen.findByRole("alert")).textContent).toBe("That tenant is no longer available. Choose another one.");
  await waitFor(() => expect(screen.queryByRole("option", { name: "Lab" })).toBeNull());
  expect(screen.getByLabelText<HTMLSelectElement>("Tenant").value).toBe("");
  expect(button("Allow").disabled).toBe(true);
  decided = [[{ redirect: BACK }]];
  await userEvent.selectOptions(screen.getByLabelText("Tenant"), "Acme");
  expect(screen.queryByRole("alert")).toBeNull();
  await userEvent.click(button("Allow"));
  await waitFor(() => expect(assign).toHaveBeenCalled());
  expect(decisions().at(-1)).toMatchObject({ decision: "allow", tenant_id: "t1" });
});

it("says when a decision fails, and lets it be sent again", async () => {
  decided = [[{ error: "http_error" }, 500], [{ redirect: BACK }]];
  show();
  await shown();
  await userEvent.click(button("Allow"));
  expect((await screen.findByRole("alert")).textContent).toBe("That didn't work. Try again.");
  await userEvent.click(button("Allow"));
  await waitFor(() => expect(assign.mock.calls).toEqual([[BACK]]));
});

it("sends no decision when the prompt is cancelled while its code is being checked", async () => {
  decided = [[{ error: "reauth_required" }, 403], [{ redirect: BACK }]];
  const release = hold("/api/v1/auth/mfa/totp/reauth");
  show();
  await shown();
  await userEvent.click(button("Allow"));
  const prompt = within(await screen.findByRole("form", { name: "Confirm it's you" }));
  await userEvent.type(prompt.getByLabelText("Authenticator code"), "123456");
  await userEvent.click(prompt.getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(sent.at(-1)!.path).toBe("/api/v1/auth/mfa/totp/reauth"));
  await userEvent.click(prompt.getByRole("button", { name: "Cancel" }));
  release();
  await settle();
  expect(decisions()).toHaveLength(1); // the one that asked for the factor
  expect(assign).not.toHaveBeenCalled();
  expect(screen.queryByRole("form", { name: "Confirm it's you" })).toBeNull();
  expect([button("Allow").disabled, button("Cancel").disabled, box("Draft").disabled]).toEqual([false, false, false]);
});

it("sends no decision when the page is left while the prompt's code is being checked", async () => {
  decided = [[{ error: "reauth_required" }, 403], [{ redirect: BACK }]];
  const release = hold("/api/v1/auth/mfa/totp/reauth");
  const router = show();
  await shown();
  await userEvent.click(button("Allow"));
  await userEvent.type(await screen.findByLabelText("Authenticator code"), "123456");
  await userEvent.click(button("Confirm"));
  await act(() => router.navigate({ to: "/tenants" }));
  await screen.findByRole("heading", { level: 1, name: "Tenants" });
  release();
  await settle();
  expect(decisions()).toHaveLength(1);
  expect(assign).not.toHaveBeenCalled();
});

it("sends one decision, whatever is clicked while it is on its way", async () => {
  const release = hold("/api/v1/oauth/authorize");
  show();
  await shown();
  await userEvent.click(button("Allow"));
  await userEvent.click(button("Allow"));
  await userEvent.click(button("Cancel"));
  release();
  await waitFor(() => expect(assign.mock.calls).toEqual([[BACK]]));
  expect(decisions()).toHaveLength(1);
});

it("can be answered again when the browser brings the page back from its cache", async () => {
  show();
  await shown();
  await userEvent.click(button("Allow"));
  await waitFor(() => expect(assign).toHaveBeenCalled());
  const pageshow = (persisted: boolean) => fireEvent(window, Object.assign(new Event("pageshow"), { persisted }));
  pageshow(false);
  expect(button("Allow").disabled).toBe(true);
  pageshow(true);
  expect([button("Allow").disabled, button("Cancel").disabled]).toEqual([false, false]);
});
