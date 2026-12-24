// SPDX-License-Identifier: Apache-2.0
// Apps that act as a person: an agent's request to, as the consent page's address carries it, and the grants made.
import { queryOptions } from "@tanstack/react-query";
import { ApiError, client, ok, type Schemas } from "./client";

export type AuthorizeRequest = Schemas["AuthorizeIn"];
export type Decision = Pick<Schemas["DecisionIn"], "decision" | "tenant_id" | "scopes">;
export type Consent = Schemas["AuthorizeCheckOut"];
export type Scope = Consent["scopes"][number];

export const SCOPES: Record<Scope, { label: string; allows: string }> = {
  read: { label: "Read", allows: "workflows, versions, runs and their steps, connections (never secrets)" },
  draft: { label: "Draft", allows: "create workflows, save and validate drafts" },
  run: { label: "Run", allows: "simulate a draft; start and cancel published workflows" },
};

const OPTIONAL = ["response_type", "code_challenge", "code_challenge_method", "resource", "scope", "state"] as const;

/** The request in a query string, each value as it was sent and an absent one left out; null without a client or a
 * redirect URI, when there is nothing to check. */
export function requestIn(query: string): AuthorizeRequest | null {
  const params = new URLSearchParams(query);
  const client_id = params.get("client_id");
  const redirect_uri = params.get("redirect_uri");
  if (!client_id || !redirect_uri) return null;
  const request: AuthorizeRequest = { client_id, redirect_uri };
  for (const name of OPTIONAL) {
    const value = params.get(name);
    if (value !== null) request[name] = value;
  }
  return request;
}

export const checkRequest = (request: AuthorizeRequest) => ok(client.POST("/api/v1/oauth/authorize/check", { body: request }));

export const decide = (request: AuthorizeRequest, decision: Decision) =>
  ok(client.POST("/api/v1/oauth/authorize", { body: { ...request, ...decision } }));

// The apps a person has connected in a tenant (Settings → Connected apps). `all` asks for everyone's, which an admin or
// owner may.
export type Grant = Schemas["OAuthGrantOut"];

export const grantsQuery = (tenantId: string, all: boolean) =>
  queryOptions({
    queryKey: ["oauth-grants", tenantId, all],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}/oauth-grants", { params: { path: { tenant_id: tenantId }, query: { all } } })),
  });

/** Ends a grant. One that is already gone (404) counts as ended. */
export async function disconnect(tenantId: string, grantId: string): Promise<void> {
  try {
    await ok(client.DELETE("/api/v1/t/{tenant_id}/oauth-grants/{grant_id}", { params: { path: { tenant_id: tenantId, grant_id: grantId } } }));
  } catch (e) {
    if (!(e instanceof ApiError && e.status === 404)) throw e;
  }
}

// An app's name is its own claim: it may hold characters that reorder the text around it.
const DIRECTION_CONTROLS = /[\u202A-\u202E\u2066-\u2069]/g;

/** The name without them. */
export const appName = (name: string) => name.replace(DIRECTION_CONTROLS, "");

/** The name as put inside a plain string: isolated from the text around it (U+2068 … U+2069). Where it is its own
 * element, `<bdi>` does this. */
export const isolatedName = (name: string) => `\u2068${appName(name)}\u2069`;
