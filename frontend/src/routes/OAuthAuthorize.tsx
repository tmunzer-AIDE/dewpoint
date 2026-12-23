// SPDX-License-Identifier: Apache-2.0
// The consent page: a signed-in person allows an AI agent to act as them in one tenant, or refuses. The page goes only
// to an address the API answered with, and only after a click.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "../components/Button";
import { Select } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { ApiError } from "../lib/client";
import { raiseStepUpRequired } from "../lib/events";
import { SCOPES, checkRequest, decide, requestIn, type AuthorizeRequest, type Consent, type Decision, type Scope } from "../lib/oauth";
import { needsReauth } from "../lib/reauth";
import { useDocumentTitle } from "../lib/title";
import { ReauthPrompt } from "./Security";

/** Why the API refuses the request outright, when it does: such a request is answered to no one. */
function refusalOf(e: unknown): string | null {
  if (!(e instanceof ApiError)) return null;
  if (e.code === "invalid_redirect_uri") return "This request asks for its answer at an address the app didn't list. Nothing was sent.";
  if (e.code === "rate_limited") return "Too many attempts. Try again in a few minutes.";
  if (e.code !== "invalid_client") return null;
  const reason = (e.body as { reason?: unknown } | null)?.reason;
  if (reason === "unreachable") return "Dewpoint couldn't fetch the app's description from its publisher, so it can't tell who is asking.";
  return `The app's published description isn't valid${typeof reason === "string" ? ` (${reason})` : ""}, so Dewpoint can't tell who is asking.`;
}

const sessionEnded = (e: unknown): boolean => e instanceof ApiError && e.status === 401;

/** `query`: the page's query string as the browser has it, never through the router, which reads values as JSON. */
export function OAuthAuthorizePage({ query }: { query: string }) {
  useDocumentTitle("Connect an app");
  const request = requestIn(query);
  return (
    <section className="flex max-w-2xl flex-col gap-5 p-6">
      {request ? <Checked request={request} /> : <Refused>This address is incomplete: it doesn&apos;t say which app is asking. Start again from the app.</Refused>}
    </section>
  );
}

function Refused({ children }: { children: ReactNode }) {
  return (
    <>
      <h1 className="text-h1 font-semibold">Connect an app</h1>
      <p role="alert" className="text-body">{children}</p>
    </>
  );
}

function Checked({ request }: { request: AuthorizeRequest }) {
  const qc = useQueryClient();
  // Checked once per visit: each check counts against a limit, and nothing of an earlier visit is shown.
  const check = useQuery({
    queryKey: ["oauth-check", request],
    queryFn: async () => {
      try {
        return await checkRequest(request);
      } catch (e) {
        if (sessionEnded(e)) await qc.invalidateQueries({ queryKey: ["session"] }); // to sign-in, and back
        throw e;
      }
    },
    gcTime: 0, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });  // prettier-ignore
  const [refused, setRefused] = useState<string | null>(null);
  const refusal = refused ?? (check.data ? null : refusalOf(check.error));
  if (refusal) return <Refused>{refusal}</Refused>;
  if (check.isPending) return <p className="text-body text-muted">Loading…</p>;
  if (!check.data) return <LoadError what="This request" />;
  if ("redirect" in check.data) return <Unusable redirect={check.data.redirect} />;
  return <ConsentForm request={request} facts={check.data} onRefused={setRefused} onTenantGone={() => void check.refetch()} />;
}

/** A request the app got wrong, whose error goes back to it on a click only: anyone can publish an app, so following
 * the address unasked would let a link to Dewpoint lead anywhere. */
function Unusable({ redirect }: { redirect: string }) {
  return (
    <>
      <Refused>This request can&apos;t be completed.</Refused>
      <button type="button" className="min-h-6 self-start text-left text-body break-all text-accent-ink underline"
        onClick={() => window.location.assign(redirect)}>
        Return to {new URL(redirect).host}
      </button>
    </>
  );
}

function ConsentForm({ request, facts, onRefused, onTenantGone }: {
  request: AuthorizeRequest; facts: Consent; onRefused: (why: string) => void; onTenantGone: () => void;
}) {  // prettier-ignore
  const qc = useQueryClient();
  // A lone tenant is chosen on arrival only: one that is left when another goes away is the person's to choose.
  const [picked, setPicked] = useState(facts.tenants.length === 1 ? facts.tenants[0]!.id : "");
  const [unticked, setUnticked] = useState<ReadonlySet<Scope>>(new Set());
  const [busy, setBusy] = useState(false); // still, once answered: the page is on its way out
  const [proving, setProving] = useState<Decision | null>(null); // the decision waiting for a second factor
  const [noFactor, setNoFactor] = useState(!facts.second_factor);
  const [error, setError] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  /** The decision a proven factor may still send: none once the prompt is cancelled or the page left, even when the
   * proof was already on its way. */
  const wanted = useRef<Decision | null>(null);
  useEffect(() => () => void (wanted.current = null), []);
  useEffect(() => {
    // Brought back by the browser as it was left, already answered: it can be answered again.
    const back = (e: PageTransitionEvent) => {
      if (e.persisted) setBusy(false);
    };
    window.addEventListener("pageshow", back);
    return () => window.removeEventListener("pageshow", back);
  }, []);

  const tenant = facts.tenants.find((t) => t.id === picked);
  const usable = (scope: Scope) => !tenant || tenant.scopes.includes(scope);
  const ticked = (scope: Scope) => usable(scope) && !unticked.has(scope);
  const fixed = busy || proving !== null;

  function toggle(scope: Scope) {
    const next = new Set(unticked);
    if (!next.delete(scope)) next.add(scope);
    setUnticked(next);
  }

  function prove(decision: Decision | null) {
    wanted.current = decision;
    setProving(decision);
  }

  async function send(decision: Decision) {
    setBusy(true);
    setError(null);
    try {
      const { redirect } = await decide(request, decision);
      window.location.assign(redirect);
      return;
    } catch (e) {
      const code = e instanceof ApiError ? e.code : "";
      const refusal = refusalOf(e);
      if (refusal) onRefused(refusal);
      else if (needsReauth(e)) prove(decision);
      else if (code === "second_factor_required") setNoFactor(true);
      else if (code === "step_up_required") raiseStepUpRequired(); // the app's frame says so, and takes the passkey
      else if (sessionEnded(e)) await qc.invalidateQueries({ queryKey: ["session"] }); // to sign-in, and back
      else if (e instanceof ApiError && e.status === 404) {
        setError("That tenant is no longer available. Choose another one.");
        setPicked("");
        onTenantGone();
      } else setError("That didn't work. Try again.");
    }
    setBusy(false);
  }

  return (
    <>
      <div className="flex flex-col gap-2">
        <h1 ref={heading} tabIndex={-1} className="text-h1 font-semibold break-words">
          <bdi>{facts.client.name}</bdi> wants to use Dewpoint as you
        </h1>
        <div className="flex flex-wrap gap-x-6 gap-y-1 text-body break-all">
          <p>{`Published by ${facts.client.host}`}</p>
          <p>{`Answers to ${facts.loopback ? `this computer (${facts.redirect_host})` : facts.redirect_host}`}</p>
        </div>
        {facts.loopback && (
          <p className="rounded-lg border border-warn-line bg-warn-bg px-3 py-2 text-small text-warn-ink">
            Any program on this computer could receive the answer.
          </p>
        )}
      </div>

      {facts.tenants.length === 0 ? (
        <p className="text-body">You&apos;re not a member of any tenant yet.</p>
      ) : (
        <div className="max-w-sm">
          <Select label="Tenant" value={tenant?.id ?? ""} disabled={fixed} onChange={(e) => { setPicked(e.target.value); setError(null); }}>
            {!tenant && <option value="" disabled>Choose a tenant</option>}
            {facts.tenants.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
          </Select>
        </div>
      )}

      <fieldset className="flex min-w-0 flex-col gap-3">
        <legend className="sr-only">What it may do</legend>
        {facts.scopes.map((scope) => (
          <ScopeBox key={scope} scope={scope} checked={ticked(scope)}
            disabled={fixed || scope === "read" || !usable(scope)}
            why={tenant && !usable(scope) ? `Your role in ${tenant.name} (${tenant.role}) can't do this.` : null}
            onChange={() => toggle(scope)} />
        ))}
      </fieldset>
      <p className="text-body">It can&apos;t publish, change connections or triggers, or manage people.</p>

      {noFactor && (
        <p role="alert" className="text-body">
          Connecting an app needs a second factor on your account (a passkey or an authenticator app). Add one under{" "}
          {facts.second_factor ? "Account security" : <Link to="/account/security" className="font-semibold underline">Account security</Link>}, then come back.
        </p>
      )}
      {error && <p role="alert" className="text-body text-danger">{error}</p>}

      {proving ? (
        <ReauthPrompt why="Confirm it's you before allowing this."
          onDone={() => {
            if (wanted.current !== proving) return;
            prove(null);
            void send(proving);
          }}
          onCancel={() => { prove(null); heading.current?.focus(); }} />
      ) : (
        <div className="flex justify-end gap-2">
          <Button disabled={busy} onClick={() => void send({ decision: "deny", scopes: [] })}>Cancel</Button>
          {!noFactor && facts.tenants.length > 0 && (
            <Button variant="primary" disabled={busy || !tenant}
              onClick={() => tenant && void send({ decision: "allow", tenant_id: tenant.id, scopes: facts.scopes.filter(ticked) })}>
              Allow
            </Button>
          )}
        </div>
      )}
    </>
  );
}

function ScopeBox({ scope, checked, disabled, why, onChange }: {
  scope: Scope; checked: boolean; disabled: boolean; why: string | null; onChange: () => void;
}) {  // prettier-ignore
  const id = useId();
  const { label, allows } = SCOPES[scope];
  return (
    <div className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-3 text-body">
      <label htmlFor={id} className="flex min-h-6 items-center gap-2 self-start font-semibold">
        <input id={id} type="checkbox" checked={checked} disabled={disabled} onChange={onChange}
          aria-describedby={why ? `${id}-allows ${id}-why` : `${id}-allows`} className="size-[16px] accent-accent" />
        {label}
      </label>
      <div className="flex min-w-0 flex-col justify-center">
        <p id={`${id}-allows`}>{allows}</p>
        {why && <p id={`${id}-why`} className="text-small break-words text-muted">{why}</p>}
      </div>
    </div>
  );
}
