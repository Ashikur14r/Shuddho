import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestInstance, type ReactTestRenderer } from "react-test-renderer";
import FlyCodePanel, { flyTestState, type FlyCodePanelProps } from "./FlyCodePanel";
import type { CoworkerClient, FlyCodeStatus, FlyPatchProposal, FlyRepositoryTest, FlyWorkspaceManifest } from "./client";

const projectId = "00000000-0000-4000-8000-000000000001";
const sessionId = "00000000-0000-4000-8000-000000000004";
const digest = "a".repeat(64);
const future = "2099-01-01T00:00:00Z";
const manifest: FlyWorkspaceManifest = { project_id: projectId, revision: 1, sha256: digest,
  repository: "acme/demo", branch: "main", commit_sha: "b".repeat(40), files: [] };
const proposal: FlyPatchProposal = {
  id: "00000000-0000-4000-8000-000000000002", state: "unreviewed", summary: "Repair বাংলা arithmetic", base_revision: 1,
  base_manifest_sha256: digest, review_sha256: "c".repeat(64), file_summaries: [{ path: "src/add.py", operation: "update", rationale: "Correct result",
    before_sha256: "d".repeat(64), after_sha256: "e".repeat(64), after_byte_size: 11 }], repair_of_execution_id: null,
  repair_attempt: 0, review: null, created_at: "2026-01-01T00:00:00Z", expires_at: future, applied_revision: null,
  changes: [{ path: "src/add.py", operation: "update", rationale: "Correct result", before_sha256: "d".repeat(64),
    after_sha256: "e".repeat(64), diff: "--- a/src/add.py\n+++ b/src/add.py\n-return a-b\n+return a+b\n" }],
};
const testRun: FlyRepositoryTest = {
  id: "00000000-0000-4000-8000-000000000003",
  kind: "repository_test", sequence: 1, source_sha256: "f".repeat(64), source_bytes: 100,
  state: "failed", error_code: null, attempts: 1, created_at: "2026-01-01T00:00:00Z", started_at: null, finished_at: future,
  fly_project_id: projectId, fly_workspace_revision: 1, fly_manifest_sha256: digest, fly_patch_proposal_id: null,
  result: { exit_code: 1, stdout: "", stderr: "Assertion failed", stdout_sha256: "1".repeat(64), stderr_sha256: "2".repeat(64),
    repository_test: { version: 1, profile: "python_unittest", tests_run: 1, failures: 1, errors: 0, skipped: 0, outcome: "failed" } },
};

function fixture() {
  const calls = { approvals: [] as string[], applies: [] as string[], generations: [] as string[], repairs: [] as string[], tests: [] as string[] };
  const client = {
    flyCodeStatus: async (): Promise<FlyCodeStatus> => ({ generation_enabled: true, repository_execution_enabled: true, automated_repair_enabled: true,
      github_write_enabled: false, max_workspace_files: 12, max_workspace_bytes: 524288, max_patch_files: 8, supported_test_profiles: ["python_unittest"] }),
    flyWorkspace: async (_id?: string, _signal?: AbortSignal) => structuredClone(manifest),
    flyPatchProposals: async () => [structuredClone(proposal)],
    flyPatchProposal: async () => structuredClone(proposal),
    flyRepositoryTests: async () => ({ items: [] as FlyRepositoryTest[] }),
    generateFlyPatch: async (_project: string, _revision: number, _instruction: string, key: string) => {
      calls.generations.push(key); return structuredClone(proposal);
    },
    reviewFlyPatch: async (_project: string, _proposal: string, sha: string) => {
      calls.approvals.push(sha);
      return { ...structuredClone(proposal), review: { decision: "approve" as const, review_sha256: sha, expires_at: future, revoked_at: null } };
    },
    applyFlyPatch: async (_project: string, _proposal: string, sha: string) => {
      calls.applies.push(sha); return { ...structuredClone(manifest), revision: 2, sha256: "3".repeat(64) };
    },
    runFlyRepositoryTests: async (_project: string, _revision: number, key: string, _proposal?: string,
      _options?: { profile: string; case_manifest_path?: string }) => {
      calls.tests.push(key); return { session_id: sessionId, execution: { ...structuredClone(testRun), state: "prepared" as const } };
    },
    cancelFlyRepositoryTest: async () => ({ ...structuredClone(testRun), state: "cancelled" as const }),
    generateFlyRepair: async (_project: string, _execution: string, key: string) => {
      calls.repairs.push(key); return { ...structuredClone(proposal), id: "00000000-0000-4000-8000-000000000005", repair_attempt: 1, repair_of_execution_id: testRun.id };
    },
  };
  return { calls, client, applied: [] as FlyWorkspaceManifest[], loaded: [] as FlyWorkspaceManifest[], synced: [] as number[] };
}
function button(root: ReactTestInstance, label: string) {
  const found = root.findAllByType("button").find(item => item.children.some(child => child === label));
  assert.ok(found, `Missing ${label} button`);
  return found;
}
function text(tree: ReactTestRenderer) { return JSON.stringify(tree.toJSON()); }
async function click(tree: ReactTestRenderer, label: string) {
  const node = button(tree.root, label);
  assert.equal(Boolean(node.props.disabled), false, `${label} must be enabled`);
  await act(async () => { await node.props.onClick(); });
}
async function mounted(run: (tree: ReactTestRenderer, data: ReturnType<typeof fixture>) => Promise<void>, configure?: (data: ReturnType<typeof fixture>) => void, localChanges = false, parentBusy = false) {
  const data = fixture(); configure?.(data);
  let tree!: ReactTestRenderer;
  try {
    await act(async () => { tree = create(<FlyCodePanel client={data.client as unknown as CoworkerClient} projectId={projectId}
      localChanges={localChanges} parentBusy={parentBusy} editorManifestSha256={digest} syncWorkspace={async current => { data.synced.push(current.revision); return current; }}
      onWorkspaceApplied={value => { data.applied.push(value); }} onWorkspaceLoaded={value => { data.loaded.push(value); }} onBusyChange={() => undefined} />); });
    await run(tree, data);
  } finally { if (tree) await act(async () => tree.unmount()); }
}

test("Fly shows every exact server diff and separates review from private application", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Review proposal");
    assert.ok(text(tree).includes(proposal.review_sha256));
    assert.ok(text(tree).includes("src/add.py"));
    assert.ok(text(tree).includes("return a+b"));
    assert.equal(button(tree.root, "Approve exact diff").props.disabled, true);
    await act(async () => tree.root.findByProps({ "aria-label": "I reviewed every file diff" }).props.onChange({ target: { checked: true } }));
    await click(tree, "Approve exact diff");
    assert.deepEqual(data.calls.approvals, [proposal.review_sha256]);
    assert.deepEqual(data.calls.applies, []);
    assert.deepEqual(data.applied, []);
    await click(tree, "Apply to Fly workspace");
    assert.deepEqual(data.calls.applies, [proposal.review_sha256]);
    assert.equal(data.applied[0].revision, 2);
  });
});

test("Fly preserves compatible patch workflows against a pre-repository-tests API", async () => {
  let testListReads = 0;
  await mounted(async (tree, data) => {
    assert.equal(testListReads, 0, "the stale API must not receive its missing test-list route");
    assert.equal(button(tree.root, "Sync workspace").props.disabled, false);
    await click(tree, "Review proposal");
    assert.ok(text(tree).includes(proposal.review_sha256));
    assert.equal(button(tree.root, "Run repository tests").props.disabled, true);
    assert.ok(text(tree).includes("Repository tests are unavailable"));
    assert.deepEqual(data.calls.tests, []);
    assert.deepEqual(data.calls.repairs, []);
  }, data => {
    const matchingStatus = data.client.flyCodeStatus;
    data.client.flyCodeStatus = async () => {
      // The deployed legacy API advertises flags but lacks the profile list
      // and all five scoped repository-test routes.
      const { supported_test_profiles: _missing, ...legacy } = await matchingStatus();
      return legacy;
    };
    data.client.flyRepositoryTests = async () => {
      testListReads++;
      throw new Error("Legacy backend has no repository test list");
    };
  });
});

test("Fly reads existing test history when the API advertises test routes but execution is disabled", async () => {
  let testListReads = 0;
  await mounted(async (tree) => {
    assert.equal(testListReads, 1);
    assert.ok(text(tree).includes(testRun.fly_manifest_sha256));
    assert.equal(button(tree.root, "Run repository tests").props.disabled, true);
    await click(tree, "Review proposal");
    assert.ok(text(tree).includes(proposal.review_sha256));
  }, data => {
    const matchingStatus = data.client.flyCodeStatus;
    data.client.flyCodeStatus = async () => ({ ...await matchingStatus(), repository_execution_enabled: false });
    data.client.flyRepositoryTests = async () => {
      testListReads++;
      return { items: [structuredClone(testRun)] };
    };
  });
});

test("Fly prevents a captured cancellation after refreshing against an older API", async () => {
  let cancelled = 0;
  let testListReads = 0;
  await mounted(async (tree, data) => {
    const cancel = button(tree.root, "Cancel tests").props.onClick;
    const status = await data.client.flyCodeStatus();
    const { supported_test_profiles: _missing, ...legacy } = status;
    data.client.flyCodeStatus = async () => legacy;
    await click(tree, "Refresh status");
    assert.equal(testListReads, 1);
    assert.equal(button(tree.root, "Run repository tests").props.disabled, true);
    assert.ok(!text(tree).includes("Cancel tests"));
    await act(async () => { await cancel(); });
    assert.equal(cancelled, 0);
  }, data => {
    data.client.flyRepositoryTests = async () => {
      testListReads++;
      return { items: [{ ...structuredClone(testRun), state: "running" }] };
    };
    data.client.cancelFlyRepositoryTest = async () => {
      cancelled++;
      return { ...structuredClone(testRun), state: "cancelled" };
    };
  });
});

test("Fly keeps local edits on a stale apply and offers a read-only refresh", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Review proposal");
    await act(async () => tree.root.findByProps({ "aria-label": "I reviewed every file diff" }).props.onChange({ target: { checked: true } }));
    await click(tree, "Approve exact diff");
    await click(tree, "Apply to Fly workspace");
    assert.ok(text(tree).includes("workspace changed"));
    assert.deepEqual(data.applied, []);
    assert.deepEqual(data.loaded, []);
    await click(tree, "Refresh status");
    assert.deepEqual(data.loaded, []);
  }, data => { data.client.applyFlyPatch = async () => { throw new Error("The workspace changed. Local changes were kept."); }; });
});

test("Fly retries lost-response generation with the original payload key", async () => {
  await mounted(async (tree, data) => {
    await act(async () => tree.root.findByProps({ "aria-label": "Describe repository changes" }).props.onChange({ target: { value: "Repair the arithmetic" } }));
    await click(tree, "Generate proposal");
    await click(tree, "Generate proposal");
    assert.equal(data.calls.generations.length, 2);
    assert.equal(data.calls.generations[0], data.calls.generations[1]);
  }, data => { data.client.generateFlyPatch = async (_p, _r, _i, key) => {
    data.calls.generations.push(key);
    if (data.calls.generations.length === 1) throw new Error("response lost after commit");
    return structuredClone(proposal);
  }; });
});

test("Fly preserves an uncertain generation key across instruction changes", async () => {
  await mounted(async (tree, data) => {
    const enter = async (value: string) => {
      await act(async () => tree.root.findByProps({ "aria-label": "Describe repository changes" }).props.onChange({ target: { value } }));
      await click(tree, "Generate proposal");
    };
    await enter("বাংলা arithmetic repair A");
    assert.ok(text(tree).includes("response lost after commit"));
    await enter("Repair arithmetic B");
    await enter("বাংলা arithmetic repair A");
    assert.equal(data.calls.generations.length, 3);
    assert.notEqual(data.calls.generations[0], data.calls.generations[1]);
    assert.equal(data.calls.generations[0], data.calls.generations[2]);
    assert.equal(new Set(data.calls.generations).size, 2);
  }, data => { data.client.generateFlyPatch = async (_p, _r, _i, key) => {
    data.calls.generations.push(key);
    if (data.calls.generations.length === 1) throw new Error("response lost after commit");
    return structuredClone(proposal);
  }; });
});

test("Fly disabled capabilities and unsaved source block new mutations", async () => {
  await mounted(async (tree, data) => {
    assert.equal(button(tree.root, "Sync workspace").props.disabled, true);
    assert.equal(button(tree.root, "Generate proposal").props.disabled, true);
    assert.equal(button(tree.root, "Run repository tests").props.disabled, true);
    assert.equal(button(tree.root, "Load saved workspace").props.disabled, true);
    assert.deepEqual(data.calls.approvals, []);
  }, data => { data.client.flyCodeStatus = async () => ({ generation_enabled: false, repository_execution_enabled: false,
    automated_repair_enabled: false, github_write_enabled: false, max_workspace_files: 12, max_workspace_bytes: 524288, max_patch_files: 8,
    supported_test_profiles: ["python_unittest"] }); }, true);
});

test("Fly blocks panel actions while a parent editor operation is active", async () => {
  await mounted(async (tree, data) => {
    for (const label of ["Refresh status", "Sync workspace", "Load saved workspace", "Review proposal", "Run repository tests"]) {
      const control = button(tree.root, label);
      assert.equal(control.props.disabled, true, `${label} must respect the editor operation`);
      // Queued callbacks must remain guarded even when the browser disables their controls.
      await act(async () => { await control.props.onClick(); });
    }
    assert.deepEqual(data.synced, []);
    assert.deepEqual(data.loaded, []);
    assert.deepEqual(data.calls.tests, []);
    assert.equal(tree.root.findAllByProps({ "aria-label": "Exact patch review" }).length, 0);
  }, undefined, false, true);
});

test("Fly never shows a pass for zero tests even if the response says succeeded", async () => {
  await mounted(async (tree) => {
    assert.ok(text(tree).includes("Unavailable"));
    assert.ok(!text(tree).includes('"Passed"'));
    assert.ok(text(tree).includes(testRun.fly_manifest_sha256));
  }, data => { data.client.flyRepositoryTests = async () => ({ items: [{ ...structuredClone(testRun), state: "succeeded",
    result: { exit_code: 0, repository_test: { version: 1, profile: "python_unittest", tests_run: 0, failures: 0, errors: 0, skipped: 0, outcome: "passed" } } }] }); });
});

test("Fly presents positive framework results and counts as unverified reports", async () => {
  await mounted(async tree => {
    assert.ok(text(tree).includes("Completed — unverified"));
    assert.ok(text(tree).includes("Reported counts: "));
    assert.ok(!text(tree).includes('"Passed"'));
  }, data => { data.client.flyRepositoryTests = async () => ({ items: [{ ...structuredClone(testRun), state: "succeeded",
    result: { exit_code: 0, test_result_verified: false, test_evidence_trust: "untrusted_framework_report",
      repository_test: { version: 1, profile: "python_unittest", tests_run: 2, failures: 0, errors: 0, skipped: 0, outcome: "passed" } } }] }); });
});

test("Fly repair creates a fresh unapproved proposal and exposes diagnostics as data", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Generate repair proposal");
    assert.equal(data.calls.repairs.length, 1);
    assert.deepEqual(data.calls.approvals, []);
    assert.deepEqual(data.calls.applies, []);
    assert.equal(button(tree.root, "Approve exact diff").props.disabled, true);
    assert.ok(text(tree).includes("Assertion failed"));
    assert.ok(text(tree).includes("2".repeat(64)));
  }, data => { data.client.flyRepositoryTests = async () => ({ items: [structuredClone(testRun)] }); });
});

test("Fly drops old diffs if a refreshed proposal digest changes", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Review proposal");
    data.client.flyPatchProposals = async () => [{ ...structuredClone(proposal), review_sha256: "9".repeat(64), changes: undefined }];
    await click(tree, "Refresh status");
    assert.equal(tree.root.findByProps({ "aria-label": "I reviewed every file diff" }).props.disabled, true);
    assert.ok(!text(tree).includes("return a+b"));
    assert.deepEqual(data.calls.approvals, []);
  });
});

test("Fly apply replay reports the immutable receipt even when the current workspace advanced", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Review proposal");
    await act(async () => tree.root.findByProps({ "aria-label": "I reviewed every file diff" }).props.onChange({ target: { checked: true } }));
    await click(tree, "Approve exact diff");
    await click(tree, "Apply to Fly workspace");
    assert.equal(data.applied[0].revision, 3);
    assert.ok(text(tree).includes("Applied at private Fly revision 2"));
    assert.ok(text(tree).includes("Loaded current revision 3"));
    assert.ok(text(tree).includes("4".repeat(64)), "original applied digest remains inspectable");
  }, data => { data.client.applyFlyPatch = async () => ({ ...structuredClone(manifest), revision: 3, sha256: "5".repeat(64),
    application: { proposal_id: proposal.id, review_sha256: proposal.review_sha256, applied_revision: 2, applied_manifest_sha256: "4".repeat(64) } }); });
});

test("Fly lost-response test admission retries once identity and preserves cancellation against stale reads", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Run repository tests");
    await click(tree, "Run repository tests");
    assert.equal(data.calls.tests.length, 2);
    assert.equal(data.calls.tests[0], data.calls.tests[1]);
    await click(tree, "Cancel tests");
    data.client.flyRepositoryTests = async () => ({ items: [{ ...structuredClone(testRun), state: "prepared" }] });
    await click(tree, "Refresh status");
    assert.ok(text(tree).includes('"Cancelled"'));
    assert.ok(!text(tree).includes('"Queued"'));
  }, data => { data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
    data.calls.tests.push(key);
    if (data.calls.tests.length === 1) throw new Error("response lost after admission");
    return { session_id: sessionId, execution: { ...structuredClone(testRun), state: "prepared" } };
  }; });
});

test("Fly positive framework reports remain unverified and zero tests never display a pass", () => {
  const success = { ...structuredClone(testRun), state: "succeeded" as const, result: { exit_code: 0,
    repository_test: { version: 1, profile: "python_unittest", tests_run: 2, failures: 0, errors: 0, skipped: 0, outcome: "passed" } } };
  assert.equal(flyTestState(success), "Completed — unverified");
  for (const change of [{ tests_run: 0 }, { tests_run: 1.5 }, { skipped: 2 }, { errors: 1 }, { failures: 1 }, { outcome: "incomplete" }, { profile: "node_test" }]) {
    assert.equal(flyTestState({ ...success, result: { ...success.result, repository_test: { ...success.result.repository_test, ...change } } }), "Unavailable");
  }
  assert.equal(flyTestState({ ...success, result: { exit_code: 0 } }), "Unavailable");
  assert.equal(flyTestState({ ...success, result: { ...success.result, exit_code: 1 } }), "Unavailable");
});

const caseContent = JSON.stringify({ version: 1, profile: "python_stdio_v1", entrypoint: "main.py",
  cases: [{ id: "bangla", stdin: "বাংলা\n", expected_stdout: "বাংলা\n" }] }, null, 2);
const caseWorkspace: FlyWorkspaceManifest = { ...manifest, files: [
  { path: "main.py", document_id: "program", version_id: "program-v1", sha256: "5".repeat(64), byte_size: 20,
    origin: null, content: "print(input())\n" },
  { path: "fly-tests.json", document_id: "cases", version_id: "cases-v1", sha256: "6".repeat(64),
    byte_size: new TextEncoder().encode(caseContent).length, origin: null, content: caseContent },
] };
function stdioResult(): FlyRepositoryTest {
  return { ...structuredClone(testRun), test_profile: "python_stdio_v1", stdio_plan: {
    case_manifest_path: "fly-tests.json", case_manifest_sha256: "6".repeat(64), plan_sha256: "7".repeat(64),
    case_manifest_version_id: "cases-v1", entrypoint: "main.py", case_ids: ["bangla"], declared_cases: 1,
  }, state: "succeeded", result: { exit_code: 0,
    executor_contract: "bwrap-python311-stdio-v1", test_result_verified: true,
    test_evidence_trust: "trusted_stdio_supervisor", repository_test: {
      version: 2, profile: "python_stdio_v1", tests_run: 1, declared_cases: 1, failures: 0, errors: 0, skipped: 0, outcome: "passed",
      case_manifest_path: "fly-tests.json", case_manifest_sha256: "6".repeat(64), plan_sha256: "7".repeat(64),
      snapshot_sha256: testRun.source_sha256, attempt: 1, entrypoint: "main.py",
      cases: [{ id: "bangla", exit_code: 0, stdout_bytes: 16,
        stdout_sha256: createHash("sha256").update("বাংলা\n").digest("hex"), stderr_bytes: 0,
        stderr_sha256: createHash("sha256").update("").digest("hex"), elapsed_ms: 10, passed: true }],
    } } } as unknown as FlyRepositoryTest;
}
function functionalFixture(data: ReturnType<typeof fixture>) {
  data.client.flyCodeStatus = async () => ({ generation_enabled: true, repository_execution_enabled: true, automated_repair_enabled: true,
    github_write_enabled: false, max_workspace_files: 12, max_workspace_bytes: 524288, max_patch_files: 8,
    supported_test_profiles: ["python_unittest", "python_stdio_v1"] });
  data.client.flyWorkspace = async () => structuredClone(caseWorkspace);
}
async function selectFunctionalCases(tree: ReactTestRenderer, path = "fly-tests.json") {
  await act(async () => tree.root.findByProps({ "aria-label": "Repository test profile" }).props.onChange({ target: { value: "python_stdio_v1" } }));
  await act(async () => tree.root.findByProps({ "aria-label": "Functional case file" }).props.onChange({ target: { value: path } }));
}

test("Fly explicitly reviews functional case bytes and preserves exact profile identity on retry", async () => {
  const requests: Array<{ key: string; profile?: string; case_manifest_path?: string }> = [];
  await mounted(async tree => {
    await selectFunctionalCases(tree);
    assert.equal(tree.root.findByProps({ "aria-label": "Reviewed case file" }).children.join(""), caseContent);
    assert.ok(text(tree).includes("main.py"));
    assert.ok(text(tree).includes("6".repeat(64)));
    await click(tree, "Run reviewed cases");
    await click(tree, "Run reviewed cases");
    assert.equal(requests.length, 2);
    assert.equal(requests[0].key, requests[1].key);
    assert.deepEqual({ profile: requests[0].profile, case_manifest_path: requests[0].case_manifest_path },
      { profile: "python_stdio_v1", case_manifest_path: "fly-tests.json" });
    await act(async () => tree.root.findByProps({ "aria-label": "Repository test profile" }).props.onChange({ target: { value: "python_unittest" } }));
    await click(tree, "Run repository tests");
    assert.notEqual(requests[2].key, requests[0].key);
    assert.equal(requests[2].case_manifest_path, undefined);
  }, data => {
    functionalFixture(data);
    data.client.runFlyRepositoryTests = async (_project, _revision, key, _proposal, options) => {
      requests.push({ key, ...options });
      throw new Error("response lost after admission");
    };
  });
});

test("Fly requires a positive selected functional case file before admission", async () => {
  await mounted(async (tree, data) => {
    await act(async () => tree.root.findByProps({ "aria-label": "Repository test profile" }).props.onChange({ target: { value: "python_stdio_v1" } }));
    assert.equal(button(tree.root, "Run reviewed cases").props.disabled, true);
    await act(async () => tree.root.findByProps({ "aria-label": "Functional case file" }).props.onChange({ target: { value: "fly-tests.json" } }));
    assert.equal(button(tree.root, "Run reviewed cases").props.disabled, true);
    await act(async () => button(tree.root, "Run reviewed cases").props.onClick());
    assert.deepEqual(data.calls.tests, []);
  }, data => {
    functionalFixture(data);
    data.client.flyWorkspace = async () => ({ ...structuredClone(caseWorkspace), files: caseWorkspace.files.map(file =>
      file.path === "fly-tests.json" ? { ...file, content: JSON.stringify({ version: 1, profile: "python_stdio_v1", entrypoint: "main.py", cases: [] }) } : file) });
  });
});

test("Fly displays a verified functional pass with its original case digest", async () => {
  await mounted(async tree => {
    assert.ok(text(tree).includes('"Passed"'));
    assert.ok(text(tree).includes("Verified cases: "));
    assert.ok(text(tree).includes("6".repeat(64)));
    assert.ok(!text(tree).includes("Completed — unverified"));
  }, data => { functionalFixture(data); data.client.flyRepositoryTests = async () => ({ items: [stdioResult()] }); });
});

test("Fly rejects null functional case rows without throwing", () => {
  const receipt = stdioResult();
  receipt.result.repository_test!.cases = [null] as unknown as NonNullable<typeof receipt.result.repository_test>["cases"];
  assert.equal(flyTestState(receipt), "Unavailable");
});

test("Fly renders failed execution history with malformed functional cases", async () => {
  const receipt = stdioResult();
  receipt.state = "failed";
  receipt.result.exit_code = 1;
  receipt.result.repository_test!.cases = [null] as unknown as NonNullable<typeof receipt.result.repository_test>["cases"];
  await mounted(async tree => {
    assert.ok(text(tree).includes('"Failed"'));
    assert.ok(text(tree).includes("Reported counts: "));
    assert.ok(!text(tree).includes("Verified cases: "));
    assert.ok(!text(tree).includes('"Passed"'));
  }, data => { functionalFixture(data); data.client.flyRepositoryTests = async () => ({ items: [receipt] }); });
});

test("Fly refuses a functional pass when both snapshot identities are absent", () => {
  const receipt = stdioResult();
  const { source_sha256: _source, ...missingSource } = receipt;
  delete missingSource.result.repository_test!.snapshot_sha256;
  assert.equal(flyTestState(missingSource as FlyRepositoryTest), "Unavailable");
});

for (const stream of ["stdout", "stderr"] as const) {
  test(`Fly rejects a zero-byte ${stream} observation with the wrong digest`, () => {
    const receipt = stdioResult();
    const observation = receipt.result.repository_test!.cases![0];
    observation[`${stream}_bytes`] = 0;
    observation[`${stream}_sha256`] = "9".repeat(64);
    assert.equal(flyTestState(receipt), "Unavailable");
  });
}

test("Fly refuses malformed, zero, duplicate, unverified or differently bound functional pass receipts", () => {
  const good = stdioResult();
  assert.equal(flyTestState(good), "Passed");
  const proof = good.result.repository_test as unknown as Record<string, unknown>;
  const variants = [
    { tests_run: 0, declared_cases: 0, cases: [] }, { declared_cases: 2 }, { tests_run: 1.5 },
    { snapshot_sha256: "0".repeat(64) }, { attempt: 2 }, { skipped: 1 }, { case_manifest_sha256: "bad" },
    { cases: [] }, { cases: [{ ...(proof.cases as Record<string, unknown>[])[0], passed: false }] },
    { tests_run: 2, declared_cases: 2, cases: [...(proof.cases as unknown[]), ...(proof.cases as unknown[])] },
  ];
  for (const change of variants) assert.equal(flyTestState({ ...good,
    result: { ...good.result, repository_test: { ...proof, ...change } } } as unknown as FlyRepositoryTest), "Unavailable");
  for (const change of [{ test_result_verified: false }, { test_evidence_trust: "untrusted_framework_report" },
    { executor_contract: "bwrap-python311-unittest-v2" }]) {
    assert.equal(flyTestState({ ...good, result: { ...good.result, ...change } } as unknown as FlyRepositoryTest), "Unavailable");
  }
  const validFailure = { ...good, result: { ...good.result, exit_code: 1, repository_test: { ...proof,
    failures: 1, outcome: "failed", cases: [{ ...(proof.cases as Record<string, unknown>[])[0], passed: false }] } } } as unknown as FlyRepositoryTest;
  assert.equal(flyTestState(validFailure), "Unavailable", "A success state cannot relabel verified failed assertions");
});

test("Fly ignores a generation response after changing the selected project", async () => {
  await mounted(async (tree, data) => {
    let resolve!: (value: FlyPatchProposal) => void;
    data.client.generateFlyPatch = async () => new Promise(value => { resolve = value; });
    await act(async () => tree.root.findByProps({ "aria-label": "Describe repository changes" }).props.onChange({ target: { value: "Repair old project" } }));
    let pending: Promise<void>;
    await act(async () => { pending = button(tree.root, "Generate proposal").props.onClick(); });
    const otherProject = "00000000-0000-4000-8000-000000000099";
    data.client.flyWorkspace = async () => ({ ...manifest, project_id: otherProject });
    data.client.flyPatchProposals = async () => [];
    await act(async () => tree.update(<FlyCodePanel client={data.client as unknown as CoworkerClient} projectId={otherProject} localChanges={false} parentBusy={false}
      editorManifestSha256={digest} syncWorkspace={async value => value} onWorkspaceApplied={() => undefined} onWorkspaceLoaded={() => undefined} onBusyChange={() => undefined} />));
    await act(async () => { resolve(proposal); await pending!; });
    assert.equal(tree.root.findAllByProps({ "aria-label": "Exact patch review" }).length, 0);
    assert.ok(!text(tree).includes("Repair বাংলা arithmetic"));
  });
});

function panelProps(data: ReturnType<typeof fixture>, changes: Partial<FlyCodePanelProps> = {}): FlyCodePanelProps {
  return { client: data.client as unknown as CoworkerClient, projectId, localChanges: false, parentBusy: false,
    editorManifestSha256: digest, syncWorkspace: async current => current, onWorkspaceApplied: () => undefined,
    onWorkspaceLoaded: () => undefined, onBusyChange: () => undefined, ...changes };
}

test("Fly rejects a captured generation callback after the instruction changes", async () => {
  await mounted(async (tree, data) => {
    const textarea = () => tree.root.findByProps({ "aria-label": "Describe repository changes" });
    await act(async () => textarea().props.onChange({ target: { value: "Repair original arithmetic" } }));
    const stale = button(tree.root, "Generate proposal").props.onClick;
    await act(async () => textarea().props.onChange({ target: { value: "Repair different arithmetic" } }));
    await act(async () => { await stale(); });
    assert.deepEqual(data.calls.generations, []);
    await click(tree, "Generate proposal");
    assert.equal(data.calls.generations.length, 1);
  });
});

for (const [label, changed] of [
  ["unsaved local text", { localChanges: true }],
  ["different editor digest", { editorManifestSha256: "9".repeat(64) }],
] as const) {
  test(`Fly rejects a captured generation callback after ${label}`, async () => {
    await mounted(async (tree, data) => {
      await act(async () => tree.root.findByProps({ "aria-label": "Describe repository changes" }).props.onChange({ target: { value: "Repair original arithmetic" } }));
      const stale = button(tree.root, "Generate proposal").props.onClick;
      await act(async () => tree.update(<FlyCodePanel {...panelProps(data, changed)} />));
      await act(async () => { await stale(); });
      assert.deepEqual(data.calls.generations, []);
    });
  });
}

test("Fly does not select a late generation result for an obsolete local draft", async () => {
  await mounted(async (tree, data) => {
    let resolve!: (value: FlyPatchProposal) => void;
    data.client.generateFlyPatch = async (_p, _r, _i, key) => {
      data.calls.generations.push(key);
      return new Promise(value => { resolve = value; });
    };
    await act(async () => tree.root.findByProps({ "aria-label": "Describe repository changes" }).props.onChange({ target: { value: "Repair original arithmetic" } }));
    let pending!: Promise<void>;
    await act(async () => { pending = button(tree.root, "Generate proposal").props.onClick(); });
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { localChanges: true })} />));
    await act(async () => { resolve(proposal); await pending; });
    assert.equal(data.calls.generations.length, 1);
    assert.equal(tree.root.findAllByProps({ "aria-label": "Exact patch review" }).length, 0);
    assert.ok(!text(tree).includes("Proposal ready. Review every file before approving."));
  });
});

test("Fly does not show a late generation failure for an obsolete local draft", async () => {
  await mounted(async (tree, data) => {
    let reject!: (error: Error) => void;
    data.client.generateFlyPatch = async () => new Promise((_resolve, fail) => { reject = fail; });
    await act(async () => tree.root.findByProps({ "aria-label": "Describe repository changes" }).props.onChange({ target: { value: "Repair original arithmetic" } }));
    let pending!: Promise<void>;
    await act(async () => { pending = button(tree.root, "Generate proposal").props.onClick(); });
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { localChanges: true })} />));
    await act(async () => { reject(new Error("Old generation failed")); await pending; });
    assert.ok(!text(tree).includes("Old generation failed"));
  });
});

function queuedStdio(): FlyRepositoryTest {
  return { ...stdioResult(), state: "prepared", result: {}, attempts: 0, started_at: null, finished_at: null };
}

function extraCaseFile(data: ReturnType<typeof fixture>) {
  functionalFixture(data);
  data.client.flyWorkspace = async () => ({ ...structuredClone(caseWorkspace), files: [
    ...structuredClone(caseWorkspace.files), { ...structuredClone(caseWorkspace.files[1]), path: "cases-b.json", version_id: "cases-b-v1" },
  ] });
}

test("Fly rejects a captured test callback after selecting another profile", async () => {
  await mounted(async (tree, data) => {
    const stale = button(tree.root, "Run repository tests").props.onClick;
    await selectFunctionalCases(tree);
    await act(async () => { await stale(); });
    assert.deepEqual(data.calls.tests, [], "old unittest callback must not submit after selecting stdio");
  }, functionalFixture);
});

test("Fly rejects a captured functional callback after selecting another case file", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    const stale = button(tree.root, "Run reviewed cases").props.onClick;
    await selectFunctionalCases(tree, "cases-b.json");
    await act(async () => { await stale(); });
    assert.deepEqual(data.calls.tests, [], "old case-file callback must not admit another plan");
  }, extraCaseFile);
});

for (const [label, changed] of [
  ["unsaved local text", { localChanges: true }],
  ["different editor digest", { editorManifestSha256: "9".repeat(64) }],
  ["parent editor work", { parentBusy: true }],
  ["another project", { projectId: "00000000-0000-4000-8000-000000000099" }],
] as const) {
  test(`Fly rejects a captured test callback after ${label}`, async () => {
    await mounted(async (tree, data) => {
      const stale = button(tree.root, "Run repository tests").props.onClick;
      await act(async () => tree.update(<FlyCodePanel {...panelProps(data, changed)} />));
      await act(async () => { await stale(); });
      assert.deepEqual(data.calls.tests, []);
    });
  });
}

test("Fly rejects a captured callback after owner-client replacement and unmount", async () => {
  await mounted(async (tree, data) => {
    const stale = button(tree.root, "Run repository tests").props.onClick;
    const other = fixture();
    await act(async () => tree.update(<FlyCodePanel {...panelProps(other)} />));
    await act(async () => { await stale(); });
    assert.deepEqual(data.calls.tests, []);
    assert.deepEqual(other.calls.tests, []);
    const unmounted = button(tree.root, "Run repository tests").props.onClick;
    await act(async () => tree.unmount());
    await act(async () => { await unmounted(); });
    assert.deepEqual(other.calls.tests, []);
  });
});

test("Fly retains each uncertain admission key across case A to B to A", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    await click(tree, "Run reviewed cases");
    await selectFunctionalCases(tree, "cases-b.json");
    await click(tree, "Run reviewed cases");
    await selectFunctionalCases(tree);
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests.length, 3);
    assert.equal(data.calls.tests[0], data.calls.tests[2]);
    assert.notEqual(data.calls.tests[0], data.calls.tests[1]);
  }, data => {
    extraCaseFile(data);
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key); throw new Error("response lost after server commit");
    };
  });
});

for (const state of ["prepared", "running", "cancelled", "expired"] as const) {
  test(`Fly labels a ${state} stdio run from safe server metadata without a result body`, async () => {
    await mounted(async tree => {
      const row = tree.root.findAllByType("article").find(item => item.props.className === "rukh-fly-code-test-result");
      assert.ok(row);
      assert.equal(row.findByType("header").findByType("span").children.join(""), "python_stdio_v1");
      assert.ok(!text(tree).includes('"Passed"'));
    }, data => {
      functionalFixture(data);
      data.client.flyRepositoryTests = async () => ({ items: [{ ...queuedStdio(), state }] });
    });
  });
}

test("Fly validates a queued stdio admission before consuming its retry identity", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    await click(tree, "Run reviewed cases");
    assert.ok(text(tree).includes('"Queued"'));
    assert.ok(text(tree).includes('"python_stdio_v1"'));
    await click(tree, "Cancel tests");
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests.length, 2);
    assert.notEqual(data.calls.tests[0], data.calls.tests[1], "confirmed admission permits an intentional new run");
  }, data => {
    functionalFixture(data);
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key); return { session_id: sessionId, execution: queuedStdio() };
    };
    data.client.cancelFlyRepositoryTest = async () => ({ ...queuedStdio(), state: "cancelled" });
  });
});

const admissionMutations: Array<[string, (run: FlyRepositoryTest) => void]> = [
  ["project", run => { run.fly_project_id = "00000000-0000-4000-8000-000000000099"; }],
  ["revision", run => { run.fly_workspace_revision += 1; }],
  ["workspace digest", run => { run.fly_manifest_sha256 = "9".repeat(64); }],
  ["profile", run => { run.test_profile = "python_unittest"; }],
  ["case path", run => { run.stdio_plan!.case_manifest_path = "other.json"; }],
  ["case digest", run => { run.stdio_plan!.case_manifest_sha256 = "9".repeat(64); }],
  ["case version", run => { run.stdio_plan!.case_manifest_version_id = "another-version"; }],
  ["entrypoint", run => { run.stdio_plan!.entrypoint = "other.py"; }],
  ["case ids", run => { run.stdio_plan!.case_ids = ["other"]; }],
  ["case count", run => { run.stdio_plan!.declared_cases = 2; }],
];
for (const [label, mutate] of admissionMutations) {
  test(`Fly rejects an admission for another ${label} and retains the uncertain key`, async () => {
    await mounted(async (tree, data) => {
      await selectFunctionalCases(tree);
      await click(tree, "Run reviewed cases");
      assert.ok(text(tree).includes("The test admission does not match"));
      assert.ok(!text(tree).includes('"Queued"'));
      await click(tree, "Run reviewed cases");
      assert.equal(data.calls.tests.length, 2);
      assert.equal(data.calls.tests[0], data.calls.tests[1]);
    }, data => {
      functionalFixture(data);
      data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
        data.calls.tests.push(key);
        const execution = queuedStdio(); mutate(execution);
        return { session_id: sessionId, execution };
      };
    });
  });
}

test("Fly suppresses a delayed admission after a newer draft and retries with the same key", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    let resolve!: (value: { session_id: string; execution: FlyRepositoryTest }) => void;
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key); return new Promise(value => { resolve = value; });
    };
    let pending!: Promise<void>;
    await act(async () => { pending = button(tree.root, "Run reviewed cases").props.onClick(); });
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { localChanges: true })} />));
    await act(async () => { resolve({ session_id: sessionId, execution: queuedStdio() }); await pending; });
    assert.ok(!text(tree).includes('"Queued"'));
    assert.ok(!text(tree).includes("Repository tests queued"));
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data)} />));
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key); return { session_id: sessionId, execution: queuedStdio() };
    };
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests.length, 2);
    assert.equal(data.calls.tests[0], data.calls.tests[1]);
    assert.ok(text(tree).includes('"Queued"'));
  }, functionalFixture);
});

for (const profile of ["python_unittest", "python_stdio_v1"] as const) {
  test(`Fly ignores a late ${profile} admission error and preserves the retry key`, async () => {
    await mounted(async (tree, data) => {
      if (profile === "python_stdio_v1") await selectFunctionalCases(tree);
      const label = profile === "python_stdio_v1" ? "Run reviewed cases" : "Run repository tests";
      let reject!: (error: Error) => void;
      data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
        data.calls.tests.push(key);
        return new Promise((_resolve, fail) => { reject = fail; });
      };
      let pending!: Promise<void>;
      await act(async () => { pending = button(tree.root, label).props.onClick(); });
      await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { localChanges: true })} />));
      await act(async () => { reject(new Error("Old test admission failed")); await pending; });
      assert.ok(!text(tree).includes("Old test admission failed"));
      assert.ok(!text(tree).includes("Repository tests queued"));
      assert.equal(data.calls.tests.length, 1);
      await act(async () => tree.update(<FlyCodePanel {...panelProps(data)} />));
      data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
        data.calls.tests.push(key);
        throw new Error("Current test admission failed");
      };
      await click(tree, label);
      assert.ok(text(tree).includes("Current test admission failed"));
      assert.equal(data.calls.tests.length, 2);
      assert.equal(data.calls.tests[0], data.calls.tests[1]);
      data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
        data.calls.tests.push(key);
        return { session_id: sessionId, execution: profile === "python_stdio_v1"
          ? queuedStdio() : { ...structuredClone(testRun), state: "prepared" as const } };
      };
      await click(tree, label);
      assert.equal(data.calls.tests.length, 3);
      assert.equal(new Set(data.calls.tests).size, 1);
      assert.ok(text(tree).includes('"Queued"'));
    }, profile === "python_stdio_v1" ? functionalFixture : undefined);
  });
}

test("Fly refuses a captured repair callback after local edits or removal of its failed test", async () => {
  await mounted(async (tree, data) => {
    const stale = button(tree.root, "Generate repair proposal").props.onClick;
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { localChanges: true })} />));
    await act(async () => { await stale(); });
    assert.deepEqual(data.calls.repairs, []);
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data)} />));
    const missing = button(tree.root, "Generate repair proposal").props.onClick;
    data.client.flyRepositoryTests = async () => ({ items: [] });
    await click(tree, "Refresh status");
    await act(async () => { await missing(); });
    assert.deepEqual(data.calls.repairs, []);
  }, data => { data.client.flyRepositoryTests = async () => ({ items: [structuredClone(testRun)] }); });
});

test("Fly ignores a late repair proposal after the editor snapshot changes", async () => {
  await mounted(async (tree, data) => {
    let resolve!: (value: FlyPatchProposal) => void;
    data.client.generateFlyRepair = async (_project, _execution, key) => {
      data.calls.repairs.push(key);
      return new Promise(value => { resolve = value; });
    };
    let pending!: Promise<void>;
    await act(async () => { pending = button(tree.root, "Generate repair proposal").props.onClick(); });
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { localChanges: true })} />));
    await act(async () => { resolve({ ...structuredClone(proposal), summary: "Obsolete repair" }); await pending; });
    assert.equal(data.calls.repairs.length, 1);
    assert.ok(!text(tree).includes("Obsolete repair"));
    assert.ok(!text(tree).includes("Repair proposal ready."));
    assert.deepEqual(data.calls.approvals, []);
    assert.deepEqual(data.calls.applies, []);
  }, data => { data.client.flyRepositoryTests = async () => ({ items: [structuredClone(testRun)] }); });
});

test("Fly suppresses obsolete repair errors but preserves current errors and exact retry identity", async () => {
  await mounted(async (tree, data) => {
    let reject!: (error: Error) => void;
    data.client.generateFlyRepair = async (_project, _execution, key) => {
      data.calls.repairs.push(key);
      return new Promise((_resolve, fail) => { reject = fail; });
    };
    let pending!: Promise<void>;
    await act(async () => { pending = button(tree.root, "Generate repair proposal").props.onClick(); });
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data, { editorManifestSha256: "9".repeat(64) })} />));
    await act(async () => { reject(new Error("Obsolete repair error")); await pending; });
    assert.ok(!text(tree).includes("Obsolete repair error"));
    await act(async () => tree.update(<FlyCodePanel {...panelProps(data)} />));
    data.client.generateFlyRepair = async (_project, _execution, key) => {
      data.calls.repairs.push(key);
      throw new Error("Current repair error");
    };
    await click(tree, "Generate repair proposal");
    assert.ok(text(tree).includes("Current repair error"));
    assert.equal(data.calls.repairs.length, 2);
    assert.equal(data.calls.repairs[0], data.calls.repairs[1]);
  }, data => { data.client.flyRepositoryTests = async () => ({ items: [structuredClone(testRun)] }); });
});

test("Fly refuses a pass when the result differs from its admitted profile or case plan", () => {
  for (const [, mutate] of admissionMutations.filter(([label]) => ["profile", "case path", "case digest", "entrypoint", "case ids", "case count"].includes(label))) {
    const run = stdioResult(); mutate(run);
    assert.equal(flyTestState(run), "Unavailable");
  }
});

test("Fly does not guess a profile for explicitly unknown scrubbed history", async () => {
  await mounted(async tree => {
    const row = tree.root.findAllByType("article").find(item => item.props.className === "rukh-fly-code-test-result");
    assert.ok(row);
    assert.equal(row.findByType("header").findByType("span").children.join(""), "Unavailable profile");
    assert.ok(!text(tree).includes('"Passed"'));
  }, data => {
    data.client.flyRepositoryTests = async () => ({ items: [{ ...testRun, test_profile: null, state: "cancelled", result: {} }] });
  });
  assert.equal(flyTestState({ ...testRun, state: "succeeded", test_profile: null, result: { exit_code: 0,
    repository_test: { version: 1, profile: "python_unittest", tests_run: 1, failures: 0, errors: 0, skipped: 0, outcome: "passed" } } }), "Unavailable");
});

test("Fly requires safe admitted metadata for a stdio pass and queued admission", async () => {
  for (const change of [{ test_profile: null }, { test_profile: undefined }, { stdio_plan: null }, { stdio_plan: undefined }]) {
    assert.equal(flyTestState({ ...stdioResult(), ...change }), "Unavailable");
  }
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    await click(tree, "Run reviewed cases");
    assert.ok(text(tree).includes("The test admission does not match"));
    assert.ok(!text(tree).includes('"Queued"'));
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests[0], data.calls.tests[1]);
  }, data => {
    functionalFixture(data);
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key);
      return { session_id: sessionId, execution: { ...queuedStdio(), test_profile: null, stdio_plan: null } };
    };
  });
});

test("Fly retires uncertain keys when the owner client changes", async () => {
  await mounted(async (tree, data) => {
    await click(tree, "Run repository tests");
    const other = fixture();
    other.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      other.calls.tests.push(key); throw new Error("response lost after server commit");
    };
    await act(async () => tree.update(<FlyCodePanel {...panelProps(other)} />));
    await click(tree, "Run repository tests");
    assert.equal(data.calls.tests.length, 1);
    assert.equal(other.calls.tests.length, 1);
    assert.notEqual(data.calls.tests[0], other.calls.tests[0]);
  }, data => { data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
    data.calls.tests.push(key); throw new Error("response lost after server commit");
  }; });
});

test("Fly keeps separate uncertain bindings for a changed case version and restores the original key", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    await click(tree, "Run reviewed cases");
    data.client.flyWorkspace = async () => ({ ...structuredClone(caseWorkspace), files: caseWorkspace.files.map(file =>
      file.path === "fly-tests.json" ? { ...file, version_id: "cases-v2", sha256: "8".repeat(64) } : file) });
    await click(tree, "Refresh status");
    await click(tree, "Run reviewed cases");
    data.client.flyWorkspace = async () => structuredClone(caseWorkspace);
    await click(tree, "Refresh status");
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests.length, 3);
    assert.equal(data.calls.tests[0], data.calls.tests[2]);
    assert.notEqual(data.calls.tests[0], data.calls.tests[1]);
  }, data => {
    functionalFixture(data);
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key); throw new Error("response lost after server commit");
    };
  });
});

for (const profile of ["python_unittest", "python_stdio_v1"] as const) {
  test(`Fly accepts the actual ${profile} admission DTO with only top-level session identity`, async () => {
    await mounted(async (tree, data) => {
      if (profile === "python_stdio_v1") await selectFunctionalCases(tree);
      await click(tree, profile === "python_stdio_v1" ? "Run reviewed cases" : "Run repository tests");
      assert.equal(data.calls.tests.length, 1);
      assert.ok(text(tree).includes('"Queued"'));
      assert.ok(!text(tree).includes("The test admission does not match"));
    }, data => {
      functionalFixture(data);
      data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
        data.calls.tests.push(key);
        const execution = profile === "python_stdio_v1" ? queuedStdio() : { ...testRun, state: "prepared" as const, result: {} };
        assert.equal(Object.hasOwn(execution, "session_id"), false, "actual execution DTO has no session_id field");
        return { session_id: sessionId, execution };
      };
    });
  });
}

test("Fly refuses a missing top-level admission session and keeps the uncertain key", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    await click(tree, "Run reviewed cases");
    assert.ok(text(tree).includes("The test admission does not match"));
    assert.ok(!text(tree).includes('"Queued"'));
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests[0], data.calls.tests[1]);
  }, data => {
    functionalFixture(data);
    data.client.runFlyRepositoryTests = async (_project, _revision, key) => {
      data.calls.tests.push(key); return { session_id: "", execution: queuedStdio() };
    };
  });
});

for (const profile of ["python_unittest", "python_stdio_v1"] as const) {
  test(`Fly accepts the server-inferred applied proposal for ${profile} after a fresh history load`, async () => {
    await mounted(async (tree, data) => {
      if (profile === "python_stdio_v1") await selectFunctionalCases(tree);
      await click(tree, profile === "python_stdio_v1" ? "Run reviewed cases" : "Run repository tests");
      assert.equal(data.calls.tests.length, 1);
      assert.ok(text(tree).includes('"Queued"'));
      assert.ok(!text(tree).includes("The test admission does not match"));
    }, data => {
      functionalFixture(data);
      data.client.flyPatchProposals = async () => [];
      data.client.runFlyRepositoryTests = async (_project, _revision, key, requestedProposal) => {
        assert.equal(requestedProposal, undefined, "matching applied proposal is absent from the limited UI list");
        data.calls.tests.push(key);
        const execution = profile === "python_stdio_v1" ? queuedStdio() : { ...testRun, state: "prepared" as const, result: {} };
        return { session_id: sessionId, execution: { ...execution, fly_patch_proposal_id: proposal.id } };
      };
    });
  });
}

test("Fly never labels reserved launcher-exit125 observations as verified functional cases", async () => {
  const execution = stdioResult();
  execution.state = "failed";
  execution.result.exit_code = 1;
  const proof = execution.result.repository_test!;
  proof.errors = 1; proof.outcome = "failed";
  proof.cases![0].exit_code = 125; proof.cases![0].passed = false;
  await mounted(async tree => {
    assert.ok(text(tree).includes('"Failed"'));
    assert.ok(!text(tree).includes("Verified cases: "));
    assert.ok(text(tree).includes("Reported counts: "));
  }, data => {
    functionalFixture(data);
    data.client.flyRepositoryTests = async () => ({ items: [execution] });
  });
});

test("Fly requires the exact explicitly requested applied proposal and preserves retries on mismatch", async () => {
  await mounted(async (tree, data) => {
    await selectFunctionalCases(tree);
    for (let attempt = 0; attempt < 2; attempt += 1) {
      await click(tree, "Run reviewed cases");
      assert.ok(text(tree).includes("The test admission does not match"));
      assert.ok(!text(tree).includes('"Queued"'));
    }
    await click(tree, "Run reviewed cases");
    assert.equal(data.calls.tests.length, 3);
    assert.equal(new Set(data.calls.tests).size, 1);
    assert.ok(text(tree).includes('"Queued"'));
  }, data => {
    functionalFixture(data);
    data.client.flyPatchProposals = async () => [{ ...structuredClone(proposal), state: "applied", applied_revision: 1,
      applied_manifest_sha256: digest }];
    data.client.runFlyRepositoryTests = async (_project, _revision, key, requestedProposal) => {
      assert.equal(requestedProposal, proposal.id);
      data.calls.tests.push(key);
      return { session_id: sessionId, execution: { ...queuedStdio(), fly_patch_proposal_id: data.calls.tests.length === 3
        ? proposal.id : data.calls.tests.length === 1 ? null : "00000000-0000-4000-8000-000000000099" } };
    };
  });
});
