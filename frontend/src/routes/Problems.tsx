// SPDX-License-Identifier: Apache-2.0
// What the app shows in place of a screen it can't show: one that failed while it was drawn, and an address that
// names no screen. Each says what happened and offers a way on, where a blank page would say nothing.
import { Link } from "@tanstack/react-router";
import { Button } from "../components/Button";
import { useDocumentTitle } from "../lib/title";

/** A screen threw while it was drawn. Its error goes to the console, never onto the page. */
export function ScreenError({ error }: { error: unknown }) {
  useDocumentTitle("Something went wrong");
  console.error(error);
  return (
    <section role="alert" className="flex max-w-xl flex-col items-start gap-3 p-6">
      <h1 className="text-h1 font-semibold">This screen couldn&apos;t be shown</h1>
      <p className="text-body">
        Something failed while it was drawn. What you saved is safe. Reload the page; if it happens again, the
        browser&apos;s console has the details.
      </p>
      <Button variant="primary" onClick={() => window.location.reload()}>Reload</Button>
    </section>
  );
}

/** The address names no screen. */
export function NotFound() {
  useDocumentTitle("Page not found");
  return (
    <section className="flex max-w-xl flex-col items-start gap-3 p-6">
      <h1 className="text-h1 font-semibold">Page not found</h1>
      <p className="text-body">Nothing is at this address. It may have been mistyped, or what it named is gone.</p>
      <Link to="/" className="font-semibold text-accent-ink underline">Go to the start</Link>
    </section>
  );
}
