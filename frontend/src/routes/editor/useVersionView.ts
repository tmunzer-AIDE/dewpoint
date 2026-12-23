// SPDX-License-Identifier: Apache-2.0
// A version on the canvas, read only, in the draft's place until "Back to the draft".
import { useRef, useState } from "react";
import { client, ok } from "../../lib/client";
import type { VersionDetail, VersionRow } from "../../lib/workflows";

export interface VersionView {
  /** The version shown, or null: the draft. */
  viewing: VersionDetail | null;
  /** Read `version` and show it. */
  view: (version: VersionRow) => Promise<void>;
  /** Back to the draft; a version still being read is dropped. */
  back: () => void;
}

export function useVersionView({ tenantId, workflowId, whenSettled, onShown, onFailed }: {
  tenantId: string;
  workflowId: string;
  /** `then`, once what's typed and not applied is in the draft, or the person has decided about it. */
  whenSettled: (action: string, then: () => void) => void;
  onShown: (version: VersionDetail) => void;
  onFailed: (version: VersionRow) => void;
}): VersionView {  // prettier-ignore
  const [viewing, setViewing] = useState<VersionDetail | null>(null);
  const viewAsked = useRef(0); // the newest version view asked for

  async function view(version: VersionRow) {
    const asked = ++viewAsked.current;
    try {
      const opened = await ok(
        client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}/versions/{version_id}", {
          params: { path: { tenant_id: tenantId, workflow_id: workflowId, version_id: version.id } },
        }),
      );
      if (asked !== viewAsked.current) return; // a newer view, or Back to the draft, came since
      // What was typed while the version was read is applied now, or asked about: a version view never carries the
      // draft's edits not applied, and never drops them unasked.
      whenSettled("view the version", () => {
        if (asked !== viewAsked.current) return; // Back to the draft, or a newer view, while the person decided
        setViewing(opened);
        onShown(opened);
      });
    } catch {
      if (asked === viewAsked.current) onFailed(version);
    }
  }

  function back() {
    viewAsked.current++;
    setViewing(null);
  }

  return { viewing, view, back };
}
