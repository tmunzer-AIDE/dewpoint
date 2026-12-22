// SPDX-License-Identifier: Apache-2.0
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState, type FormEvent } from "react";
import { Button } from "../components/Button";
import { Field } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { ApiError, client, ok } from "../lib/client";
import { useDocumentTitle } from "../lib/title";
import { needsReauth } from "../lib/reauth";
import { useSession } from "../lib/session";
import { authenticatePasskey, registerPasskey } from "../lib/webauthn";
import { RecoveryCodes, TotpSetup } from "./Enroll";

/** Prove a second factor again, then retry the action that asked for it. */
export function ReauthPrompt({ onDone, onCancel, why = "Confirm it's you before changing sign-in methods." }: {
  onDone: () => void; onCancel: () => void; why?: string;
}) {
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  async function viaTotp(e: FormEvent) {
    e.preventDefault();
    try {
      await ok(client.POST("/api/v1/auth/mfa/totp/reauth", { body: { code: code.trim() } }));
      onDone();
    } catch (err) {
      setError(err instanceof ApiError && err.code === "locked" ? "Too many attempts." : "That code didn't work.");
    }
  }
  async function viaPasskey() {
    try {
      await authenticatePasskey("stepup");
      onDone();
    } catch {
      setError("That passkey could not be verified.");
    }
  }
  return (
    <form onSubmit={(e) => void viaTotp(e)} aria-label="Confirm it's you"
      className="flex max-w-md flex-col gap-3 rounded-lg border border-line bg-surface p-5">
      <p className="text-body">{why}</p>
      <Field label="Authenticator code" inputMode="numeric" autoComplete="one-time-code" autoFocus value={code}
        onChange={(e) => setCode(e.target.value)} data-testid="reauth-code" />
      {error && <p role="alert" className="text-body text-danger">{error}</p>}
      <div className="flex gap-2">
        <Button variant="primary" type="submit">Confirm</Button>
        <Button type="button" onClick={() => void viaPasskey()}>Use passkey</Button>
        <Button type="button" onClick={onCancel}>Cancel</Button>
      </div>
    </form>
  );
}

export function SecurityPage() {
  useDocumentTitle("Security");
  const qc = useQueryClient();
  const session = useSession();
  const passkeys = useQuery({ queryKey: ["passkeys"], queryFn: () => ok(client.GET("/api/v1/auth/passkeys")) });
  const [pending, setPending] = useState<(() => Promise<void>) | null>(null);
  const [totpOpen, setTotpOpen] = useState(false);
  const [codes, setCodes] = useState<string[] | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [pw, setPw] = useState({ current: "", next: "" });
  const opener = useRef<HTMLElement | null>(null);

  /** Ask for a fresh second factor before `retry`, remembering what asked: the prompt hands focus back to it. */
  function askReauth(retry: () => Promise<void>) {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setPending(() => retry);
  }
  function closeReauth() {
    setPending(null);
    if (opener.current?.isConnected) opener.current.focus();
    opener.current = null;
  }

  /** Run a factor change; if the server wants fresh reauth, ask for it and retry once confirmed. */
  async function guarded(action: () => Promise<void>) {
    setMessage(null);
    try {
      await action();
    } catch (e) {
      if (needsReauth(e)) askReauth(action);
      else setMessage("That didn't work. Try again.");
    }
  }

  async function addPasskey() {
    const name = window.prompt("Name this passkey", "Passkey") ?? "Passkey";
    await registerPasskey(name);
    await qc.invalidateQueries({ queryKey: ["passkeys"] });
    await qc.invalidateQueries({ queryKey: ["session"] });
  }

  async function changePassword(e: FormEvent) {
    e.preventDefault();
    setMessage(null);
    try {
      await ok(client.POST("/api/v1/auth/password", { body: { current_password: pw.current, new_password: pw.next } }));
      setPw({ current: "", next: "" });
      setMessage("Password changed. Other sessions were signed out.");
    } catch (err) {
      setMessage(err instanceof ApiError && err.code === "password_policy" ? "That password is too weak." : "Password not changed.");
    }
  }

  return (
    <section className="flex max-w-3xl flex-col gap-8 p-6">
      <div>
        <h1 className="text-h1 font-semibold">Security</h1>
        <p className="mt-1 text-small text-muted">
          This session signed in with: {session.data?.auth_methods.join(", ") ?? "…"}
        </p>
      </div>
      {pending && (
        <ReauthPrompt
          onCancel={closeReauth}
          onDone={() => {
            const retry = pending;
            closeReauth();
            void guarded(retry);
          }}
        />
      )}
      {message && <p role="status" className="text-body">{message}</p>}

      <div className="flex flex-col gap-3">
        <h2 className="text-body-lg font-semibold">Passkeys</h2>
        {passkeys.isError && <LoadError what="Your passkeys" />}
        {passkeys.data && <ul className="divide-y divide-line rounded-lg border border-line bg-surface">
          {passkeys.data.map((p) => (
            <li key={p.id} className="flex justify-between p-3 text-body">
              <span>{p.name}</span>
              <span className="text-muted">added {new Date(p.created_at).toLocaleDateString()}</span>
            </li>
          ))}
          {passkeys.data.length === 0 && <li className="p-3 text-body text-muted">No passkeys yet.</li>}
        </ul>}
        <Button onClick={() => void guarded(addPasskey)} data-testid="passkey-add" className="self-start">Add a passkey</Button>
      </div>

      <div className="flex flex-col gap-3">
        <h2 className="text-body-lg font-semibold">Authenticator app</h2>
        {codes ? (
          <RecoveryCodes codes={codes} onDone={() => setCodes(null)} />
        ) : totpOpen ? (
          <TotpSetup
            onConfirmed={(list) => {
              setTotpOpen(false);
              setCodes(list);
            }}
            onReauth={askReauth}
            focusStart
          />
        ) : (
          <Button className="self-start" onClick={() => setTotpOpen(true)}>Set up or replace authenticator app</Button>
        )}
      </div>

      <form onSubmit={(e) => void changePassword(e)} className="flex max-w-md flex-col gap-4">
        <h2 className="text-body-lg font-semibold">Change password</h2>
        <Field label="Current password" type="password" autoComplete="current-password" required value={pw.current}
          onChange={(e) => setPw({ ...pw, current: e.target.value })} />
        <Field label="New password" type="password" autoComplete="new-password" required minLength={12} value={pw.next}
          onChange={(e) => setPw({ ...pw, next: e.target.value })} hint="At least 12 characters." />
        <Button variant="primary" type="submit" className="self-start">Change password</Button>
      </form>
    </section>
  );
}
