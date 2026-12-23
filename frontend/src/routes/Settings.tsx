// SPDX-License-Identifier: Apache-2.0
// Settings, as in screen 1i: the tenant's name, then its tabs as links (each tab is its own page): Members & roles (4a)
// and Webhook endpoints (4c-3b), for a platform admin Users (every account, whichever tenant is open), for the
// tenant's admins and owners its Audit log, Data retention, and Connected apps.
import { useQuery } from "@tanstack/react-query";
import { Link, Outlet } from "@tanstack/react-router";
import { client, ok } from "../lib/client";
import { useSession } from "../lib/session";
import { canAdmin } from "../lib/workflows";

const TAB = "-mb-px border-b-2 px-3 py-2 text-body whitespace-nowrap";

export function SettingsLayout({ tenantId }: { tenantId: string }) {
  const tenant = useQuery({
    queryKey: ["tenant", tenantId],
    queryFn: () => ok(client.GET("/api/v1/t/{tenant_id}", { params: { path: { tenant_id: tenantId } } })),
  });
  const session = useSession();
  return (
    <section className="flex flex-col gap-3.5 p-6">
      <h1 className="text-h1 font-semibold">Settings{tenant.data ? ` · ${tenant.data.name}` : ""}</h1>
      <nav aria-label="Settings" className="flex gap-1 overflow-x-auto border-b border-line">
        <Link
          to="/t/$tenantId/settings/members"
          params={{ tenantId }}
          className={TAB}
          activeProps={{ className: "border-accent font-semibold text-ink" }}
          inactiveProps={{ className: "border-transparent text-muted hover:text-ink" }}
        >
          Members &amp; roles
        </Link>
        <Link
          to="/t/$tenantId/settings/webhooks"
          params={{ tenantId }}
          className={TAB}
          activeProps={{ className: "border-accent font-semibold text-ink" }}
          inactiveProps={{ className: "border-transparent text-muted hover:text-ink" }}
        >
          Webhook endpoints
        </Link>
        {session.data?.user.is_platform_admin && (
          <Link
            to="/t/$tenantId/settings/users"
            params={{ tenantId }}
            className={TAB}
            activeProps={{ className: "border-accent font-semibold text-ink" }}
            inactiveProps={{ className: "border-transparent text-muted hover:text-ink" }}
          >
            Users
          </Link>
        )}
        {canAdmin(tenant.data?.role) && (
          <Link
            to="/t/$tenantId/settings/audit"
            params={{ tenantId }}
            className={TAB}
            activeProps={{ className: "border-accent font-semibold text-ink" }}
            inactiveProps={{ className: "border-transparent text-muted hover:text-ink" }}
          >
            Audit log
          </Link>
        )}
        <Link
          to="/t/$tenantId/settings/retention"
          params={{ tenantId }}
          className={TAB}
          activeProps={{ className: "border-accent font-semibold text-ink" }}
          inactiveProps={{ className: "border-transparent text-muted hover:text-ink" }}
        >
          Data retention
        </Link>
        <Link
          to="/t/$tenantId/settings/apps"
          params={{ tenantId }}
          className={TAB}
          activeProps={{ className: "border-accent font-semibold text-ink" }}
          inactiveProps={{ className: "border-transparent text-muted hover:text-ink" }}
        >
          Connected apps
        </Link>
      </nav>
      <Outlet />
    </section>
  );
}
