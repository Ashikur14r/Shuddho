import { useEffect, useRef, useState } from "react";
import { isTextArtifact, WorkspaceError, type AgentRun, type Artifact, type CoworkerClient } from "./client";
import { FetchTimeoutError } from "../lib/fetchWithTimeout";
import { watchConversationRun } from "./conversationRunPolling";

const states: Record<string, string> = {
  queued: "Queued", planning: "Planning", running: "Working", awaiting_approval: "Approval needed",
  needs_input: "Your input is needed", blocked: "Blocked", completed: "Completed", failed: "Could not finish", cancelled: "Cancelled",
  partially_completed: "Partially completed", waiting_for_user: "Your input is needed", waiting_for_approval: "Approval needed",
};
function transientRunReadError(cause: unknown): boolean {
  return cause instanceof FetchTimeoutError || cause instanceof TypeError ||
    (cause instanceof WorkspaceError && [408, 500, 502, 503, 504].includes(cause.status));
}
const resourceId = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function validOutputFile(artifact: Artifact): boolean {
  return Boolean(artifact && typeof artifact.id === "string" && resourceId.test(artifact.id)
    && typeof artifact.filename === "string" && artifact.filename.trim()
    && typeof artifact.content_type === "string" && artifact.content_type.trim()
    && Number.isSafeInteger(artifact.byte_size) && artifact.byte_size > 0
    && typeof artifact.sha256 === "string" && /^[a-f0-9]{64}$/i.test(artifact.sha256));
}

/** Resolve only persisted task receipts; model summaries never supply file links. */
type AskAboutFile = (artifact: Artifact, signal: AbortSignal) => Promise<void>;

function RunOutputFiles({ client, run, onAskAboutFile, askAboutDisabled }: {
  client: CoworkerClient; run: AgentRun; onAskAboutFile?: AskAboutFile; askAboutDisabled?: boolean;
}) {
  const taskIds = [...new Set((run.cancel_requested || run.state === "cancelled" ? [] : run.tool_results ?? [])
    .filter(result => result.status === "completed" && result.resource_type === "task"
      && typeof result.resource_id === "string" && resourceId.test(result.resource_id))
    .map(result => result.resource_id as string))];
  const selection = JSON.stringify([run.id, taskIds]);
  const [revision, setRevision] = useState(0);
  const scope = `${selection}:${revision}`;
  const generation = useRef(0);
  const [snapshot, setSnapshot] = useState<{ scope: string; client: CoworkerClient; signal: AbortSignal; files: Artifact[]; loading: boolean; unavailable: boolean } | null>(null);
  const [download, setDownload] = useState<{ signal: AbortSignal; id: string; error: string } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const request = ++generation.current;
    setSnapshot({ scope, client, signal: controller.signal, files: [], loading: taskIds.length > 0, unavailable: false });
    if (taskIds.length > 0) void (async () => {
      const results = await Promise.allSettled(taskIds.map(async id => {
        const task = await client.task(id, controller.signal);
        if (task.id !== id || !["completed", "needs_input"].includes(task.state)
          || !Array.isArray(task.artifacts) || !task.artifacts.every(validOutputFile)
          || new Set(task.artifacts.map(artifact => artifact.id)).size !== task.artifacts.length) {
          throw new Error("Task files could not be verified.");
        }
        return task.artifacts;
      }));
      if (controller.signal.aborted || generation.current !== request) return;
      const files = [...new Map(results.flatMap(result => result.status === "fulfilled" ? result.value : [])
        .map(artifact => [artifact.id, artifact])).values()];
      setSnapshot({ scope, client, signal: controller.signal, files, loading: false, unavailable: results.some(result => result.status === "rejected") });
    })();
    return () => { controller.abort(); generation.current++; };
    // selection contains the exact ordered task IDs; unchanged polls need no duplicate file reads.
  }, [client, scope]);

  if (taskIds.length === 0) return null;
  const current = snapshot?.scope === scope && snapshot.client === client ? snapshot : null;
  const downloadState = download?.signal === current?.signal ? download : null;
  async function downloadFile(artifact: Artifact) {
    const signal = current?.signal;
    if (!signal || signal.aborted) return;
    setDownload({ signal, id: artifact.id, error: "" });
    try {
      await client.download(artifact, signal);
      if (!signal.aborted) setDownload(null);
    } catch (cause) {
      if (!signal.aborted) setDownload({ signal, id: "",
        error: cause instanceof Error ? cause.message : "This file could not be downloaded. Try again." });
    }
  }
  return <section aria-label="Verified output files">
    <h4>Files</h4>
    {(!current || current.loading) && <p className="rukh-muted" role="status">Checking private files…</p>}
    {current && current.files.length > 0 && <div className="cw-downloads">{current.files.map(artifact =>
      <div className="cw-download-item" key={artifact.id} data-artifact-id={artifact.id}>
        <button type="button" className="cw-secondary" aria-label={`Download ${artifact.filename}`}
          disabled={Boolean(downloadState?.id)} onClick={() => downloadFile(artifact)}>
          <span aria-hidden="true">↓ </span>{downloadState?.id === artifact.id ? "Preparing…" : artifact.filename}
        </button>
        {isTextArtifact(artifact) && <a className="cw-secondary cw-open-editor-link"
          href={`/writing?artifact_id=${encodeURIComponent(artifact.id)}`}>Open in Writing Assistant</a>}
        {onAskAboutFile && <button type="button" className="cw-secondary"
          aria-label={`Ask about this file: ${artifact.filename}`} disabled={askAboutDisabled}
          onClick={() => {
            if (!current.signal.aborted) return onAskAboutFile(artifact, current.signal);
          }}>Ask about this file</button>}
      </div>)}</div>}
    {current && !current.loading && !current.unavailable && current.files.length === 0
      && <p className="rukh-muted">This task has no files available.</p>}
    {current?.unavailable && <><p className="cw-error" role="alert">Files are unavailable. Reload to check their current access.</p>
      <button type="button" className="cw-text-button" aria-label="Retry output files"
        onClick={() => setRevision(value => value + 1)}>Retry</button></>}
    {downloadState?.error && <p className="cw-error" role="alert">{downloadState.error}</p>}
  </section>;
}

/** Read-only projection of an owned run. Loading or retrying never starts work. */
export default function ConversationRunStatus({ client, runId, eager = true, onAskAboutFile, askAboutDisabled }: {
  client: CoworkerClient; runId: string; eager?: boolean; onAskAboutFile?: AskAboutFile; askAboutDisabled?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const shouldLoad = eager || expanded;
  const [snapshot, setSnapshot] = useState<{ id: string; client: CoworkerClient; run: AgentRun | null; error: string; retrying?: boolean }>({ id: runId, client, run: null, error: "" });
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!shouldLoad) return;
    setSnapshot({ id: runId, client, run: null, error: "" });
    return watchConversationRun(runId, (id, signal) => client.agentRun(id, signal),
      run => setSnapshot({ id: runId, client, run, error: "" }),
      (cause, retrying) => setSnapshot({ id: runId, client, run: null, retrying,
        error: cause instanceof Error ? cause.message : "Agent progress could not be loaded." }),
      transientRunReadError);
  }, [client, runId, revision, shouldLoad]);
  if (!shouldLoad) return <button type="button" className="cw-text-button" aria-label="Show coworker progress"
    onClick={() => setExpanded(true)}>Show coworker progress</button>;
  const run = snapshot.id === runId && snapshot.client === client ? snapshot.run : null;
  const error = snapshot.id === runId && snapshot.client === client ? snapshot.error : "";
  const retrying = snapshot.id === runId && snapshot.client === client && snapshot.retrying;
  const state = run?.final_state ?? run?.state;
  return <section className="rukh-inline-run" aria-label="Coworker progress">
    <div className="rukh-inline-run-heading"><span className="rukh-chat-mark" aria-hidden="true">R</span><strong>Rukh AI</strong>
      {state && <span className={`cw-status cw-status-${run?.state}`} role="status">{states[state] ?? state.replace(/_/g, " ")}</span>}
    </div>
    {error ? <><p className="cw-error" role="alert">{error}</p>{retrying && <p className="rukh-muted" role="status">Reconnecting to the same run…</p>}<button type="button" className="cw-text-button" aria-label="Retry Agent progress" onClick={() => setRevision(value => value + 1)}>Retry</button></> :
      run ? <>
        <p className="rukh-run-message" dir="auto">{run.message}</p>
        <RunOutputFiles client={client} run={run} onAskAboutFile={onAskAboutFile} askAboutDisabled={askAboutDisabled} />
        {run.steering_instructions?.length > 0 && <details>
          <summary>User instructions · {run.steering_instructions.length}</summary>
          <ol>{run.steering_instructions.map(item => <li key={item.revision}>
            <span dir="auto">{item.instruction}</span><small>Revision {item.revision}</small>
          </li>)}</ol>
        </details>}
        {run.plan?.length > 0 && <details><summary>Plan · {run.plan.length} steps</summary><ol>{run.plan.map(step =>
          <li key={step.step_id}><span>{step.tool ?? "Plan step"}</span><small>{step.state.replace(/_/g, " ")}</small></li>)}</ol></details>}
        {run.tool_results?.length > 0 && <details><summary>Tool results · {run.tool_results.length}</summary>
          {run.tool_results.map(result => <article key={result.invocation_id}><strong>{result.tool}</strong><small>{result.status}</small>
            <pre dir="auto">{JSON.stringify(result.summary, null, 2)}</pre></article>)}
        </details>}
      </> : <p className="rukh-muted" role="status">Loading Agent progress…</p>}
  </section>;
}
