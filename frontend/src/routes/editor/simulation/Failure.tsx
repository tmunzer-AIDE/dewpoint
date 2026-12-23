// SPDX-License-Identifier: Apache-2.0
// A step of a draft run that failed: its code and message as the server wrote them, its attempts (its retries said
// when it used them all), and, simulated, that nothing was sent. A live step never claims that: its request may have
// left.
import { field } from "./results";

const attempts = (n: number, max: number | null) => (n === 1 ? "1 attempt." : n === max ? `${n} attempts, the configured retries.` : `${n} attempts.`);

/** `final`: a step's final attempt (the run API's step); `max`: its attempts, its own or its type's; `live`: it ran
 * for real. */
export function Failure({ final, max, live = false }: { final: unknown; max: number | null; live?: boolean }) {
  const error = field(final, "error");
  const code = field(error, "code");
  if (field(final, "status") !== "failed" || typeof code !== "string") return null;
  const message = field(error, "message");
  const attempt = field(final, "attempt");
  return (
    <p className="basis-full text-small text-muted">
      <span className="font-mono text-ink">{code}</span>
      {` ${typeof message === "string" ? message : ""} ${attempts(typeof attempt === "number" ? attempt : 1, max)}${live ? "" : " Nothing was sent."}`}
    </p>
  );
}
