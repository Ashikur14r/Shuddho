import { useCallback, useEffect, useRef, useState } from "react";
import type { CoworkerClient, FlyCodeStatus, FlyPatchProposal, FlyRepositoryTest, FlyStdioPlan, FlyTestOptions, FlyTestProfile, FlyWorkspaceManifest } from "./client";
import "./fly-code-panel.css";

export type FlyCodePanelProps = {
  client: CoworkerClient;
  projectId: string;
  localChanges: boolean;
  parentBusy: boolean;
  editorManifestSha256: string | null;
  syncWorkspace: (current: FlyWorkspaceManifest) => Promise<FlyWorkspaceManifest>;
  onWorkspaceApplied: (workspace: FlyWorkspaceManifest) => void | Promise<void>;
  onWorkspaceLoaded: (workspace: FlyWorkspaceManifest) => void | Promise<void>;
  onBusyChange: (busy: boolean) => void;
};

const message = (error: unknown) => error instanceof Error ? error.message : "Fly could not complete this request.";
const activeTest = (test: FlyRepositoryTest) => test.state === "prepared" || test.state === "running";
// A pre-repository-tests API already returns execution flags, but it does
// not advertise profiles or implement the test-list/admission/repair routes.
const repositoryTestProfiles = (status: FlyCodeStatus | null): string[] | null =>
  Array.isArray(status?.supported_test_profiles) && status.supported_test_profiles.every(profile => typeof profile === "string")
    ? status.supported_test_profiles : null;
const unexpired = (value: string) => Number.isFinite(Date.parse(value)) && Date.parse(value) > Date.now();
const sha256 = (value: unknown): value is string => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
const emptySha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
const uint = (value: unknown): value is number => Number.isSafeInteger(value) && Number(value) >= 0;
const caseId = (value: unknown): value is string => typeof value === "string" && Array.from(value).length >= 1 &&
  Array.from(value).length <= 64 && value.trim() === value && !/[\x00-\x1f\x7f]/.test(value);

function admittedProfile(test: FlyRepositoryTest): FlyTestProfile | null {
  if (test.test_profile !== undefined) {
    return test.test_profile === "python_unittest" || test.test_profile === "python_stdio_v1" ? test.test_profile : null;
  }
  // Only old, unverified unittest DTOs can omit the server's profile identity.
  const reported = test.result.repository_test?.profile;
  return reported === undefined || reported === "python_unittest" ? "python_unittest" : null;
}

function validStdioPlan(plan: FlyStdioPlan | null | undefined): plan is FlyStdioPlan {
  return Boolean(plan && typeof plan.case_manifest_path === "string" && plan.case_manifest_path &&
    typeof plan.entrypoint === "string" && plan.entrypoint && typeof plan.case_manifest_version_id === "string" &&
    plan.case_manifest_version_id && sha256(plan.case_manifest_sha256) && sha256(plan.plan_sha256) &&
    uint(plan.declared_cases) && plan.declared_cases >= 1 && plan.declared_cases <= 8 &&
    Array.isArray(plan.case_ids) && plan.case_ids.length === plan.declared_cases &&
    plan.case_ids.every(caseId) && new Set(plan.case_ids).size === plan.declared_cases);
}

function verifiedFunctionalResult(test: FlyRepositoryTest): boolean {
  const proof = test.result.repository_test;
  const plan = test.stdio_plan;
  if (test.test_profile !== "python_stdio_v1" || !validStdioPlan(plan) ||
    test.result.test_result_verified !== true || test.result.test_evidence_trust !== "trusted_stdio_supervisor" ||
    test.result.executor_contract !== "bwrap-python311-stdio-v1" || proof?.profile !== "python_stdio_v1" || proof.version !== 2 ||
    !uint(proof.tests_run) || proof.tests_run < 1 || proof.tests_run > 8 || proof.declared_cases !== proof.tests_run ||
    proof.skipped !== 0 || !uint(proof.failures) || !uint(proof.errors) ||
    !sha256(proof.snapshot_sha256) || !sha256(test.source_sha256) || proof.snapshot_sha256 !== test.source_sha256 ||
    proof.attempt !== test.attempts || !uint(proof.attempt) || proof.attempt < 1 ||
    proof.case_manifest_sha256 !== plan.case_manifest_sha256 || proof.plan_sha256 !== plan.plan_sha256 ||
    proof.case_manifest_path !== plan.case_manifest_path || proof.entrypoint !== plan.entrypoint ||
    proof.declared_cases !== plan.declared_cases ||
    !Array.isArray(proof.cases) || proof.cases.length !== proof.tests_run ||
    !proof.cases.every(item => item !== null && typeof item === "object" && !Array.isArray(item) && caseId(item.id) &&
      Number.isSafeInteger(item.exit_code) && item.exit_code !== 125 && typeof item.passed === "boolean" && (!item.passed || item.exit_code === 0) &&
      uint(item.stdout_bytes) && uint(item.stderr_bytes) && uint(item.elapsed_ms) && sha256(item.stdout_sha256) && sha256(item.stderr_sha256) &&
      (item.stdout_bytes > 0 || item.stdout_sha256 === emptySha256) &&
      (item.stderr_bytes > 0 || item.stderr_sha256 === emptySha256)) ||
    proof.cases.some((item, index) => item.id !== plan.case_ids[index])) return false;
  const errors = proof.cases.filter(item => item.exit_code !== 0).length;
  const failures = proof.cases.filter(item => item.exit_code === 0 && !item.passed).length;
  const passed = errors === 0 && failures === 0;
  return proof.errors === errors && proof.failures === failures && proof.outcome === (passed ? "passed" : "failed") &&
    test.result.exit_code === (passed ? 0 : 1);
}

function functionalPreview(workspace: FlyWorkspaceManifest | null, path: string) {
  const file = workspace?.files.find(item => item.path === path);
  if (!file) return null;
  try {
    const plan = JSON.parse(file.content);
    if (plan.version !== 1 || plan.profile !== "python_stdio_v1" || !Array.isArray(plan.cases) ||
      plan.cases.length < 1 || plan.cases.length > 8 || typeof plan.entrypoint !== "string" ||
      !plan.entrypoint.endsWith(".py") || !workspace?.files.some(item => item.path === plan.entrypoint) ||
      new Set(plan.cases.map((item: { id?: string }) => item?.id)).size !== plan.cases.length ||
      !plan.cases.every((item: { id?: string; stdin?: string; expected_stdout?: string }) => item &&
        caseId(item.id) &&
        typeof item.stdin === "string" && typeof item.expected_stdout === "string" &&
        new TextEncoder().encode(item.stdin).length <= 4096 && new TextEncoder().encode(item.expected_stdout).length <= 4096)) return null;
    return { file, entrypoint: plan.entrypoint as string, count: plan.cases.length as number,
      caseIds: plan.cases.map((item: { id: string }) => item.id) };
  } catch { return null; }
}

export function flyTestState(test: FlyRepositoryTest): string {
  if (test.state === "prepared") return "Queued";
  if (test.state === "running") return "Running";
  if (test.state === "cancelled") return "Cancelled";
  if (test.state === "failed") return "Failed";
  if (test.state !== "succeeded") return "Unavailable";
  if (verifiedFunctionalResult(test) && test.result.repository_test?.outcome === "passed") return "Passed";
  const proof = test.result.repository_test;
  return admittedProfile(test) === "python_unittest" && test.result.exit_code === 0 && proof?.version === 1 && proof.profile === "python_unittest" &&
    Number.isSafeInteger(proof.tests_run) && proof.tests_run > 0 && Number.isSafeInteger(proof.skipped) &&
    proof.skipped >= 0 && proof.tests_run > proof.skipped && proof.failures === 0 && proof.errors === 0 && proof.outcome === "passed"
    ? "Completed — unverified" : "Unavailable";
}

function reconcileTests(current: FlyRepositoryTest[], incoming: FlyRepositoryTest[]) {
  const previous = new Map(current.map(item => [item.id, item]));
  return incoming.map(item => {
    const old = previous.get(item.id);
    return old && !activeTest(old) && activeTest(item) ? old : item;
  });
}

export default function FlyCodePanel({ client, projectId, localChanges, parentBusy, editorManifestSha256, syncWorkspace, onWorkspaceApplied, onWorkspaceLoaded, onBusyChange }: FlyCodePanelProps) {
  const [status, setStatus] = useState<FlyCodeStatus | null>(null);
  const [workspace, setWorkspace] = useState<FlyWorkspaceManifest | null>(null);
  const [proposals, setProposals] = useState<FlyPatchProposal[]>([]);
  const [selected, setSelected] = useState<FlyPatchProposal | null>(null);
  const [tests, setTests] = useState<FlyRepositoryTest[]>([]);
  const [testProfile, setTestProfile] = useState<FlyTestOptions["profile"]>("python_unittest");
  const [caseManifestPath, setCaseManifestPath] = useState("");
  const [instruction, setInstruction] = useState("");
  const [reviewed, setReviewed] = useState(false);
  const [replaceLocal, setReplaceLocal] = useState(false);
  const [panelBusy, setBusy] = useState("");
  const busy = parentBusy || Boolean(panelBusy);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const scope = useRef(0);
  const readSequence = useRef(0);
  const operation = useRef(false);
  const generationAttempts = useRef(new Map<string, string>());
  const testAttempts = useRef(new Map<string, string>());
  const repairAttempts = useRef(new Map<string, string>());
  const busyCallback = useRef(onBusyChange);
  busyCallback.current = onBusyChange;
  const latest = useRef({ client, projectId, localChanges, editorManifestSha256, workspace, testProfile, caseManifestPath, parentBusy, status, tests, instruction });
  latest.current = { client, projectId, localChanges, editorManifestSha256, workspace, testProfile, caseManifestPath, parentBusy, status, tests, instruction };
  const renderScope = scope.current;

  const refresh = useCallback(async (signal?: AbortSignal) => {
    const epoch = scope.current;
    const sequence = ++readSequence.current;
    const flags = await client.flyCodeStatus(signal);
    if (signal?.aborted || epoch !== scope.current || sequence !== readSequence.current) return;
    setStatus(flags);
    const testRoutesAvailable = repositoryTestProfiles(flags) !== null;
    if (!testRoutesAvailable) setTests([]);
    if (!projectId) return;
    const [saved, patches, runs] = await Promise.all([
      client.flyWorkspace(projectId, signal), client.flyPatchProposals(projectId, signal),
      testRoutesAvailable ? client.flyRepositoryTests(projectId, signal) : null,
    ]);
    if (signal?.aborted || epoch !== scope.current || sequence !== readSequence.current) return;
    setWorkspace(saved);
    setProposals(patches);
    setTests(current => runs ? reconcileTests(current, runs.items) : []);
    setSelected(current => {
      const latest = current && patches.find(item => item.id === current.id);
      if (!current || !latest) return null;
      return { ...current, ...latest, changes: latest.review_sha256 === current.review_sha256 &&
        latest.base_manifest_sha256 === current.base_manifest_sha256 ? current.changes : undefined };
    });
    setReviewed(false);
  }, [client, projectId]);

  useEffect(() => {
    scope.current += 1;
    const controller = new AbortController();
    setStatus(null); setWorkspace(null); setProposals([]); setSelected(null); setTests([]); setReviewed(false); setReplaceLocal(false);
    setError(""); setNotice(""); setInstruction(""); setBusy(""); operation.current = false;
    setTestProfile("python_unittest"); setCaseManifestPath("");
    generationAttempts.current.clear(); testAttempts.current.clear(); repairAttempts.current.clear();
    void refresh(controller.signal).catch(failure => { if (!controller.signal.aborted) setError(message(failure)); });
    return () => { scope.current += 1; readSequence.current += 1; controller.abort(); busyCallback.current(false); };
  }, [refresh]);

  const testProfiles = repositoryTestProfiles(status);
  const pending = testProfiles !== null && tests.some(activeTest);
  useEffect(() => {
    if (!projectId || !pending) return;
    const controller = new AbortController();
    const epoch = scope.current;
    let reading = false;
    const timer = globalThis.setInterval(() => {
      if (reading || operation.current || repositoryTestProfiles(latest.current.status) === null) return;
      reading = true;
      const sequence = ++readSequence.current;
      void client.flyRepositoryTests(projectId, controller.signal).then(value => {
        if (!controller.signal.aborted && epoch === scope.current && sequence === readSequence.current) {
          setTests(current => reconcileTests(current, value.items));
        }
      }).catch(failure => { if (!controller.signal.aborted) setError(message(failure)); }).finally(() => { reading = false; });
    }, 1500);
    return () => { controller.abort(); globalThis.clearInterval(timer); };
  }, [client, projectId, pending]);

  async function perform(label: string, action: (current: () => boolean) => Promise<void>) {
    if (parentBusy || latest.current.parentBusy || operation.current || renderScope !== scope.current ||
      latest.current.client !== client || latest.current.projectId !== projectId) return;
    operation.current = true;
    const epoch = scope.current;
    readSequence.current += 1;
    setBusy(label); setError(""); setNotice(""); busyCallback.current(true);
    const current = () => scope.current === epoch && latest.current.client === client && latest.current.projectId === projectId;
    try { await action(current); }
    catch (failure) { if (current()) setError(message(failure)); }
    finally {
      if (current()) { operation.current = false; setBusy(""); busyCallback.current(false); }
    }
  }

  function rememberProposal(proposal: FlyPatchProposal) {
    setSelected(proposal); setReviewed(false);
    setProposals(current => [proposal, ...current.filter(item => item.id !== proposal.id)]);
  }

  function generate() {
    if (!workspace || !status?.generation_enabled || localChanges || editorManifestSha256 !== workspace.sha256 || instruction.trim().length < 5) return;
    const sameSnapshot = () => {
      const live = latest.current;
      return live.client === client && live.projectId === projectId && !live.localChanges &&
        !live.parentBusy && live.status?.generation_enabled && live.instruction.trim() === instruction.trim() &&
        live.editorManifestSha256 === workspace.sha256 && live.workspace?.project_id === projectId &&
        live.workspace.revision === workspace.revision && live.workspace.sha256 === workspace.sha256;
    };
    if (renderScope !== scope.current || operation.current || !sameSnapshot()) return;
    const fingerprint = JSON.stringify([projectId, workspace.revision, workspace.sha256, instruction.trim()]);
    if (!generationAttempts.current.has(fingerprint)) generationAttempts.current.set(fingerprint, "fly-patch-" + crypto.randomUUID());
    const key = generationAttempts.current.get(fingerprint)!;
    return perform("generate", async current => {
      if (!current() || !sameSnapshot()) return;
      try {
        const proposal = await client.generateFlyPatch(projectId, workspace.revision, instruction.trim(), key);
        if (current() && sameSnapshot()) { rememberProposal(proposal); setNotice("Proposal ready. Review every file before approving."); }
      } catch (failure) {
        if (current() && sameSnapshot()) throw failure;
      }
    });
  }

  const matching = selected && workspace && selected.base_revision === workspace.revision && selected.base_manifest_sha256 === workspace.sha256;
  const exactDiffs = Boolean(selected?.changes?.length && selected.changes.length === selected.file_summaries.length &&
    selected.file_summaries.every(file => selected.changes!.filter(change => change.path === file.path && change.operation === file.operation &&
      change.before_sha256 === file.before_sha256 && change.after_sha256 === file.after_sha256).length === 1));
  const reviewable = Boolean(status?.generation_enabled && selected?.state === "unreviewed" && matching && exactDiffs && unexpired(selected.expires_at));
  const approved = Boolean(reviewable && selected?.review?.decision === "approve" && !selected.review.revoked_at &&
    selected.review.review_sha256 === selected.review_sha256 && unexpired(selected.review.expires_at));
  const mutable = Boolean(projectId && workspace && status?.generation_enabled && !busy);
  const sameEditorSnapshot = Boolean(workspace?.revision && workspace.project_id === projectId && editorManifestSha256 === workspace.sha256 && !localChanges);
  const testEnabled = Boolean(status?.repository_execution_enabled && testProfiles?.includes(testProfile));
  const casePreview = functionalPreview(workspace, caseManifestPath);
  const caseSelectionReady = testProfile === "python_unittest" || Boolean(casePreview);

  function review(decision: "approve" | "reject") {
    if (!selected || !reviewable || !sameEditorSnapshot || (decision === "approve" && !reviewed)) return;
    return perform("review", async current => {
      const updated = await client.reviewFlyPatch(projectId, selected.id, selected.review_sha256, decision);
      if (current()) { rememberProposal({ ...selected, ...updated }); setNotice(decision === "approve" ? "Approved. Apply separately to update your private workspace." : "Proposal rejected."); }
    });
  }

  function apply() {
    if (!selected || !approved || !sameEditorSnapshot) return;
    return perform("apply", async current => {
      const saved = await client.applyFlyPatch(projectId, selected.id, selected.review_sha256);
      if (!current()) return;
      if (saved.application && (saved.application.proposal_id !== selected.id || saved.application.review_sha256 !== selected.review_sha256)) {
        throw new Error("The application receipt does not match the reviewed proposal. Local files were kept.");
      }
      await onWorkspaceApplied(saved);
      if (!current()) return;
      setWorkspace(saved);
      const appliedRevision = saved.application?.applied_revision ?? saved.revision;
      rememberProposal({ ...selected, state: "applied", applied_revision: appliedRevision,
        applied_manifest_sha256: saved.application?.applied_manifest_sha256 ?? saved.sha256 });
      setNotice("Applied at private Fly revision " + appliedRevision + "." + (saved.revision !== appliedRevision ? " Loaded current revision " + saved.revision + "." : "") + " GitHub source is unchanged.");
    });
  }

  function runTests() {
    if (!workspace || !testEnabled || !caseSelectionReady || !sameEditorSnapshot || pending || parentBusy || latest.current.parentBusy ||
      operation.current || renderScope !== scope.current || latest.current.client !== client || latest.current.projectId !== projectId) return;
    const sameSnapshot = () => {
      const live = latest.current;
      const liveFile = live.workspace?.files.find(item => item.path === caseManifestPath);
      return !live.localChanges && live.testProfile === testProfile && live.editorManifestSha256 === workspace.sha256 &&
        live.workspace?.project_id === projectId && live.workspace.revision === workspace.revision && live.workspace.sha256 === workspace.sha256 &&
        (testProfile === "python_unittest" || (live.caseManifestPath === caseManifestPath && Boolean(casePreview) &&
          liveFile?.version_id === casePreview?.file.version_id && liveFile?.sha256 === casePreview?.file.sha256));
    };
    if (!sameSnapshot() || latest.current.tests.some(activeTest) || !latest.current.status?.repository_execution_enabled ||
      !repositoryTestProfiles(latest.current.status)?.includes(testProfile)) return;
    const patch = proposals.find(item => item.state === "applied" && item.applied_revision === workspace.revision && item.applied_manifest_sha256 === workspace.sha256);
    const options: FlyTestOptions = testProfile === "python_stdio_v1"
      ? { profile: testProfile, case_manifest_path: caseManifestPath } : { profile: testProfile };
    const fingerprint = JSON.stringify([projectId, workspace.revision, workspace.sha256, patch?.id ?? null, options.profile,
      options.case_manifest_path ?? null, testProfile === "python_stdio_v1" ? casePreview?.file.version_id : null,
      testProfile === "python_stdio_v1" ? casePreview?.file.sha256 : null]);
    if (!testAttempts.current.has(fingerprint)) testAttempts.current.set(fingerprint, "fly-test-" + crypto.randomUUID());
    const key = testAttempts.current.get(fingerprint)!;
    return perform("tests", async current => {
      if (!current() || !sameSnapshot()) return;
      let response: Awaited<ReturnType<typeof client.runFlyRepositoryTests>>;
      try {
        response = await client.runFlyRepositoryTests(projectId, workspace.revision, key, patch?.id, options);
      } catch (failure) {
        if (current() && sameSnapshot()) throw failure;
        return;
      }
      if (!current() || !sameSnapshot()) return;
      const receipt = response.execution;
      const plan = receipt.stdio_plan;
      if (receipt.kind !== "repository_test" || receipt.fly_project_id !== projectId || receipt.fly_workspace_revision !== workspace.revision ||
        receipt.fly_manifest_sha256 !== workspace.sha256 || (patch && receipt.fly_patch_proposal_id !== patch.id) ||
        typeof response.session_id !== "string" || !response.session_id || admittedProfile(receipt) !== testProfile ||
        (testProfile === "python_stdio_v1" && (!validStdioPlan(plan) || !casePreview ||
          plan.case_manifest_path !== caseManifestPath || plan.case_manifest_sha256 !== casePreview.file.sha256 ||
          plan.case_manifest_version_id !== casePreview.file.version_id || plan.entrypoint !== casePreview.entrypoint ||
          plan.declared_cases !== casePreview.count || plan.case_ids.some((id, index) => id !== casePreview.caseIds[index])))) {
        throw new Error("The test admission does not match the selected profile, case file and saved workspace. Refresh status before continuing.");
      }
      setTests(items => [receipt, ...items.filter(item => item.id !== receipt.id)]);
      testAttempts.current.delete(fingerprint);
      setNotice("Repository tests queued for the exact saved workspace.");
    });
  }

  function repair(test: FlyRepositoryTest) {
    if (!testProfiles || !status?.automated_repair_enabled || !sameEditorSnapshot || test.state !== "failed" || !workspace ||
      test.fly_workspace_revision !== workspace.revision || test.fly_manifest_sha256 !== workspace.sha256) return;
    const sameSnapshot = () => {
      const live = latest.current;
      return live.client === client && live.projectId === projectId && !live.localChanges &&
        !live.parentBusy && repositoryTestProfiles(live.status) !== null && live.status?.automated_repair_enabled && live.editorManifestSha256 === workspace.sha256 &&
        live.workspace?.project_id === projectId && live.workspace.revision === workspace.revision && live.workspace.sha256 === workspace.sha256 &&
        live.tests.some(item => item.id === test.id && item.state === "failed" && item.fly_project_id === projectId &&
          item.fly_workspace_revision === workspace.revision && item.fly_manifest_sha256 === workspace.sha256);
    };
    if (renderScope !== scope.current || operation.current || !sameSnapshot()) return;
    if (!repairAttempts.current.has(test.id)) repairAttempts.current.set(test.id, "fly-repair-" + crypto.randomUUID());
    const key = repairAttempts.current.get(test.id)!;
    return perform("repair", async current => {
      if (!current() || !sameSnapshot()) return;
      try {
        const proposal = await client.generateFlyRepair(projectId, test.id, key);
        if (current() && sameSnapshot()) { rememberProposal(proposal); setNotice("Repair proposal ready. It requires a fresh review and separate application."); }
      } catch (failure) {
        if (current() && sameSnapshot()) throw failure;
      }
    });
  }

  return <section className="rukh-fly-code-panel" aria-label="Fly repository workflow">
    <header><div><h3>Repository changes &amp; tests</h3><p>Review a proposed change, apply it privately, then test the saved snapshot.</p></div>
      <button type="button" disabled={Boolean(busy)} onClick={() => perform("refresh", async current => { await refresh(); if (current()) setNotice("Status refreshed. Local files were kept."); })}>Refresh status</button>
    </header>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!projectId ? <p>Choose a project with a connected repository to use this workflow.</p> : <>
      {!status?.generation_enabled && <p>Repository changes are unavailable in this environment.</p>}
      {localChanges && <p role="status">Your local changes are kept. Sync them before generating, applying, or testing a proposal.</p>}
      {workspace?.revision && !localChanges && !sameEditorSnapshot && <p role="status">The saved workspace differs from the editor. Load the saved workspace or sync your intended files first.</p>}
      {localChanges && <label><input type="checkbox" aria-label="Replace local files with saved workspace" checked={replaceLocal} disabled={Boolean(busy)}
        onChange={event => setReplaceLocal(event.target.checked)} /> Replace local editor files when I choose Load saved workspace.</label>}
      <div className="rukh-fly-code-actions">
        <button type="button" disabled={!mutable} onClick={() => perform("sync", async current => {
          if (!workspace) return;
          const saved = await syncWorkspace(workspace);
          if (current()) { setWorkspace(saved); setReviewed(false); setNotice("Saved the exact workspace snapshot."); }
        })}>Sync workspace</button>
        <button type="button" disabled={Boolean(busy) || !workspace?.revision || (localChanges && !replaceLocal)} onClick={() => perform("load", async current => {
          const saved = await client.flyWorkspace(projectId);
          if (current()) {
            await onWorkspaceLoaded(saved);
            if (current()) { setWorkspace(saved); setReplaceLocal(false); setNotice("Loaded the saved workspace."); }
          }
        })}>Load saved workspace</button>
      </div>
      {workspace?.revision ? <details className="rukh-fly-code-digests"><summary>Saved revision {workspace.revision} · {workspace.files.length} files</summary>
        <p>{workspace.repository} · {workspace.branch}</p><p>GitHub commit <code>{workspace.commit_sha}</code></p><p>Workspace SHA-256 <code>{workspace.sha256}</code></p>
      </details> : <p>Import repository files and sync a workspace snapshot to begin.</p>}
      <label className="rukh-fly-code-instruction">Describe repository changes
        <textarea aria-label="Describe repository changes" dir="auto" rows={3} maxLength={12000} value={instruction} disabled={Boolean(busy)} onChange={event => setInstruction(event.target.value)} />
      </label>
      <button type="button" disabled={!mutable || !sameEditorSnapshot || instruction.trim().length < 5} onClick={generate}>Generate proposal</button>
      {proposals.length > 0 && <ul className="rukh-fly-code-proposals" aria-label="Repository proposals">{proposals.map(item => <li key={item.id}>
        <span dir="auto">{item.summary || "Proposal"} · {item.state}{item.repair_attempt ? ` · Repair ${item.repair_attempt}` : ""}</span>
        <button type="button" disabled={Boolean(busy)} onClick={() => perform("proposal", async current => {
          const detail = await client.flyPatchProposal(projectId, item.id);
          if (current()) rememberProposal(detail);
        })}>Review proposal</button>
      </li>)}</ul>}
      {selected && <section className="rukh-fly-code-review" aria-label="Exact patch review">
        <h4 dir="auto">{selected.summary}</h4>
        <p>Review SHA-256 <code>{selected.review_sha256}</code></p>
        <p>Base workspace <code>{selected.base_manifest_sha256}</code> · revision {selected.base_revision}</p>
        {selected.state === "applied" && <p>Applied revision {selected.applied_revision} · <code>{selected.applied_manifest_sha256}</code></p>}
        {selected.changes?.map(change => <article key={change.path}>
          <h5>{change.operation} · {change.path}</h5><p dir="auto">{change.rationale}</p>
          <pre aria-label={`Exact diff for ${change.path}`}>{change.diff}</pre>
        </article>)}
        {selected.state === "unreviewed" && !matching && <p role="alert">This proposal is stale. Refresh status and generate a proposal for the current workspace.</p>}
        {selected.state === "unreviewed" && !selected.changes?.length && <p>The exact patch is unavailable. It cannot be approved.</p>}
        <label><input type="checkbox" aria-label="I reviewed every file diff" checked={reviewed} disabled={!reviewable || Boolean(busy) || !sameEditorSnapshot}
          onChange={event => setReviewed(event.target.checked)} /> I reviewed every file diff and this exact digest.</label>
        <div className="rukh-fly-code-actions">
          <button type="button" disabled={!reviewable || !reviewed || approved || Boolean(busy) || !sameEditorSnapshot} onClick={() => review("approve")}>Approve exact diff</button>
          <button type="button" disabled={!reviewable || approved || Boolean(busy) || !sameEditorSnapshot} onClick={() => review("reject")}>Reject proposal</button>
          <button type="button" disabled={!approved || Boolean(busy) || !sameEditorSnapshot} onClick={apply}>Apply to Fly workspace</button>
        </div>
        <p>Apply updates this private Fly workspace. It does not push changes to GitHub.</p>
      </section>}
      <section className="rukh-fly-code-tests" aria-label="Repository tests">
        <h4>Python tests</h4>
        <label>Test profile <select aria-label="Repository test profile" value={testProfile} disabled={Boolean(busy) || pending}
          onChange={event => { if (event.target.value === "python_unittest" || event.target.value === "python_stdio_v1") setTestProfile(event.target.value); }}>
          <option value="python_unittest">Repository unittest diagnostics</option>
          {testProfiles?.includes("python_stdio_v1") && <option value="python_stdio_v1">Python stdin/stdout cases</option>}
        </select></label>
        {testProfile === "python_unittest" ? <>
          <p>Runs the saved Python test files with the standard library. Project dependencies are not installed.</p>
          <p>Results are unverified reports from the repository's test process.</p>
        </> : <>
          <p>Choose reviewed inputs and exact expected outputs. Each case runs the saved Python program separately.</p>
          <label>Case file <select aria-label="Functional case file" value={caseManifestPath} disabled={Boolean(busy) || pending}
            onChange={event => setCaseManifestPath(event.target.value)}>
            <option value="">Choose a JSON case file</option>
            {workspace?.files.filter(file => file.path.endsWith(".json")).map(file => <option key={file.path} value={file.path}>{file.path}</option>)}
          </select></label>
          {casePreview ? <>
            <p>{casePreview.count} declared cases · Python program {casePreview.entrypoint}</p>
            <details open><summary>Review inputs and expected outputs</summary><pre aria-label="Reviewed case file" dir="auto">{casePreview.file.content}</pre></details>
            <p>Case-file SHA-256 <code>{casePreview.file.sha256}</code></p>
          </> : <p>Select a valid case file with 1–8 cases and a Python program in this workspace.</p>}
        </>}
        {!testEnabled && <p>Repository tests are unavailable in this environment.</p>}
        <button type="button" disabled={!testEnabled || !caseSelectionReady || !sameEditorSnapshot || Boolean(busy) || pending} onClick={runTests}>
          {testProfile === "python_stdio_v1" ? "Run reviewed cases" : "Run repository tests"}</button>
        {testProfiles !== null && tests.map(item => <article key={item.id} className="rukh-fly-code-test-result">
          <header><strong>{flyTestState(item)}</strong><span>{admittedProfile(item) ?? "Unavailable profile"}</span></header>
          <p>Tested revision {item.fly_workspace_revision} · <code>{item.fly_manifest_sha256}</code></p>
          {item.result.repository_test && <p>{verifiedFunctionalResult(item) ? "Verified cases: " : "Reported counts: "}{item.result.repository_test.tests_run} tests · {item.result.repository_test.failures} failures · {item.result.repository_test.errors} errors · {item.result.repository_test.skipped} skipped</p>}
          {item.result.repository_test?.case_manifest_sha256 && <p>Case-file SHA-256 <code>{item.result.repository_test.case_manifest_sha256}</code></p>}
          {item.finished_at && <p>Finished {item.finished_at}</p>}
          {item.result.exit_code !== undefined && <p>Exit status: {item.result.exit_code}</p>}
          {item.error_code && <p role="status">{item.error_code}</p>}
          {activeTest(item) && <button type="button" disabled={Boolean(busy)} onClick={() => perform("cancel", async current => {
            if (repositoryTestProfiles(latest.current.status) === null) return;
            const cancelled = await client.cancelFlyRepositoryTest(projectId, item.id);
            if (current()) setTests(items => items.map(value => value.id === item.id ? cancelled : value));
          })}>Cancel tests</button>}
          {item.state === "failed" && <button type="button" disabled={!status?.automated_repair_enabled || Boolean(busy) || !sameEditorSnapshot ||
            item.fly_workspace_revision !== workspace?.revision || item.fly_manifest_sha256 !== workspace.sha256}
            onClick={() => repair(item)}>Generate repair proposal</button>}
          {(item.result.stdout || item.result.stderr) && <details><summary>Test diagnostics · untrusted output</summary><pre>{[item.result.stdout, item.result.stderr].filter(Boolean).join("\n")}</pre></details>}
          {(item.result.stdout_sha256 || item.result.stderr_sha256) && <details className="rukh-fly-code-digests"><summary>Diagnostic hashes</summary>
            <p>stdout <code>{item.result.stdout_sha256}</code></p><p>stderr <code>{item.result.stderr_sha256}</code></p>
          </details>}
        </article>)}
      </section>
    </>}
  </section>;
}
