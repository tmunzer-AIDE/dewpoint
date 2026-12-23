// SPDX-License-Identifier: Apache-2.0
import QRCode from "qrcode";
import { useState, type FormEvent } from "react";
import { Button } from "../components/Button";
import { Field } from "../components/Field";
import { ApiError, client, ok } from "../lib/client";
import { useAfterAuth } from "../lib/useAfterAuth";
import { registerPasskey } from "../lib/webauthn";
import { useDocumentTitle } from "../lib/title";

/** Two-step TOTP setup: show the QR code and secret, then confirm a code. Reused by the security page. */
export function TotpSetup({
  onConfirmed,
  onReauth,
  focusStart = false,
}: {
  onConfirmed: (codes: string[], state: string) => void;
  /** Called with a retry when the server wants a fresh second factor first (active sessions only). */
  onReauth?: (retry: () => Promise<void>) => void;
  /** Take focus on the start button: for a caller whose own button gave way to this setup. */
  focusStart?: boolean;
}) {
  const [uri, setUri] = useState<string | null>(null);
  const [qr, setQr] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  const secret = uri ? (new URL(uri).searchParams.get("secret") ?? "") : "";

  async function start() {
    setError(null);
    try {
      const r = await ok(client.POST("/api/v1/auth/mfa/totp/enroll"));
      setUri(r.otpauth_uri);
      setQr(await QRCode.toDataURL(r.otpauth_uri, { margin: 1, width: 192 }));
    } catch (e) {
      if (onReauth && e instanceof ApiError && e.code === "reauth_required") onReauth(start);
      else setError("Couldn't start setup. Try again.");
    }
  }

  async function confirm(e?: FormEvent) {
    e?.preventDefault();
    setError(null);
    try {
      const r = await ok(client.POST("/api/v1/auth/mfa/totp/confirm", { body: { code: code.trim() } }));
      onConfirmed(r.recovery_codes, r.state);
    } catch (err) {
      if (onReauth && err instanceof ApiError && err.code === "reauth_required") onReauth(() => confirm());
      else setError("That code didn't work. Check the time on your device and try again.");
    }
  }

  if (!uri) {
    return (
      <Button onClick={() => void start()} autoFocus={focusStart} data-testid="totp-start">
        Authenticator app
      </Button>
    );
  }
  return (
    <form onSubmit={(e) => void confirm(e)} className="flex flex-col gap-4">
      {qr && <img src={qr} alt="QR code for your authenticator app" width={192} height={192} />}
      <p className="text-body text-muted">
        Or enter this key manually:{" "}
        <code className="font-mono text-ink" data-testid="totp-secret">{secret}</code>
      </p>
      {/* The start button gave way to this form: focus moves to its one field rather than to the page's body. */}
      <Field label="Code from the app" inputMode="numeric" autoComplete="one-time-code" required value={code} autoFocus
        onChange={(e) => setCode(e.target.value)} data-testid="totp-code" />
      {error && <p role="alert" className="text-body text-danger">{error}</p>}
      <Button variant="primary" type="submit" data-testid="totp-submit">Confirm</Button>
    </form>
  );
}

export function RecoveryCodes({ codes, busy = false, onDone }: { codes: string[]; busy?: boolean; onDone: () => void }) {
  const [ack, setAck] = useState(false);
  function download() {
    const url = URL.createObjectURL(new Blob([codes.join("\n") + "\n"], { type: "text/plain" }));
    const a = Object.assign(document.createElement("a"), { href: url, download: "dewpoint-recovery-codes.txt" });
    a.click();
    URL.revokeObjectURL(url);
  }
  return (
    <div className="flex flex-col gap-4">
      <h2 className="text-h3 font-semibold">Save your recovery codes</h2>
      <p className="text-body text-muted">Each code works once if you lose your authenticator. They won't be shown again.</p>
      <ul data-testid="recovery-codes" className="grid grid-cols-2 gap-2 rounded-lg border border-line bg-surface-2 p-4 font-mono text-body">
        {codes.map((c) => <li key={c}>{c}</li>)}
      </ul>
      <Button type="button" onClick={download}>Download .txt</Button>
      <label className="flex items-center gap-2 text-body">
        <input type="checkbox" className="h-4 w-4 accent-accent" checked={ack} onChange={(e) => setAck(e.target.checked)} data-testid="recovery-ack" />
        I saved these codes
      </label>
      <Button variant="primary" disabled={!ack || busy} onClick={onDone}>Continue</Button>
    </div>
  );
}

export function EnrollPage() {
  useDocumentTitle("Set up a second factor");
  const afterAuth = useAfterAuth();
  const [codes, setCodes] = useState<{ list: string[]; state: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function passkey() {
    setBusy(true);
    setError(null);
    try {
      await afterAuth((await registerPasskey("This device")).state);
    } catch {
      setError("Passkey setup was cancelled or failed.");
    } finally {
      setBusy(false);
    }
  }

  async function finish(state: string) {
    setBusy(true);
    try {
      await afterAuth(state);
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="grid min-h-screen place-items-center px-4">
      <div className="flex w-full max-w-md flex-col gap-6">
        {codes ? (
          <RecoveryCodes codes={codes.list} busy={busy} onDone={() => void finish(codes.state)} />
        ) : (
          <>
            <div>
              <h1 className="text-h1 font-semibold">Set up a second factor</h1>
              <p className="mt-1 text-small text-muted">Required for every account.</p>
            </div>
            <Button variant="primary" disabled={busy} onClick={() => void passkey()}>Passkey (recommended)</Button>
            <TotpSetup onConfirmed={(list, state) => setCodes({ list, state })} />
            {error && <p role="alert" className="text-body text-danger">{error}</p>}
          </>
        )}
      </div>
    </main>
  );
}
