// SPDX-License-Identifier: Apache-2.0
// Settings → Connected apps: the apps a person has let use Dewpoint as them in this tenant, each ended with Disconnect.
// An admin or owner can ask for everyone's (member.manage), each with its person. An app's name and publishing host are
// its own claim: drawn as text, the name isolated.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Button } from "../components/Button";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { LoadError } from "../components/LoadError";
import { Switch } from "../components/Switch";
import { Table, Td, Th } from "../components/Table";
import { When } from "../components/When";
import { announce } from "../lib/announce";
import { SCOPES, appName, disconnect, grantsQuery, isolatedName, type Grant } from "../lib/oauth";
import { useDocumentTitle } from "../lib/title";
import { dateOf, whenFull } from "../lib/when";
import { canAdmin, tenantQuery } from "../lib/workflows";

const scopeNames = (scopes: string[]) =>
  scopes.map((s) => (Object.hasOwn(SCOPES, s) ? SCOPES[s as keyof typeof SCOPES].label : s)).join(", ");

/** A day with its year, the full date and time on hover: a grant lasts a year, so day and month alone would read as
 * today on the day it is made. */
function Day({ iso }: { iso: string }) {
  return <time dateTime={iso} title={whenFull(iso)}>{dateOf(iso)}</time>;
}

/** Tells apart two apps that call themselves the same. */
const disconnectLabel = (g: Grant) =>
  `Disconnect ${appName(g.client)} (${g.client_host}), connected ${dateOf(g.created_at)}${g.mine ? "" : ` by ${g.user_email}`}`;

export function ConnectedApps({ tenantId }: { tenantId: string }) {
  useDocumentTitle("Connected apps");
  const qc = useQueryClient();
  const tenant = useQuery(tenantQuery(tenantId));
  const manage = canAdmin(tenant.data?.role);
  const [everyone, setEveryone] = useState(false);
  const all = manage && everyone;
  const grants = useQuery(grantsQuery(tenantId, all));
  const [asked, setAsked] = useState<Grant | null>(null);
  const [failed, setFailed] = useState<Grant | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  // The row holding the focus leaves with its grant: the focus goes to the page's heading once the dialog has closed.
  const [ended, setEnded] = useState(0);
  useEffect(() => {
    if (ended) heading.current?.focus();
  }, [ended]);
  const address = `${window.location.origin}/mcp`;
  const copy = () =>
    navigator.clipboard.writeText(address).then(() => announce("Copied the address"), () => announce("The clipboard refused it: select the address to copy by hand"));

  const end = useMutation({
    mutationFn: (grant: Grant) => disconnect(tenantId, grant.id),
    onMutate: () => setFailed(null),
    onSuccess: (_, grant) => {
      qc.setQueriesData<Grant[]>({ queryKey: ["oauth-grants", tenantId] }, (kept) => kept?.filter((g) => g.id !== grant.id));
      setAsked(null);
      setEnded((n) => n + 1);
      announce("Disconnected");
      void qc.invalidateQueries({ queryKey: ["oauth-grants", tenantId] });
    },
    onError: (_, grant) => {
      setAsked(null);
      setFailed(grant);
    },
  });

  return (
    <div className="flex flex-col gap-3">
      <div className="max-w-2xl">
        <h2 ref={heading} tabIndex={-1} className="text-body-lg font-semibold">Connected apps</h2>
        <p className="mt-0.5 text-small text-muted">
          These apps are allowed to use Dewpoint as you. They can&apos;t publish workflows, change connections or manage
          people. An app unused for 30 days has to be connected again. To connect one, give the agent this address:
        </p>
        <p className="mt-2 flex flex-wrap items-center gap-2">
          <code className="font-mono text-small break-all">{address}</code>
          <Button size="sm" onClick={() => void copy()}>Copy address</Button>
        </p>
      </div>
      {manage && (
        <label className="flex items-center gap-2 text-body">
          <Switch label="Everyone's" checked={everyone} onCheckedChange={setEveryone} />
          Everyone&apos;s
        </label>
      )}
      {failed && (
        <p role="alert" className="text-body text-danger">
          <bdi>{failed.client}</bdi> wasn&apos;t disconnected. Try again.
        </p>
      )}
      {grants.isRefetchError && (
        <p role="alert" className="text-body text-danger">The connected apps couldn&apos;t be read again: this list may be out of date.</p>
      )}
      {grants.isLoadingError ? (
        <LoadError what="The connected apps" />
      ) : !grants.data ? (
        <p role="status" className="text-body text-muted">Reading the connected apps…</p>
      ) : grants.data.length === 0 ? (
        <p className="text-body text-muted">No app is connected.</p>
      ) : (
        <Table label="Connected apps">
          <thead>
            <tr>
              <Th>App</Th>
              {all && <Th>Person</Th>}
              <Th>Scopes</Th><Th>Connected</Th><Th>Last used</Th><Th>Expires at the latest</Th>
              <Th><span className="sr-only">Disconnect</span></Th>
            </tr>
          </thead>
          <tbody>
            {grants.data.map((g) => (
              <tr key={g.id}>
                <Td className="align-top">
                  <bdi className="break-words">{g.client}</bdi>
                  <span className="block text-small break-all text-muted">published by {g.client_host}</span>
                </Td>
                {all && <Td className="align-top break-all">{g.user_email ?? "—"}</Td>}
                <Td className="align-top text-small">{scopeNames(g.scopes)}</Td>
                <Td className="align-top text-small whitespace-nowrap"><Day iso={g.created_at} /></Td>
                <Td className="align-top text-small whitespace-nowrap">{g.last_used_at ? <When iso={g.last_used_at} /> : "Never"}</Td>
                <Td className="align-top text-small whitespace-nowrap"><Day iso={g.expires_at} /></Td>
                <Td className="text-right align-top">
                  <Button size="sm" aria-label={disconnectLabel(g)} onClick={() => setAsked(g)}>
                    Disconnect
                  </Button>
                </Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
      <ConfirmDialog
        open={asked !== null}
        title={asked ? `Disconnect ${isolatedName(asked.client)}?` : ""}
        confirmLabel="Disconnect"
        busy={end.isPending}
        onConfirm={() => { if (asked) end.mutate(asked); }}
        onCancel={() => setAsked(null)}
      >
        {asked &&
          `Published by ${asked.client_host}, connected ${dateOf(asked.created_at)}${asked.mine ? "" : ` by ${asked.user_email}`}. It will have to be approved again to reconnect.`}
      </ConfirmDialog>
    </div>
  );  // prettier-ignore
}
