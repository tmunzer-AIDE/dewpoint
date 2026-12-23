// SPDX-License-Identifier: Apache-2.0
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate, useRouter, useSearch } from "@tanstack/react-router";
import * as returnTo from "./returnTo";

/** Route to the right screen for a session state returned by any sign-in step: the address sign-in came from is
 * carried from step to step, and opened once signed in. */
export function useAfterAuth(): (state: string) => Promise<void> {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const router = useRouter();
  const search = useSearch({ strict: false });
  return async (state: string) => {
    // No sign-in page reads the session, so it is fetched again here: the app would go by the answer from before.
    await qc.invalidateQueries({ queryKey: ["session"], refetchType: "all" });
    const back = returnTo.safe(search.return ?? null);
    if (state === "mfa_pending") await navigate({ to: "/mfa", search: returnTo.searchFor(back) });
    else if (state === "enroll_required") await navigate({ to: "/enroll", search: returnTo.searchFor(back) });
    // Through the history: a navigation would read the query's values as JSON and write them back changed.
    else if (back !== null) router.history.push(back);
    else await navigate({ to: "/tenants" });
  };
}
