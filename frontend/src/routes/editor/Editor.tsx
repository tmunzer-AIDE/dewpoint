// SPDX-License-Identifier: Apache-2.0
// The editor: the draft, on a canvas, by pointer or keyboard alone, saved as it changes; its problems, publishing and
// versions, simulations, and Start a run… (the published version, never the draft). The component composes what the
// hooks beside it own (the history, the saving, leaving, the check, publishing, a version's view, the edits not
// applied) and draws it.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, LINK_BUTTON_MD } from "../../components/Button";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import { LoadError } from "../../components/LoadError";
import { announce } from "../../lib/announce";
import { ApiError, client, ok } from "../../lib/client";
import { csvOf } from "../../lib/csv";
import { downloadJson, fileName } from "../../lib/download";
import { ConflictError } from "../../lib/draftSync";
import {
  START, addAfter, asGraph, connect, deleteEdge, deleteNode, edgesOf, findNode, idKey, insertBeforeEntry, insertOnEdge,
  moveNodes, nodesOf, portOf, portsOf, sameId, type PortRef,
} from "../../lib/graph";  // prettier-ignore
import { CARD, layout } from "../../lib/layout";
import { canStart, startable } from "../../lib/runForm";
import { runId } from "../../lib/runStatus";
import { freeze } from "../../lib/simulations";
import { useDocumentTitle } from "../../lib/title";
import { schedulesQuery, startSummary, workflowBindingsQuery } from "../../lib/triggers";
import { STALE, TRIGGERS, isStale, unappliedFile, within, type Unapplied, type UnappliedKind } from "../../lib/unapplied";
import {
  canEdit, canPublish, nodeTypesQuery, notPortable, portableHint, tenantQuery, versionsQuery, workflowQuery, workflowsQuery,
  type GraphDoc, type GraphEdge, type GraphNode, type NodeType, type PortableProblem, type WorkflowDetail,
} from "../../lib/workflows";  // prettier-ignore
import { useLand } from "../runs/landing";
import { RunForm } from "../runs/RunForm";
import { Canvas } from "./Canvas";
import { type NavKey } from "./canvasNav";
import { checkLabel } from "./check";
import { ConnectDialog } from "./ConnectDialog";
import { READ_ONLY_ACTIONS } from "./drawer/context";
import { StepDrawer } from "./drawer/StepDrawer";
import { editorKeys } from "./editorKeys";
import { addsOf, item, type ItemAction } from "./items";
import type { Notice } from "./notice";
import { ProblemsPanel } from "./ProblemsPanel";
import { SaveState } from "./SaveState";
import { SimulateDialog } from "./simulation/SimulateDialog";
import { isLive, onlyReads } from "./simulation/lifecycle";
import { ResultBar } from "./simulation/ResultBar";
import { SimulationPanel } from "./simulation/SimulationPanel";
import { SimulationResult } from "./simulation/SimulationResult";
import { TestTab } from "./simulation/TestTab";
import { useResultOnCanvas } from "./simulation/useResultOnCanvas";
import { useSimulation } from "./simulation/useSimulation";
import { StepPicker, type PickMode } from "./StepPicker";
import { READ_ONLY, type PanelActions } from "./triggers/context";
import { PUBLISH_FOUND } from "./triggers/parts";
import { TriggersPanel } from "./triggers/TriggersPanel";
import { UnappliedPanel } from "./UnappliedPanel";
import { useCanvasNav } from "./useCanvasNav";
import { NO_DIAGNOSTICS, useDraftCheck } from "./useDraftCheck";
import { useDraftHistory } from "./useDraftHistory";
import { useDraftSync } from "./useDraftSync";
import { useFocusWhenEditingStops } from "./useFocusWhenEditingStops";
import { useLanding } from "./useLanding";
import { useLeaving } from "./useLeaving";
import { usePublishing } from "./usePublishing";
import { useUnappliedEdits } from "./useUnappliedEdits";
import { useVersionView } from "./useVersionView";
import { VersionsPanel } from "./VersionsPanel";
import { Toolbar } from "./Toolbar";

type Opened = { workflow: WorkflowDetail; types: NodeType[]; role: string | null };

/** The editor's right column: a step's panel, the problems, the versions, the edits not applied, or the
 * Triggers panel, at a place in it when "Go to it" sent it there. */
type Side =
  | { kind: "step"; node: string; field?: { pointer: string; kind?: UnappliedKind; n: number }; test?: { key: string; n: number } }
  | { kind: "problems" } | { kind: "versions" }
  | { kind: "unapplied" } | { kind: "triggers"; at?: { pointer: string; n: number } } | { kind: "simulation" } | null;  // prettier-ignore
const NO_STEPS: ReadonlySet<string> = new Set();

/** What the editor asks before doing: deleting a step or an edge, or a settings change that takes ports away, with the
 * document it makes and the unapplied edits it applies. */
type Asking =
  | { kind: "node"; id: string }
  | { kind: "edge"; edge: GraphEdge }
  | { kind: "ports"; next: GraphDoc; dropped: GraphEdge[]; release: string[] }
  // edits that can't be applied, before what needs the draft settled: an export, a publication, a version view
  | { kind: "unapplied"; action: string; left: Unapplied[]; then: () => void };

/** Which ports a change takes away, and where their edges led. */
function portsQuestion(dropped: GraphEdge[], keyOf: (id: string) => string): string {
  const ports = [...new Set(dropped.map(portOf))];
  const targets = [...new Set(dropped.map((e) => keyOf(e.to.node)))];
  const one = ports.length === 1;
  return `${one ? "The port" : "The ports"} ${ports.join(", ")} ${one ? "goes" : "go"} with this change, and ${
    dropped.length === 1 ? "its edge" : "their edges"} to ${targets.join(", ")} ${dropped.length === 1 ? "is" : "are"} deleted.`;
}


export function EditorPage({ tenantId, workflowId, openTriggers = false }: { tenantId: string; workflowId: string; openTriggers?: boolean }) {
  const qc = useQueryClient();
  // A draft cached from an earlier visit would conflict on the first edit: the editor waits for the read
  // made after this page mounted. Once open it owns its document and keeps what it opened with: a later read, a
  // failed refresh or a cleared cache neither replaces nor closes it.
  const workflow = useQuery({
    ...workflowQuery(tenantId, workflowId),
    refetchOnMount: "always",
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const types = useQuery(nodeTypesQuery);
  const tenant = useQuery(tenantQuery(tenantId));
  const [opened, setOpened] = useState<Opened | null>(null);
  const [loads, setLoads] = useState(0);
  useEffect(() => {
    if (opened !== null || !workflow.isFetchedAfterMount || !workflow.isSuccess || !types.data || !tenant.data) return;
    setOpened({ workflow: workflow.data, types: types.data, role: tenant.data.role ?? null });
  }, [opened, workflow.isFetchedAfterMount, workflow.isSuccess, workflow.data, types.data, tenant.data]);
  useDocumentTitle(opened?.workflow.name ?? "Workflow");

  /** After a conflict: the saved draft, read afresh, in a new editor. */
  const reload = async () => {
    await qc.invalidateQueries({ queryKey: ["workflow", tenantId, workflowId] });
    setOpened(null);
    setLoads((n) => n + 1);
  };

  if (opened === null) {
    if (workflow.isError) return <section className="p-6"><LoadError what="This workflow" /></section>;
    if (types.isError && !types.data) return <section className="p-6"><LoadError what="The step types" /></section>;
    if (tenant.isError && !tenant.data) return <section className="p-6"><LoadError what="This tenant" /></section>;
    return <p className="p-6 text-body text-muted">Loading…</p>;
  }
  const trouble = types.isError ? "The step types couldn't be refreshed: the editor keeps the ones it opened with." : null;
  return (
    <Editor
      key={loads}
      tenantId={tenantId}
      workflow={opened.workflow}
      types={types.data ?? opened.types}
      role={opened.role}
      trouble={trouble}
      openTriggers={openTriggers && loads === 0}
      onReload={() => void reload()}
    />
  );
}

function Editor({
  tenantId, workflow, types, role, trouble, openTriggers, onReload,
}: {
  tenantId: string; workflow: WorkflowDetail; types: NodeType[]; role: string | null; trouble: string | null;
  openTriggers: boolean; onReload: () => void;
}) {  // prettier-ignore
  const typeMap = useMemo(() => new Map(types.map((t) => [t.ref, t])), [types]);
  const typeOf = (n: GraphNode) => typeMap.get(n.type);
  const history = useDraftHistory(() => asGraph(workflow.draft));
  const { doc, draftNow } = history;
  const { sync, saver } = useDraftSync(tenantId, workflow, () => void check.validate());
  const [asking, setAsking] = useState<Asking | null>(null);
  const edits = useUnappliedEdits({ draftNow, typeOf, change, askPorts: (question) => setAsking({ kind: "ports", ...question }) });
  const { unapplied, pending, drop, settleAll } = edits;
  const leaving = useLeaving({ saver, pending: () => pending().size > 0, settle: settleAll });
  const { buttons, land } = useLanding();
  const check = useDraftCheck(tenantId, workflow.id, role, sync);
  const { checked, last, trusted, published, publishProblems, publishCurrent, problems, separate, conditional, count } = check;
  const [side, setSide] = useState<Side>(() => (openTriggers ? { kind: "triggers" } : null)); // the right column's one panel
  const [notice, setNotice] = useState<Notice | null>(null);
  const [placing, setPlacing] = useState<string | null>(null); // the step the next click on the canvas puts there
  const versionView = useVersionView({
    tenantId,
    workflowId: workflow.id,
    whenSettled,
    onShown: (opened) => {
      setSide(null);
      setPlacing(null);
      focus(START);
      announce(`Viewing version ${opened.number}, read only`);
    },
    onFailed: (version) => setNotice({ tone: "danger", text: `Version ${version.number} couldn't be opened. Try again.` }),
  });
  const { viewing } = versionView;
  const publishing = usePublishing({
    tenantId, workflowId: workflow.id, saver, notify: setNotice, land, found: check.found, showProblems: () => setSide({ kind: "problems" }),
  });  // prettier-ignore
  const { busy, confirm } = publishing;
  // Nothing changes under a version view, a publication, an activation or an exit.
  const editable = canEdit(role) && sync.status !== "conflict" && !leaving.held && viewing === null && busy === null;
  // Every change asks at the moment it would land, not only when its control opened: `editable` as last drawn, an exit
  // agreed to, and the saver's own state, which knows of a conflict before the screen does.
  const editing = useRef(editable);
  editing.current = editable;
  const mayEdit = () => editing.current && !leaving.agreed() && saver.current?.current.status !== "conflict";
  const shownDoc = viewing ? asGraph(viewing.graph) : doc;
  const downloadMine = () => downloadJson(fileName(workflow.name, ".draft.json"), doc);
  const [reloading, setReloading] = useState(false);
  const [picker, setPicker] = useState<PickMode | null>(null);
  // Steps by identity (`idKey`, `findNode`): an item names a step's canonical id, the document its authored one.
  const keyOf = (id: string) => (id === TRIGGERS ? "Triggers" : (findNode(doc, id)?.key ?? "a step"));

  const portMap = useMemo(
    () => new Map(nodesOf(shownDoc).map((n) => [idKey(n.id), portsOf(n, typeMap.get(n.type))])),
    [shownDoc, typeMap],
  );
  const portsByStep = useCallback((id: string) => portMap.get(idKey(id)) ?? [], [portMap]);
  const canvas = useCanvasNav(shownDoc, portsByStep, editable);
  const { nav, shown, focusRequest, focus, onFocusItem } = canvas;
  const [connecting, setConnecting] = useState<PortRef | null>(null);
  // A version's drawer shows the version, of which a rename's note isn't true.
  const noteFor = (id: string): string | null => {
    if (viewing) return null;
    const renamed = edits.renamed;
    return renamed !== null && renamed.doc === doc && sameId(renamed.node, id) ? renamed.text : null;
  };
  const jumps = useRef(0); // each "Go to" a field, so the same one twice still focuses it
  const panel = side?.kind === "step" ? side.node : null; // the step whose panel is open
  const versions = useQuery(versionsQuery(tenantId, workflow.id));
  const schedules = useQuery(schedulesQuery(tenantId, workflow.id));
  const bindings = useQuery(workflowBindingsQuery(tenantId, workflow.id));
  const summary = startSummary({
    csv: csvOf(shownDoc) !== null,
    schedules: schedules.data?.schedules.length ?? workflow.triggers.schedules,
    webhooks: bindings.data?.bindings.length ?? workflow.triggers.webhook_bindings,
  });
  // The newest version's number: what a publish expects. Unknown while the list loads or refreshes.
  const latest = versions.isSuccess && !versions.isFetching ? (versions.data[0]?.number ?? 0) : null; // newest first
  const publisher = canPublish(role) && sync.status !== "conflict";
  // Simulating the draft: editors and up, who hold workflow.edit and run.start; never on a version's view.
  const simulation = useSimulation(tenantId, workflow.id);
  const simulator = canEdit(role) && viewing === null;
  const [simulateAt, setSimulateAt] = useState<{ revision: number; doc: GraphDoc } | null>(null); // the input, asked
  // Starting the published version: where it can start, as the list says (read again after a publish), for the roles
  // that hold run.start; the form warns when the draft differs.
  const row = useQuery(workflowsQuery(tenantId)).data?.find((w) => w.id === workflow.id);
  const starter = canStart(role) && viewing === null && row !== undefined && startable(row);
  const [starting, setStarting] = useState(false);
  const landOnRun = useLand(tenantId);
  const [saving, setSaving] = useState(false); // the save Simulate waits for
  // Whether a live step run's step only reads, by the type it ran with (the draft's, until its steps are read).
  const ranStep = simulation.state?.request.target_step_id;
  const ranType = simulation.steps?.steps[0]?.type ?? (ranStep ? findNode(doc, ranStep)?.type : undefined);
  const ranReads = onlyReads(ranType === undefined ? undefined : typeMap.get(ranType));
  const result = useResultOnCanvas({ tenantId, workflowId: workflow.id, simulation, simulator, doc, typeMap, sync });
  const { attemptsOf, stale, ran, changes } = result;
  // A draft changed elsewhere refuses the simulation as it refuses a save: the editor stops, as on a save's 409.
  const conflicted = simulation.local.kind === "refused" && simulation.local.error.code === "draft_conflict" ? simulation.local : null;
  useEffect(() => {
    if (conflicted) saver.current?.conflict();
  }, [conflicted]);
  // As editing stops, an open dialog closes, and placing ends (a click on a read-only canvas places nothing) and says so.
  const { root, onFocus } = useFocusWhenEditingStops(canvas, editable, () => {
    const dialog = picker !== null || connecting !== null || asking !== null;
    setPicker(null);
    setConnecting(null);
    setAsking(null);
    if (placing !== null) {
      setPlacing(null);
      announce("Not placed: the draft can't be changed now");
    }
    return dialog;
  });
  const path = { params: { path: { tenant_id: tenantId, workflow_id: workflow.id } } };

  function backToDraft() {
    versionView.back();
    focus(START);
  }

  /** The saved draft as a file. Unsaved edits stop it: the file would miss them. Settling and saving are one
   * transaction, as leaving's are: what's typed while the save is awaited is applied too, or asked about, before the
   * file is asked for. */
  async function exportFile(savedOnly = false) {
    setNotice(null);
    while (!savedOnly) {
      const left = settleAll();
      if (left.length > 0) {
        setAsking({ kind: "unapplied", action: "export", left, then: () => void exportFile() });
        return;
      }
      const s = saver.current!;
      if (!s.unsaved) break; // settled just now, synchronously: nothing typed since
      try {
        await s.flush();
      } catch {
        setNotice({
          tone: "danger",
          text: "Not exported: your latest edits aren't saved, so the file would miss them.",
          action: { label: "Export the last saved draft", run: () => void exportFile(true) },
        });
        return;
      }
    }
    try {
      downloadJson(fileName(workflow.name, ".dewpoint.json"), await ok(client.GET("/api/v1/t/{tenant_id}/workflows/{workflow_id}/export", path)));
    } catch (e) {
      if (e instanceof ApiError && e.code === "not_portable") {
        const problems = (e.body as { problems: PortableProblem[] }).problems;
        const hint = portableHint(problems);
        setNotice({
          tone: "danger",
          text: `Not exported: ${notPortable(problems, keyOf)}, so it can't be exported as a portable file.${hint ? ` ${hint}` : ""}`,
          action: { label: "Download this draft as it is (not portable)", run: () => downloadJson(fileName(workflow.name, ".draft.json"), doc) },
        });
        return;
      }
      setNotice({ tone: "danger", text: "The workflow couldn't be exported. Try again." });
    }
  }

  /** One edit: recorded (edits sharing a field's mark are one undo step), saved, and said, unless `message` is null: a
   * field's edits aren't announced, its control says what it holds. Whether it landed. */
  function change(next: GraphDoc, message: string | null, then?: string, mark?: string): boolean {
    if (!mayEdit()) return false; // read only now: a conflict, an exit agreed to, a version view, a publication
    history.commit(next, mark);
    saver.current?.change(next);
    if (message !== null) announce(message);
    if (then) focus(then);
    return true;
  }

  /** One step back in the history, or forward: saved and said, as an edit is. The document it made, or null. */
  function travel(forward: boolean): GraphDoc | null {
    if (!mayEdit()) return null;
    const after = history.travel(forward);
    if (after === null) return null;
    saver.current?.change(after);
    announce(forward ? "Redone" : "Undone");
    return after;
  }

  /** What the Triggers panel may do to the draft: every write through `change`, so through its guards. */
  const triggersActions = (): PanelActions => (viewing || !canEdit(role) ? READ_ONLY : edits.triggersActions());

  /** A simulation's save, Publish's own: the draft as it is, saved; the revision saved, else null, said why. A failed
   * save sends nothing. Called with the edits not applied settled (`whenSettled`). */
  async function saveFirst(): Promise<number | null> {
    setSaving(true);
    setNotice({ tone: "info", text: "Saving before the simulation…" });
    try {
      const revision = await saver.current!.flush();
      setNotice(null);
      return revision;
    } catch (e) {
      // A conflict has its own banner.
      setNotice(e instanceof ConflictError ? null : {
        tone: "danger", text: "Not simulated: your latest edits aren't saved. Retry the save, then simulate.",
        action: { label: "Retry", run: () => saver.current?.retry() },
      });  // prettier-ignore
      return null;
    } finally {
      setSaving(false);
    }
  }

  /** Simulate workflow: the input is asked for at the revision the save made, never an older one. */
  async function simulate() {
    const revision = await saveFirst();
    if (revision !== null) setSimulateAt({ revision, doc: draftNow() });
  }

  /** `then`, once every unapplied edit is in the draft; when one can't be, the person decides first. */
  function whenSettled(action: string, then: () => void) {
    const left = settleAll();
    if (left.length === 0) then();
    else setAsking({ kind: "unapplied", action, left, then });
  }

  /** Back to the edits not applied: their list, where each can be read, gone to or discarded, its field gone or not. */
  function goBack() {
    setSide({ kind: "unapplied" });
  }

  const describe = (u: Unapplied) => `${keyOf(u.node)} · ${u.label}: ${u.why ?? "still being typed"}`;

  /** The edits not applied, as a file of their own: never written into the graph to keep them, as the graph is what
   * runs. */
  const downloadUnapplied = () => downloadJson(fileName(workflow.name, ".unapplied.json"), unappliedFile([...pending().values()], keyOf));
  /** Said beside every "Download my version": that file is the draft, and the edits not applied aren't in it. */
  const notInMine = (n: number) =>
    n === 0 ? "" : `Your version's file doesn't hold the ${n === 1 ? "1 edit" : `${n} edits`} not applied: download ${n === 1 ? "it" : "them"} separately.`;
  const downloadLabel = (n: number) => (n === 1 ? "Download the edit not applied" : "Download the edits not applied");

  const firstPort = (nodeId: string): PortRef | null => {
    const port = portMap.get(idKey(nodeId))?.[0];
    return port ? { node: nodeId, port } : null;
  };

  /** `A`, the toolbar's Add step, and Enter on a "+": the picker for the focused item. */
  function addFrom(id: string) {
    if (id === START || id === item.port(START, "out")) return setPicker({ kind: "after", from: null });
    if (id.startsWith("node:")) {
      const from = firstPort(id.slice(5));
      if (from) setPicker({ kind: "after", from });
      else announce(`${keyOf(id.slice(5))} ends its branch: there's no port to add after`);
      return;
    }
    if (id.startsWith("entry:")) return setPicker({ kind: "before", entry: id.slice(6) });
    if (id.startsWith("edge:")) return setPicker({ kind: "insert", edge: nav.edges.get(id)! });
    if (id.startsWith("port:")) {
      const [, node, port] = id.split(":");
      setPicker({ kind: "after", from: { node: node!, port: port! } });
    }
  }

  function connectFrom(id: string) {
    if (id.startsWith("port:") && !id.startsWith(`port:${START}:`)) {
      const [, node, port] = id.split(":");
      return setConnecting({ node: node!, port: port! });
    }
    if (id.startsWith("edge:")) return setConnecting(nav.edges.get(id)!.from as PortRef);
    if (id.startsWith("node:")) {
      const from = firstPort(id.slice(5));
      if (from) setConnecting(from);
    }
  }

  function askDelete(id: string) {
    if (id.startsWith("node:")) setAsking({ kind: "node", id: id.slice(5) });
    if (id.startsWith("edge:")) setAsking({ kind: "edge", edge: nav.edges.get(id)! });
  }

  function confirmDelete() {
    if (!asking) return;
    if (asking.kind === "unapplied") {
      drop(asking.left.map((u) => u.id)); // discarded, on purpose
      setAsking(null);
      asking.then();
      return;
    }
    if (asking.kind === "ports") {
      const ports = [...new Set(asking.dropped.map(portOf))].join(", ");
      const edges = asking.dropped.length === 1 ? "its edge" : `${asking.dropped.length} edges`;
      if (change(asking.next, `Removed ${ports} and ${edges}`)) drop(asking.release);
      setAsking(null);
      // What asked is gone with its port (a Remove, a JSON edit): focus lands on the drawer, after the dialog has
      // given it back (WCAG 2.4.3).
      requestAnimationFrame(() => document.getElementById("step-drawer-title")?.focus());
      return;
    }
    if (asking.kind === "node") {
      const { doc: next, healed } = deleteNode(doc, asking.id);
      // Focus goes to the step it came after (its own items are gone with it), or to the start card.
      const inbound = edgesOf(doc).find((e) => sameId(e.to.node, asking.id));
      const back = inbound ? item.node(inbound.from.node) : START;
      if (panel !== null && sameId(panel, asking.id)) setSide(null);
      drop([...pending().values()].filter(within(asking.id, "")).map((u) => u.id));
      change(next, `Deleted ${keyOf(asking.id)}${healed ? `; ${keyOf(healed.from.node)} now leads to ${keyOf(healed.to.node)}` : ""}`, back);
    } else {
      change(deleteEdge(doc, asking.edge), `Deleted the edge from ${keyOf(asking.edge.from.node)} to ${keyOf(asking.edge.to.node)}`, item.node(asking.edge.from.node));
    }
    setAsking(null);
  }

  function nudge(nodeId: string, key: NavKey) {
    const n = findNode(doc, nodeId);
    if (!n) return;
    const d = { ArrowUp: [0, -20], ArrowDown: [0, 20], ArrowLeft: [-20, 0], ArrowRight: [20, 0], Home: [0, 0] }[key];
    change(moveNodes(doc, new Map([[nodeId, { x: (n.position?.x ?? 0) + d[0]!, y: (n.position?.y ?? 0) + d[1]! }]])), `Moved ${n.key}`);
  }

  /** The click that ends "Place on the canvas…": the step, centred on it (WCAG 2.5.7). Never on a read-only canvas. */
  function place(at: { x: number; y: number }) {
    if (!placing || !editable) return;
    const id = placing;
    setPlacing(null);
    change(moveNodes(doc, new Map([[id, { x: at.x - CARD.width / 2, y: at.y - CARD.height / 2 }]])), `Placed ${keyOf(id)}`, item.node(id));
  }

  const { onEditorKey, onEditorKeyCapture, onCanvasKey } = editorKeys({
    canvas, editable, typeMap, panel, placing: !!placing,
    commands: {
      travel, nudge, add: addFrom, remove: askDelete, connect: connectFrom,
      cancelPlacing: () => {
        setPlacing(null);
        announce("Not placed");
      },
      closePanel: () => setSide(null),
    },
  });  // prettier-ignore

  function onItem(action: ItemAction) {
    if (action.kind === "open") return setSide({ kind: "step", node: action.node });
    if (!editable) return;
    if (action.kind === "after") setPicker({ kind: "after", from: action.from });
    if (action.kind === "insert") setPicker({ kind: "insert", edge: action.edge });
    if (action.kind === "before") setPicker({ kind: "before", entry: action.entry });
  }

  function onPick(type: NodeType) {
    if (!picker) return;
    const made =
      picker.kind === "after" ? addAfter(doc, picker.from, type)
      : picker.kind === "insert" ? insertOnEdge(doc, picker.edge, type)
      : insertBeforeEntry(doc, picker.entry, type);  // prettier-ignore
    if (!made) return;
    const where =
      picker.kind === "after" ? (picker.from ? `after ${keyOf(picker.from.node)}` : "at the start")
      : picker.kind === "insert" ? `between ${keyOf(picker.edge.from.node)} and ${keyOf(picker.edge.to.node)}`
      : `before ${keyOf(picker.entry)}`;  // prettier-ignore
    change(made.doc, `Added ${made.node.key} ${where}`, item.node(made.node.id));
  }

  function onConnect(from: PortRef, to: string) {
    const next = connect(doc, from, to);
    if (next) change(next, `Connected ${keyOf(from.node)} to ${keyOf(to)}`, item.edge({ from, to: { node: to } }));
    else announce(`${keyOf(from.node)} can't lead to ${keyOf(to)}: that would repeat an edge or close a loop`);
  }

  const healed = asking?.kind === "node" ? deleteNode(doc, asking.id).healed : null;
  const open = panel ? findNode(shownDoc, panel) : undefined; // the step of what's on the screen

  return (
    <div
      ref={root}
      className="@container flex min-h-0 flex-1 flex-col"
      onKeyDown={onEditorKey}
      onKeyDownCapture={onEditorKeyCapture}
      onFocus={onFocus}
    >
      <Toolbar
        tenantId={tenantId}
        name={workflow.name}
        state={
          <>
            <SaveState state={sync} />
            {unapplied.size > 0 && (
              <Button ref={buttons.unapplied} size="md" aria-expanded={side?.kind === "unapplied"} onClick={() => setSide(side?.kind === "unapplied" ? null : { kind: "unapplied" })}>
                {unapplied.size === 1 ? "1 edit not applied" : `${unapplied.size} edits not applied`}
              </Button>
            )}
            {sync.status === "error" && (
              <Button size="md" onClick={() => saver.current?.retry()}>Retry</Button>
            )}
          </>
        }
      >
        {editable ? (
          <Button size="md" aria-keyshortcuts="A" onClick={() => addFrom(shown)}>
            ＋ Add step <kbd className="rounded-sm border border-line-strong px-1 font-mono text-meta">A</kbd>
          </Button>
        ) : !canEdit(role) ? (
          <span className="text-small text-muted">Read only: your role can&apos;t edit workflows</span>
        ) : null}
        {canEdit(role) && viewing === null && (
          <Button
            ref={buttons.problems}
            size="md"
            aria-expanded={side?.kind === "problems"}
            onClick={() => setSide(side?.kind === "problems" ? null : { kind: "problems" })}
          >
            {checkLabel(checked, count)}
          </Button>
        )}
        <Button ref={buttons.versions} size="md" aria-expanded={side?.kind === "versions"} onClick={() => setSide(side?.kind === "versions" ? null : { kind: "versions" })}>
          Versions
        </Button>
        <Link to="/t/$tenantId/runs" params={{ tenantId }} search={{ workflow: workflow.id }} className={LINK_BUTTON_MD}>Runs</Link>
        <Button size="md" onClick={() => void exportFile()}>Export</Button>
        {simulator && (
          <Button
            ref={buttons.simulate}
            variant="simulate"
            size="md"
            aria-haspopup="dialog"
            aria-describedby={simulation.busy ? "simulate-busy" : undefined}
            disabled={sync.status === "conflict" || simulation.busy || saving || busy !== null}
            onClick={() => whenSettled("simulate", () => void simulate())}
          >
            ◌ Simulate workflow
          </Button>
        )}
        {starter && <Button size="md" aria-haspopup="dialog" onClick={() => setStarting(true)}>Start a run…</Button>}
        {publisher && viewing === null && (
          <Button
            ref={buttons.publish}
            variant="primary"
            size="md"
            disabled={busy !== null || latest === null}
            onClick={() => {
              if (latest !== null) whenSettled("publish", () => publishing.ask({ kind: "publish", expected: latest }));
            }}
          >
            {latest === null ? "Publish" : `Publish v${latest + 1}`}
          </Button>
        )}
      </Toolbar>
      {simulator && simulation.busy && (
        <p id="simulate-busy" className="flex flex-wrap items-center gap-3 border-b border-line bg-surface-2 px-5 py-2.5 text-small">
          <span className="grow">
            {isLive(simulation) ? "Your live step run hasn't ended. Simulate once it has." : "Your simulation hasn't ended. Simulate again once it has."}
          </span>
          <Button size="sm" aria-expanded={side?.kind === "simulation"} onClick={() => setSide(side?.kind === "simulation" ? null : { kind: "simulation" })}>
            {isLive(simulation) ? "Live step run" : "Simulation"}
          </Button>
        </p>
      )}
      {viewing && (
        <div className="flex flex-wrap items-center gap-3 border-b border-line bg-surface-2 px-5 py-2.5 text-small">
          <span className="grow">Viewing version {viewing.number}, read only. The draft is unchanged.</span>
          <Button size="sm" onClick={backToDraft}>Back to the draft</Button>
        </div>
      )}
      {publisher && versions.isError && (
        <p className="flex flex-wrap items-center gap-3 border-b border-line bg-surface px-5 py-2.5 text-small text-danger">
          The versions couldn&apos;t be read, so publishing waits.
          <Button size="sm" onClick={() => void versions.refetch()}>Read them again</Button>
        </p>
      )}
      {/* A notice's live region is there before its text, so the text is said (WCAG 4.1.3); a refusal is an alert. */}
      <div
        role="status"
        aria-label="Notice"
        className={notice?.tone === "info" ? "flex flex-wrap items-center gap-3 border-b border-line bg-surface px-5 py-2.5 text-small text-ink" : undefined}
      >
        {notice?.tone === "info" && (
          <>
            <span className="grow">{notice.text}</span>
            {notice.action && <Button size="sm" onClick={notice.action.run}>{notice.action.label}</Button>}
          </>
        )}
      </div>
      {notice?.tone === "danger" && (
        <div role="alert" className="flex flex-wrap items-center gap-3 border-b border-line bg-surface px-5 py-2.5 text-small text-danger">
          <span className="grow">{notice.text}</span>
          {notice.action && <Button size="sm" onClick={notice.action.run}>{notice.action.label}</Button>}
        </div>
      )}
      <p role="status" className={trouble ? "border-b border-line bg-surface px-5 py-2.5 text-small text-muted" : undefined}>{trouble}</p>
      {sync.status === "conflict" && (
        <div role="alert" className="flex flex-wrap items-center gap-3 border-b border-danger bg-danger-bg px-5 py-2.5 text-small text-ink">
          <span className="grow">
            This draft was changed elsewhere, so your changes since then aren&apos;t saved. Reload to see the saved draft, or
            download your version to keep it.
          </span>
          {unapplied.size > 0 && (
            <>
              <span className="basis-full">{notInMine(unapplied.size)}</span>
              <Button size="sm" onClick={downloadUnapplied}>{downloadLabel(unapplied.size)}</Button>
            </>
          )}
          <Button size="sm" onClick={downloadMine}>Download my version</Button>
          <Button size="sm" variant="primary" onClick={() => setReloading(true)}>Reload</Button>
        </div>
      )}
      {simulator && result.id !== null && simulation.phase !== null && simulation.state && (
        <ResultBar
          phase={simulation.phase}
          revision={simulation.state.request.draft_revision}
          endedAt={simulation.state.run?.ended_at ?? simulation.state.request.ended_at}
          notWaited={(simulation.steps?.steps ?? []).some((s) => s.origin === "evaluated_not_waited")}
          stale={stale}
          cancelFailed={simulation.cancelFailed}
          target={simulation.state.request.target_step_id ? (findNode(doc, simulation.state.request.target_step_id)?.key ?? simulation.steps?.steps[0]?.key ?? "the step") : null}
          live={isLive(simulation)}
          reads={ranReads}
          hidden={!result.shown}
          onHide={result.hide}
          onShow={result.show}
          onPanel={() => setSide({ kind: "simulation" })}
          onCancel={() => void simulation.cancel()}
        />
      )}
      {/* Below 48rem, with a panel open, the canvas and its panel share one window's height: a height of their own, so
          what the panel shows never moves the canvas in a page that scrolls (its content would set the page's height,
          and a page scrolled to its end would then move the canvas off a click; the panel scrolls inside its half). */}
      <div className="flex min-h-0 flex-1 @max-3xl:flex-col @max-3xl:has-[>aside]:h-svh @max-3xl:has-[>aside]:flex-none">
        <div className="relative flex min-h-0 min-w-0 flex-1">
          {placing && editable && (
            // Over the canvas's top edge, never above it: the canvas doesn't move when placing starts or ends, so a
            // step placed with a click stays under the click.
            <div data-canvas-overlay className="absolute inset-x-0 top-0 z-10 flex flex-wrap items-center gap-3 border-b border-line bg-surface-2 px-5 py-2.5 text-small">
              <span className="grow">Click an empty place on the canvas to put {keyOf(placing)} there.</span>
              <Button size="sm" onClick={() => setPlacing(null)}>Cancel</Button>
            </div>
          )}
          <Canvas
          doc={shownDoc}
          types={typeMap}
          problems={viewing ? new Map() : problems}
          separate={viewing ? new Map() : separate}
          conditional={viewing ? NO_STEPS : conditional}
          editable={editable}
          current={panel}
          focusId={shown}
          focusRequest={focusRequest}
          onFocusItem={onFocusItem}
          onItem={onItem}
          onMove={(positions) => change(moveNodes(doc, positions), "Moved")}
          onConnect={onConnect}
          onLayout={() => change(moveNodes(doc, layout(doc)), "Laid out the steps")}
          onKeyDown={onCanvasKey}
          placing={editable && placing !== null}
          onPlace={place}
          overview={side === null}
          start={{
            summary,
            open: side?.kind === "triggers",
            onOpen: () => setSide(side?.kind === "triggers" ? null : { kind: "triggers" }),
            tags: result.shown && simulation.steps?.given === "input" ? [{ text: "input", kind: "given" }] : undefined,
          }}
          results={result.tags}
          resultsLabel={isLive(simulation) ? "live result" : undefined}
          />
        </div>
        {open && (
          <StepDrawer
            key={idKey(open.id)}
            node={open}
            type={typeMap.get(open.type)}
            tenantId={tenantId}
            workflowId={workflow.id}
            revision={viewing ? null : sync.revision}
            steps={nodesOf(shownDoc).map((n) => ({ id: n.id, key: n.key, title: typeMap.get(n.type)?.title ?? null }))}
            ports={portMap.get(idKey(open.id)) ?? []}
            problems={
              viewing || !trusted ? null : [...trusted.diagnostics, ...published].filter((d) => d.node !== null && sameId(d.node, open.id))
            }
            expressions={(viewing ? viewing.expressions : (trusted?.expressions ?? [])).filter((x) => x.node !== null && sameId(x.node, open.id))}
            editable={editable}
            adds={editable ? addsOf(doc, open, portMap.get(idKey(open.id)) ?? []) : []}
            actions={viewing ? READ_ONLY_ACTIONS : edits.stepActions(open.id)}
            note={noteFor(open.id)}
            focusField={side?.kind === "step" ? (side.field ?? null) : null}
            testAt={side?.kind === "step" ? (side.test?.n ?? null) : null}
            test={
              simulator ? (
                <TestTab
                  tenantId={tenantId} workflowId={workflow.id} node={open} doc={doc} types={typeMap} revision={sync.revision}
                  session={simulation} blocked={sync.status === "conflict" || simulation.busy || saving || busy !== null}
                  publisher={canPublish(role)} onSave={() => new Promise((resolve) => whenSettled("simulate", () => void saveFirst().then(resolve)))}
                  onStart={(frozen) => void simulation.start(frozen)}
                  onSimulateWorkflow={() => whenSettled("simulate", () => void simulate())}
                  onGoTo={(id) => focus(item.node(id))} onShowProblems={() => setSide({ kind: "problems" })} attemptsOf={attemptsOf}
                  iteration={side?.kind === "step" ? (side.test ?? null) : null}
                />
              ) : undefined
            }
            onAdd={onItem}
            onDelete={() => setAsking({ kind: "node", id: open.id })}
            onConnectPort={(port) => setConnecting({ node: open.id, port })}
            onPlace={() => {
              setPlacing(open.id);
              announce(`Click an empty place on the canvas to put ${open.key} there`);
            }}
            onNudge={(key) => nudge(open.id, key)}
            onClose={() => {
              setSide(null);
              focus(item.node(open.id));
            }}
          />
        )}
        {side?.kind === "unapplied" && (
          <UnappliedPanel
            edits={[...unapplied.values()]}
            keyOf={(id) => (id === TRIGGERS ? "Triggers" : (findNode(doc, id)?.key ?? null))}
            reason={(u) => (isStale(draftNow(), u) ? STALE : (u.why ?? "Still being typed."))}
            onGo={(u) =>
              setSide(
                u.node === TRIGGERS ? { kind: "triggers", at: { pointer: u.pointer, n: ++jumps.current } }
                : { kind: "step", node: u.node, field: { pointer: u.pointer, kind: u.kind, n: ++jumps.current } },
              )
            }
            onDiscard={(u) => {
              drop([u.id]);
              land("unapplied-panel"); // its entry is gone, and with the last one the count: the list's heading takes focus
            }}
            onDownload={downloadUnapplied}
            onClose={() => {
              setSide(null);
              // Back to the count that opened it while there is one; with none left, to the canvas (WCAG 2.4.3).
              if (pending().size > 0) land("unapplied");
              else focus(shown);
            }}
          />
        )}
        {side?.kind === "versions" && (
          <VersionsPanel
            versions={versions.data ?? []}
            publisher={publisher && busy === null}
            onView={(v) => whenSettled("view the version", () => void versionView.view(v))}
            onActivate={(version) => publishing.ask({ kind: "activate", version })}
            onClose={() => {
              setSide(null);
              land("versions");
            }}
          />
        )}
        {side?.kind === "triggers" && (
          <TriggersPanel
            value={{
              tenantId, workflowId: workflow.id, name: workflow.name, doc: shownDoc, editable, viewer: !canEdit(role),
              manage: canEdit(role) && viewing === null,
              // The active version as the editor last knew it; when an answer was lost, as the versions say.
              activeNumber: typeof sync.activeNumber === "number" ? sync.activeNumber : (versions.data?.find((v) => v.active)?.number ?? null),
              activeVersionId: versions.data?.find((v) => v.active)?.id ?? workflow.active_version_id,
              check: viewing ? null : trusted, found: viewing ? NO_DIAGNOSTICS : published.filter((d) => PUBLISH_FOUND.has(d.code)),
              actions: triggersActions(),
            }}
            focusAt={side.at ?? null}
            onClose={() => {
              setSide(null);
              focus(START);
            }}
          />
        )}
        {side?.kind === "simulation" && (
          <SimulationPanel
            session={simulation}
            runOf={(id) => (
              <Link to="/t/$tenantId/runs/$runId" params={{ tenantId, runId: id }} className="underline underline-offset-2">
                {`run ${runId(id)}`}
              </Link>
            )}
            onSimulateAgain={simulator && sync.status !== "conflict" && !simulation.busy ? () => whenSettled("simulate", () => void simulate()) : undefined}
            onClose={() => {
              setSide(null);
              land("simulate");
            }}
          >
            <SimulationResult
              tenantId={tenantId} workflowId={workflow.id} session={simulation} doc={doc} ran={ran} stale={stale} changes={changes} reads={ranReads}
              attemptsOf={attemptsOf} onGoTo={(id) => focus(item.node(id))} onShowProblems={() => setSide({ kind: "problems" })}
              onOpen={(id, iteration) => setSide({ kind: "step", node: id, test: { key: iteration, n: ++jumps.current } })}
            />
          </SimulationPanel>
        )}
        {side?.kind === "problems" && (
          <ProblemsPanel
            state={checked}
            validation={last}
            publishProblems={publishProblems}
            publishCurrent={publishCurrent}
            keyOf={keyOf}
            onJump={(nodeId, field) => {
              // An input field's opens Triggers at it; a field inside a step opens its drawer there; the step as a whole
              // is focused.
              if (nodeId === null) {
                if (field) setSide({ kind: "triggers", at: { pointer: field, n: ++jumps.current } });
              } else if (field === null || field === "") focus(item.node(nodeId));
              else setSide({ kind: "step", node: nodeId, field: { pointer: field, n: ++jumps.current } });
            }}
            onCheck={() => void check.validate()}
            onClose={() => {
              setSide(null);
              land("problems");
            }}
          />
        )}
      </div>
      {picker && (
        <StepPicker
          mode={picker}
          types={types}
          onPick={onPick}
          onConnect={picker.kind === "after" && picker.from ? () => setConnecting(picker.from) : undefined}
          onClose={() => setPicker(null)}
        />
      )}
      {starting && (
        <RunForm
          tenantId={tenantId} workflow={{ id: workflow.id, name: workflow.name }} draftDiffers={sync.unpublished === true}
          onStarted={landOnRun} onClose={() => setStarting(false)}
        />
      )}
      {simulateAt && (
        <SimulateDialog
          tenantId={tenantId}
          workflowId={workflow.id}
          name={workflow.name}
          revision={simulateAt.revision}
          doc={simulateAt.doc}
          onSimulate={(input) => {
            setSimulateAt(null);
            void simulation.start(freeze(simulateAt.revision, { input }));
            setSide({ kind: "simulation" }); // its heading takes focus
          }}
          onClose={() => {
            setSimulateAt(null);
            land("simulate");
          }}
        />
      )}
      {connecting && (
        <ConnectDialog
          doc={doc}
          types={typeMap}
          from={connecting}
          onConnect={(to) => onConnect(connecting, to)}
          onClose={() => setConnecting(null)}
        />
      )}
      <ConfirmDialog
        open={asking !== null}
        title={
          asking?.kind === "unapplied" ? "Edits not applied"
          : asking?.kind === "edge" ? "Delete an edge" : asking?.kind === "ports" ? "Remove a port" : "Delete a step"
        }
        confirmLabel={asking?.kind === "unapplied" ? `Discard and ${asking.action}` : asking?.kind === "ports" ? "Remove" : "Delete"}
        cancelLabel={asking?.kind === "unapplied" ? "Go back to them" : "Cancel"}
        onConfirm={confirmDelete}
        onCancel={() => {
          if (asking?.kind === "unapplied") goBack();
          setAsking(null);
        }}
      >
        {asking?.kind === "node" && (
          <>
            {keyOf(asking.id)} and its edges are deleted.
            {healed && ` ${keyOf(healed.from.node)} will lead to ${keyOf(healed.to.node)}.`} Other steps that read its
            output will show a problem.
            {[...unapplied.values()].some(within(asking.id, "")) && " Its edits not applied yet are discarded too."}
          </>
        )}
        {asking?.kind === "edge" && `${keyOf(asking.edge.to.node)} will no longer follow ${keyOf(asking.edge.from.node)}.`}
        {asking?.kind === "ports" && portsQuestion(asking.dropped, keyOf)}
        {asking?.kind === "unapplied" &&
          `${asking.left.length === 1 ? "This edit isn't applied, so it would be left out" : "These edits aren't applied, so they would be left out"}: ${asking.left.map(describe).join("; ")}.`}
      </ConfirmDialog>
      <ConfirmDialog
        open={confirm !== null}
        tone="primary"
        busy={busy !== null}
        title={confirm?.kind === "activate" ? `Make version ${confirm.version.number} active` : confirm ? `Publish version ${confirm.expected + 1}` : ""}
        confirmLabel={confirm?.kind === "activate" ? "Make active" : "Publish"}
        onConfirm={() => {
          if (confirm?.kind === "activate") void publishing.activate(confirm.version);
          else if (confirm) void publishing.publish(confirm.expected);
        }}
        onCancel={() => publishing.ask(null)}
      >
        {confirm?.kind === "activate" && `Runs start on version ${confirm.version.number} from now on. The draft doesn't change.`}
        {confirm?.kind === "publish" && (
          <>
            {confirm.elsewhere &&
              `Version ${confirm.expected} was published since you opened this, by someone else or by an attempt whose answer was lost. `}
            {`Your latest edits are saved first. Version ${confirm.expected + 1} of ${workflow.name} becomes the active version${workflow.enabled ? ": its triggers start runs on it" : ""}.`}
          </>
        )}
      </ConfirmDialog>
      <ConfirmDialog
        open={leaving.asked}
        title="Your latest changes aren't saved"
        confirmLabel="Leave without saving"
        cancelLabel="Stay"
        onConfirm={() => leaving.answer(true)}
        onCancel={() => leaving.answer(false)}
      >
        {sync.status === "conflict"
          ? "This draft was changed elsewhere, so your changes since then can't be saved here. "
          : sync.status !== "saved" ? "They couldn't be saved. Stay to try again, or keep a copy before you leave. " : ""}
        {unapplied.size > 0 &&
          `${unapplied.size === 1 ? "An edit isn't applied" : "Some edits aren't applied"}: ${[...unapplied.values()].map(describe).join("; ")}. Stay to fix ${unapplied.size === 1 ? "it" : "them"}. `}
        {unapplied.size > 0 && (
          <>
            <span className="basis-full">{notInMine(unapplied.size)}</span>
            <Button size="sm" onClick={downloadUnapplied}>{downloadLabel(unapplied.size)}</Button>
          </>
        )}
        <Button size="sm" onClick={downloadMine}>Download my version</Button>
      </ConfirmDialog>
      <ConfirmDialog
        open={reloading}
        title="Reload the saved draft"
        confirmLabel="Discard my version and reload"
        onConfirm={() => {
          setReloading(false);
          onReload();
        }}
        onCancel={() => setReloading(false)}
      >
        Your version since the conflict is discarded. Download it first to keep it.
        {unapplied.size > 0 && ` The ${unapplied.size === 1 ? "edit" : "edits"} not applied ${unapplied.size === 1 ? "is" : "are"} discarded too: ${notInMine(unapplied.size)}`}
        {unapplied.size > 0 && <Button size="sm" onClick={downloadUnapplied}>{downloadLabel(unapplied.size)}</Button>}
      </ConfirmDialog>
    </div>
  );
}
