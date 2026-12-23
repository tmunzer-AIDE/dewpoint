// SPDX-License-Identifier: Apache-2.0
// Publishing the draft and making a version active: the confirmation each asks, the request, and, when no answer
// came, a read of what the server holds in place of an assumption.
import { useQueryClient } from "@tanstack/react-query";
import { useState, type RefObject } from "react";
import { announce } from "../../lib/announce";
import { ApiError, client, ok } from "../../lib/client";
import { ConflictError, type DraftSync } from "../../lib/draftSync";
import type { Diagnostic, VersionRow, WorkflowDetail } from "../../lib/workflows";
import type { Notice } from "./notice";
import type { PublishProblems } from "./ProblemsPanel";
import type { LandOn } from "./useLanding";

/** Whether a request's outcome is unknown: no answer reached the editor (the network), or a 5xx came in the API's
 * place or after its commit. Such an outcome is read back, never assumed. */
const uncertain = (e: unknown) => !(e instanceof ApiError) || e.status >= 500;

export type Confirm = { kind: "publish"; expected: number; elsewhere?: boolean } | { kind: "activate"; version: VersionRow };

export interface Publishing {
  /** A publication or an activation is running: nothing changes under it. */
  busy: "publishing" | "activating" | null;
  /** What the person is asked to confirm, or null. */
  confirm: Confirm | null;
  ask: (confirm: Confirm | null) => void;
  /** Publish the draft as the version after `expected`, its latest edits saved first. */
  publish: (expected: number) => Promise<void>;
  activate: (version: VersionRow) => Promise<void>;
}

export function usePublishing({ tenantId, workflowId, saver, notify, land, found, showProblems }: {
  tenantId: string;
  workflowId: string;
  saver: RefObject<DraftSync | null>;
  notify: (notice: Notice | null) => void;
  land: (on: LandOn) => void;
  /** What a publication found in the draft, or null once one went through. */
  found: (problems: PublishProblems | null) => void;
  showProblems: () => void;
}): Publishing {  // prettier-ignore
  const qc = useQueryClient();
  const [busy, setBusy] = useState<"publishing" | "activating" | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const path = { params: { path: { tenant_id: tenantId, workflow_id: workflowId } } };
  const readWorkflow = () => ok(client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}", path));
  const readVersions = () => ok(client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}/versions", path));

  /** The lists that show versions: refreshed after a change, their failure changing no outcome. */
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["workflows", tenantId] });
    void qc.invalidateQueries({ queryKey: ["start-form", tenantId, workflowId] }); // what a schedule's input is entered on
    return qc.invalidateQueries({ queryKey: ["versions", tenantId, workflowId] }).catch(() => undefined);
  };

  function publishedAs(number: number, revision: number) {
    saver.current?.published(revision, number);
    found(null);
    announce(`Published version ${number}`);
    return refresh();
  }

  async function publish(expected: number) {
    setBusy("publishing");
    notify(null);
    let revision: number;
    let hash: string | null; // the server's hash of the draft submitted: how a version is known to hold it
    let generation: number;
    try {
      revision = await saver.current!.flush();
      ({ savedHash: hash, savedGeneration: generation } = saver.current!.current);
    } catch (e) {
      setBusy(null);
      setConfirm(null);
      if (!(e instanceof ConflictError)) notify({ tone: "danger", text: "Not published: your latest edits aren't saved. Retry the save, then publish." });
      return; // a conflict has its own banner
    }
    let next: Confirm | null = null;
    let landOn: "publish" | "problems-panel" = "publish";
    try {
      const done = await ok(
        client.POST("/api/v1/t/{tenant_id}/workflows/{workflow_id}/publish", {
          params: { path: { tenant_id: tenantId, workflow_id: workflowId }, header: { "If-Match": String(revision) } },
          body: { expected_latest_version: expected },
        }),
      );
      await publishedAs(done.number, revision); // the dialog holds until Publish names the next number again
    } catch (e) {
      if (e instanceof ApiError && e.code === "version_changed") {
        // Someone (or an attempt whose answer was lost) published meanwhile: ask again, naming the new number.
        await qc.invalidateQueries({ queryKey: ["versions", tenantId, workflowId] });
        const latestNow = (e.body as { latest_version: number }).latest_version;
        next = { kind: "publish", expected: latestNow, elsewhere: true };
        announce(`Version ${latestNow} was published meanwhile. Confirm to publish version ${latestNow + 1}`);
      } else if (e instanceof ApiError && e.code === "draft_conflict") {
        saver.current?.conflict();
      } else if (e instanceof ApiError && e.code === "invalid") {
        const diagnostics = (e.body as { diagnostics: Diagnostic[] }).diagnostics;
        found({ revision, generation, diagnostics }); // the snapshot they were found in
        showProblems();
        landOn = "problems-panel";
        announce(`Not published: ${diagnostics.filter((d) => d.severity === "error").length} problems`);
      } else if (uncertain(e)) {
        await reconcilePublish(expected + 1, hash);
      } else {
        notify({ tone: "danger", text: "Not published: the server refused it. Try again." });
      }
    } finally {
      setBusy(null);
      setConfirm(next);
      if (next === null) land(landOn);
    }
  }

  /** A publish without an answer. Only a publish expecting the version before could have made version `number`, and
   * a version records its graph's hash: it holds this draft only if that hash is the one the server gave for the
   * draft submitted. The active version and the draft's comparison come from the read, never from the number hoped
   * for. */
  async function reconcilePublish(number: number, hash: string | null) {
    // Each read stands on its own: the workflow's says which version is active, the versions' what this publish did.
    const [listedRead, nowRead] = await Promise.allSettled([readVersions(), readWorkflow()]);
    if (nowRead.status === "fulfilled") saver.current?.compared(nowRead.value);
    else saver.current?.lostTrack();
    if (listedRead.status === "rejected") {
      notify({ tone: "danger", text: `It isn't known whether version ${number} was published: its answer was lost. Open Versions to see before publishing again.` });
    } else {
      const made = listedRead.value.find((v) => v.number === number);
      if (made && hash !== null && made.graph_hash === hash) {
        found(null);
        // A matching hash says the version holds the graph submitted, never which request made it.
        notify({ tone: "info", text: `Version ${number} holds the submitted graph. Your publish request's outcome wasn't received.` });
      } else if (made && hash !== null) {
        // Someone else's publication made version `number`: this one, expecting the one before, was refused.
        notify({ tone: "danger", text: `Version ${number} holds another draft: yours wasn't published. Open Versions before publishing again.` });
      } else if (made) {
        // No hash for the draft submitted (one that doesn't parse): nothing proves either way.
        notify({ tone: "danger", text: `Version ${number} exists, and it isn't known whether it holds your draft. Open Versions to see before publishing again.` });
      } else {
        notify({
          tone: "danger",
          text: `Version ${number} isn't published, as far as the server can tell now. If the first attempt is still finishing it may appear: open Versions before publishing again.`,
        });
      }
    }
    void refresh();
  }

  /** Made active: so it stays, whatever a read after it fails to say. The draft's comparison with it is the server's,
   * from `now` when a read already has it, else read here, and not claimed until then. */
  async function activatedAs(version: VersionRow, now?: WorkflowDetail) {
    saver.current?.activated(version.number);
    announce(`Version ${version.number} is active`);
    void refresh();
    try {
      saver.current?.compared(now ?? (await readWorkflow()));
    } catch {
      notify({ tone: "info", text: `Version ${version.number} is active. Whether your draft differs from it couldn't be checked: reload the page to see.` });
    }
  }

  async function activate(version: VersionRow) {
    setBusy("activating");
    notify(null);
    // No save may answer after the activation with the version it compared against before it: what's pending or in
    // flight settles first. A save that fails keeps its own state; the activation doesn't need it.
    await saver.current?.flush().catch(() => undefined);
    try {
      await ok(client.POST("/api/v1/t/{tenant_id}/workflows/{workflow_id}/activate", { ...path, body: { version_id: version.id } }));
      await activatedAs(version);
    } catch (e) {
      if (e instanceof ApiError && e.code === "not_activatable") {
        const first = (e.body as { diagnostics?: Diagnostic[] }).diagnostics?.[0]?.message;
        notify({ tone: "danger", text: `Version ${version.number} can't be made active${first ? `: ${first}` : "."}` });
      } else if (uncertain(e)) {
        await reconcileActivate(version);
      } else {
        notify({ tone: "danger", text: `Version ${version.number} wasn't made active: the server refused it.` });
      }
    } finally {
      setBusy(null);
      setConfirm(null);
      land("versions-panel"); // its Make active is gone: the version is active, or the panel held it while it ran
    }
  }

  async function reconcileActivate(version: VersionRow) {
    try {
      const now = await readWorkflow();
      if (now.active_version_id === version.id) return await activatedAs(version, now);
      saver.current?.compared(now);
      notify({ tone: "danger", text: `Version ${version.number} isn't active, as far as the server can tell now. Open Versions before trying again.` });
    } catch {
      saver.current?.lostTrack();
      notify({ tone: "danger", text: `It isn't known whether version ${version.number} was made active: its answer was lost. Open Versions to see.` });
    }
    void refresh();
  }

  return { busy, confirm, ask: setConfirm, publish, activate };
}
