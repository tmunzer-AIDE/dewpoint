// SPDX-License-Identifier: Apache-2.0
// Where sign-in goes back to. Only the consent page asks for it, and `safe` alone says which address may be kept: it is
// applied where the address is read and again where it is used, so nothing a link carries leads anywhere else.
const CONSENT = "/oauth/authorize?";

/** The address when it is the consent page's on this origin, with its query; null for anything else. */
export function safe(value: string | null): string | null {
  return value?.startsWith(CONSENT) ? value : null;
}

/** What /login, /mfa and /enroll carry in their own address. */
export interface ReturnSearch {
  return?: string;
}

export function searchFor(address: string | null): ReturnSearch {
  const kept = safe(address);
  return kept === null ? {} : { return: kept };
}

export function validateSearch(search: Record<string, unknown>): ReturnSearch {
  return searchFor(typeof search.return === "string" ? search.return : null);
}
