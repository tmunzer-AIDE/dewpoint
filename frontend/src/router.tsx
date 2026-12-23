// SPDX-License-Identifier: Apache-2.0
import { Navigate, Outlet, createRootRoute, createRoute, createRouter, useParams, useRouter } from "@tanstack/react-router";
import { useState } from "react";
import { Shell } from "./components/Shell";
import { unsavedWork } from "./lib/leaving";
import * as returnTo from "./lib/returnTo";
import { useSession } from "./lib/session";
import { useAfterAuth } from "./lib/useAfterAuth";
import { AuditLogPage } from "./routes/AuditLog";
import { ConnectedApps } from "./routes/ConnectedApps";
import { ConnectionsPage } from "./routes/Connections";
import { validateRunsSearch } from "./lib/runs";
import { LazyEditor } from "./routes/editor/LazyEditor";
import { EnrollPage } from "./routes/Enroll";
import { LoginPage } from "./routes/Login";
import { MembersPage } from "./routes/Members";
import { OAuthAuthorizePage } from "./routes/OAuthAuthorize";
import { NotFound, ScreenError } from "./routes/Problems";
import { UsersPage } from "./routes/Users";
import { MfaPage } from "./routes/Mfa";
import { LazyRunPage, LazyRunsPage } from "./routes/runs/LazyRuns";
import { RetentionPage } from "./routes/Retention";
import { SecurityPage } from "./routes/Security";
import { SettingsLayout } from "./routes/Settings";
import { TenantsPage } from "./routes/Tenants";
import { WebhookEndpointsPage } from "./routes/WebhookEndpoints";
import { WebhookEventsPage } from "./routes/WebhookEvents";
import { WorkflowsPage } from "./routes/Workflows";

declare module "@tanstack/react-router" {
  interface StaticDataRouteOption {
    /** The editor's 60 px icon rail at every width (outline §2): the canvas needs the room. */
    compactRail?: boolean;
  }
}

/** The address the browser is at, its query untouched: the router's own reads each value as JSON, and a `state` of digits
 * or of JSON would come back changed. */
function useAddress(): { pathname: string; search: string } {
  const { history } = useRouter();
  // Once: a navigation under way has already moved the history on while this screen is still shown.
  return useState(() => ({ pathname: history.location.pathname, search: history.location.search }))[0];
}

/** To a sign-in step, which keeps the consent page's address to come back to. */
function ToSignIn({ step }: { step: "/login" | "/mfa" | "/enroll" }) {
  const { pathname, search } = useAddress();
  return <Navigate to={step} search={returnTo.searchFor(pathname + search)} />;
}

/** Sends each session state to its screen; renders children only for fully signed-in sessions. */
function RequireActive() {
  const session = useSession();
  if (session.isPending) return <p className="p-6 text-body text-muted">Loading…</p>;
  // Work an editor couldn't save stays on screen when the session ends (4b ruling 22): never swapped for the sign-in
  // page under it. "Sign in again" is a router navigation, so the editor has its say first.
  if (!session.data) return unsavedWork() ? <Shell sessionEnded /> : <ToSignIn step="/login" />;
  if (session.data.state === "mfa_pending") return <ToSignIn step="/mfa" />;
  if (session.data.state === "enroll_required") return <ToSignIn step="/enroll" />;
  return <Shell />;
}

function Login() {
  const afterAuth = useAfterAuth();
  return <LoginPage navigateByState={afterAuth} />;
}

function OAuthAuthorize() {
  return <OAuthAuthorizePage query={useAddress().search} />;
}

// A tenant's screens are keyed by the tenant: switching tenants mounts them afresh, so nothing typed for one tenant (a
// connection's token, a member's email) can be sent to another, and an answer still on its way for the old tenant
// lands on a screen that is gone rather than on the new tenant's form. The router alone reuses a screen whose route
// stays the same and only its parameters change.

function TenantHome() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId" });
  return <Navigate to="/t/$tenantId/workflows" params={{ tenantId }} />;
}

function Workflows() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/workflows" });
  const search = workflowsRoute.useSearch();
  return <WorkflowsPage key={tenantId} tenantId={tenantId} startNew={search.new === true} />;
}

function Editor() {
  const { tenantId, workflowId } = useParams({ from: "/app/t/$tenantId/workflows/$workflowId" });
  const search = editorRoute.useSearch();
  return <LazyEditor key={`${tenantId}:${workflowId}`} tenantId={tenantId} workflowId={workflowId} openTriggers={search.triggers === true} />;
}

function Runs() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/runs" });
  const filters = runsRoute.useSearch();
  return <LazyRunsPage key={tenantId} tenantId={tenantId} filters={filters} />;
}

function Run() {
  const { tenantId, runId } = useParams({ from: "/app/t/$tenantId/runs/$runId" });
  return <LazyRunPage key={`${tenantId}:${runId}`} tenantId={tenantId} runId={runId} />;
}

function Connections() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/connections" });
  return <ConnectionsPage key={tenantId} tenantId={tenantId} />;
}

function Settings() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings" });
  return <SettingsLayout key={tenantId} tenantId={tenantId} />;
}

function SettingsIndex() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings" });
  return <Navigate to="/t/$tenantId/settings/members" params={{ tenantId }} />;
}

function Members() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings/members" });
  return <MembersPage key={tenantId} tenantId={tenantId} />;
}

function Users() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings/users" });
  return <UsersPage tenantId={tenantId} />;
}

function WebhookEndpoints() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings/webhooks" });
  return <WebhookEndpointsPage key={tenantId} tenantId={tenantId} />;
}

function WebhookEvents() {
  const { tenantId, endpointId } = useParams({ from: "/app/t/$tenantId/settings/webhooks/$endpointId/events" });
  return <WebhookEventsPage key={`${tenantId}:${endpointId}`} tenantId={tenantId} endpointId={endpointId} />;
}

function AuditLog() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings/audit" });
  return <AuditLogPage key={tenantId} tenantId={tenantId} />;
}

function Retention() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings/retention" });
  return <RetentionPage key={tenantId} tenantId={tenantId} />;
}

function Apps() {
  const { tenantId } = useParams({ from: "/app/t/$tenantId/settings/apps" });
  return <ConnectedApps key={tenantId} tenantId={tenantId} />;
}

// A screen that throws while it's drawn, and an address that names none, are said in the page's place: never a blank
// page. On the root, so every router made from these routes (the app's, a test's) has both.
const rootRoute = createRootRoute({ component: Outlet, errorComponent: ScreenError, notFoundComponent: NotFound });
const loginRoute = createRoute({ getParentRoute: () => rootRoute, path: "/login", component: Login, validateSearch: returnTo.validateSearch });
const mfaRoute = createRoute({ getParentRoute: () => rootRoute, path: "/mfa", component: MfaPage, validateSearch: returnTo.validateSearch });
const enrollRoute = createRoute({ getParentRoute: () => rootRoute, path: "/enroll", component: EnrollPage, validateSearch: returnTo.validateSearch });
const appRoute = createRoute({ getParentRoute: () => rootRoute, id: "app", component: RequireActive });
const indexRoute = createRoute({ getParentRoute: () => appRoute, path: "/", component: () => <Navigate to="/tenants" /> });
const tenantsRoute = createRoute({ getParentRoute: () => appRoute, path: "/tenants", component: TenantsPage });
const securityRoute = createRoute({ getParentRoute: () => appRoute, path: "/account/security", component: SecurityPage });
const oauthRoute = createRoute({ getParentRoute: () => appRoute, path: "/oauth/authorize", component: OAuthAuthorize });
const tenantHomeRoute = createRoute({ getParentRoute: () => appRoute, path: "/t/$tenantId", component: TenantHome });
const workflowsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/t/$tenantId/workflows",
  component: Workflows,
  validateSearch: (search: Record<string, unknown>): { new?: true } =>
    search.new === true || search.new === "true" ? { new: true } : {},
});
const editorRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/t/$tenantId/workflows/$workflowId",
  component: Editor,
  staticData: { compactRail: true },
  // A new workflow opens on its Triggers (4c-3b, 1b's "What starts it?").
  validateSearch: (search: Record<string, unknown>): { triggers?: true } =>
    search.triggers === true || search.triggers === "true" ? { triggers: true } : {},
});
// The Runs page keeps its filters in its address, so a link keeps them (the runs design §5.1); a run's page is laid out
// like the editor, beside the compact rail (the owner's answer 6).
const runsRoute = createRoute({ getParentRoute: () => appRoute, path: "/t/$tenantId/runs", component: Runs, validateSearch: validateRunsSearch });
const runRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/t/$tenantId/runs/$runId",
  component: Run,
  staticData: { compactRail: true },
});
const connectionsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/t/$tenantId/connections",
  component: Connections,
});

const settingsRoute = createRoute({ getParentRoute: () => appRoute, path: "/t/$tenantId/settings", component: Settings });
const settingsIndexRoute = createRoute({ getParentRoute: () => settingsRoute, path: "/", component: SettingsIndex });
const membersRoute = createRoute({ getParentRoute: () => settingsRoute, path: "members", component: Members });
const webhooksRoute = createRoute({ getParentRoute: () => settingsRoute, path: "webhooks", component: WebhookEndpoints });
const webhookEventsRoute = createRoute({ getParentRoute: () => settingsRoute, path: "webhooks/$endpointId/events", component: WebhookEvents });
const usersRoute = createRoute({ getParentRoute: () => settingsRoute, path: "users", component: Users });
const auditRoute = createRoute({ getParentRoute: () => settingsRoute, path: "audit", component: AuditLog });
const retentionRoute = createRoute({ getParentRoute: () => settingsRoute, path: "retention", component: Retention });
const appsRoute = createRoute({ getParentRoute: () => settingsRoute, path: "apps", component: Apps });

/** The app's routes; the router below serves them from the browser's history (tests serve them from memory). */
export const routeTree = rootRoute.addChildren([
  loginRoute,
  mfaRoute,
  enrollRoute,
  appRoute.addChildren([
    indexRoute,
    tenantsRoute,
    securityRoute,
    oauthRoute,
    tenantHomeRoute,
    workflowsRoute,
    editorRoute,
    runsRoute,
    runRoute,
    connectionsRoute,
    settingsRoute.addChildren([settingsIndexRoute, membersRoute, webhooksRoute, webhookEventsRoute, usersRoute, auditRoute, retentionRoute, appsRoute]),
  ]),
]);

export const router = createRouter({ routeTree });

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
