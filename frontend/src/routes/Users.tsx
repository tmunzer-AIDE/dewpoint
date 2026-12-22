// SPDX-License-Identifier: Apache-2.0
// Settings → Users, for platform admins: every Dewpoint account, a new one, and a new password for a user who lost
// theirs. An account opens no tenant by itself: its role there is given under Members & roles.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState, type FormEvent } from "react";
import { Button } from "../components/Button";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Field } from "../components/Field";
import { LoadError } from "../components/LoadError";
import { Table, Td, Th } from "../components/Table";
import { ApiError, client, ok, type Schemas } from "../lib/client";
import { needsReauth } from "../lib/reauth";
import { useDocumentTitle } from "../lib/title";
import { ReauthPrompt } from "./Security";

type User = Schemas["UserOut"];

const VIOLATIONS: Record<string, string> = {
  min_length: "Use at least 12 characters.",
  contains_email: "Leave the email's name out of it.",
  common: "That one is too common.",
};

/** Why a password or an account was refused, in words. */
function refusal(e: unknown): string {
  if (!(e instanceof ApiError)) return "That didn't work. Try again.";
  if (e.code === "email_taken") return "An account with this email exists.";
  if (e.code === "password_policy") {
    const body = typeof e.body === "object" && e.body !== null ? (e.body as Record<string, unknown>) : {};
    const said = (Array.isArray(body.violations) ? body.violations : []).map((v) => VIOLATIONS[String(v)]).filter(Boolean);
    return said.length > 0 ? `The password was refused. ${said.join(" ")}` : "The password was refused.";
  }
  if (e.code === "own_password") return "Change your own password under Security, where your current one is asked for.";
  if (e.status === 403) return "Only a platform admin manages users.";
  return "Check the fields and try again.";
}

const PASSWORD_HINT = "At least 12 characters. Give it to them yourself: Dewpoint sends no email.";

export function UsersPage({ tenantId }: { tenantId: string }) {
  const qc = useQueryClient();
  const users = useQuery({ queryKey: ["users"], queryFn: () => ok(client.GET("/api/v1/admin/users")) });
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const [resetting, setResetting] = useState<User | null>(null);
  const [newPassword, setNewPassword] = useState("");
  const [resetError, setResetError] = useState<string | null>(null);
  // The user whose new password waits for the admin's second factor: asked for when it wasn't proven just now.
  const [proving, setProving] = useState<User | null>(null);
  useDocumentTitle("Users");

  const add = useMutation({
    mutationFn: () => ok(client.POST("/api/v1/admin/users", { body: { email, password } })),
    onMutate: () => { setError(null); setDone(null); },
    onSuccess: async (made) => {
      setEmail("");
      setPassword("");
      setDone(`${made.email} was added. Give them a role in this tenant under Members & roles.`);
      await qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (e) => setError(refusal(e)),
  });
  const reset = useMutation({
    mutationFn: (user: User) =>
      ok(client.POST("/api/v1/admin/users/{user_id}/password", { params: { path: { user_id: user.id } }, body: { password: newPassword } })),
    onMutate: () => { setResetError(null); setDone(null); },
    onSuccess: (_, user) => {
      setResetting(null);
      setNewPassword("");
      setDone(`${user.email} has a new password. Their sessions were ended.`);
    },
    onError: (e, user) => {
      if (!needsReauth(e)) return setResetError(refusal(e));
      setResetting(null); // the typed password is kept: it's sent again once the second factor is proven
      setProving(user);
    },
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    add.mutate();
  }
  function closeReset() {
    setResetting(null);
    setNewPassword("");
    setResetError(null);
  }

  return (
    <div className="flex flex-col gap-2.5">
      <div>
        <h2 className="text-body-lg font-semibold">Users</h2>
        <p className="mt-0.5 text-small text-muted">
          Everyone with a Dewpoint account. An account opens no tenant by itself: give it a role under{" "}
          <Link to="/t/$tenantId/settings/members" params={{ tenantId }} className="font-semibold underline">Members &amp; roles</Link>.
        </p>
      </div>
      {done && <p role="status" className="text-body">{done}</p>}
      {proving && (
        <ReauthPrompt why={`Confirm it's you before setting a new password for ${proving.email}.`}
          onDone={() => { const user = proving; setProving(null); reset.mutate(user); }}
          onCancel={() => { setProving(null); setNewPassword(""); }} />
      )}
      {users.isError ? <LoadError what="The users" /> : <Table label="Users" className="max-w-3xl">
        <thead>
          <tr><Th>Email</Th><Th>Account</Th><Th>Added</Th><Th><span className="sr-only">Actions</span></Th></tr>
        </thead>
        <tbody>
          {users.data?.map((u) => (
            <tr key={u.id}>
              <Td>{u.email}</Td>
              <Td>{u.is_platform_admin ? "Platform admin" : "User"}</Td>
              <Td className="whitespace-nowrap">{new Date(u.created_at).toLocaleDateString()}</Td>
              <Td className="text-right">
                <Button size="sm" aria-label={`Set password of ${u.email}`} onClick={() => { setResetError(null); setResetting(u); }}>
                  Set password
                </Button>
              </Td>
            </tr>
          ))}
        </tbody>
      </Table>}
      <form onSubmit={submit} aria-label="Add a user" className="flex max-w-3xl flex-col gap-3 rounded-lg border border-line bg-surface p-4">
        <div className="flex flex-wrap items-start gap-3">
          <div className="min-w-0 grow basis-56">
            <Field label="Email" type="email" required autoComplete="off" value={email} onChange={(e) => setEmail(e.target.value)} />
          </div>
          <div className="min-w-0 grow basis-56">
            <Field label="Password" type="password" required autoComplete="new-password" value={password} hint={PASSWORD_HINT}
              onChange={(e) => setPassword(e.target.value)} />
          </div>
        </div>
        {error && <p role="alert" className="text-body text-danger">{error}</p>}
        <div>
          <Button variant="primary" type="submit" disabled={add.isPending}>Add user</Button>
        </div>
      </form>
      <ConfirmDialog open={resetting !== null} tone="primary" title="Set a new password" confirmLabel="Set password"
        busy={reset.isPending} onConfirm={() => { if (resetting) reset.mutate(resetting); }} onCancel={closeReset}>
        <p className="mb-3">
          <span className="font-medium">{resetting?.email}</span> is signed out everywhere and signs in with the new
          password. Their second factor stays as it is.
        </p>
        <Field label="New password" type="password" autoComplete="new-password" value={newPassword} hint={PASSWORD_HINT}
          onChange={(e) => setNewPassword(e.target.value)} />
        {resetError && <p role="alert" className="mt-3 text-danger">{resetError}</p>}
      </ConfirmDialog>
    </div>
  );
}
