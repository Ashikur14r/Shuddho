import assert from "node:assert/strict";
import test from "node:test";
import * as selection from "./chatOutputSelection";
import type { Artifact, WorkspaceManifest } from "./client";

const artifact: Artifact = { id: "20000000-0000-4000-8000-000000000001", filename: "বাংলা প্রতিবেদন.docx",
  content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", byte_size: 200, sha256: "a".repeat(64) };
const source = { artifact_id: artifact.id, name: artifact.filename, sha256: artifact.sha256, available: true, trust: "untrusted_source" as const };
const manifest = (artifacts: WorkspaceManifest["artifacts"] = [source]): WorkspaceManifest => ({
  schema_version: 1, workspace_id: "workspace-1", workspace_name: "Workspace", revision_sha256: "b".repeat(64),
  documents: [], artifacts, memory: [], truncated: { documents: false, artifacts: false, memory: false },
});

test("current verified artifact is selected only after a fresh manifest read", async () => {
  const current = manifest();
  const controller = new AbortController();
  let reads = 0;
  const result = await selection.readChatOutputSelection(artifact, async signal => {
    assert.equal(signal, controller.signal); reads++; return current;
  }, controller.signal, () => true);
  assert.deepEqual(result, { manifest: current, resourceId: artifact.id });
  assert.equal(reads, 1);
});

test("missing, revoked, changed, or ambiguous artifacts cannot be selected", async () => {
  for (const entries of [[], [{ ...source, available: false }], [{ ...source, sha256: "c".repeat(64) }],
    [{ ...source, name: "different.docx" }], [source, source]]) {
    await assert.rejects(selection.readChatOutputSelection(artifact, async () => manifest(entries),
      new AbortController().signal, () => true), /no longer available/);
  }
});

test("unsupported output does not read the manifest or become a source", async () => {
  let reads = 0;
  await assert.rejects(selection.readChatOutputSelection({ ...artifact, filename: "preview.html" }, async () => {
    reads++; return manifest();
  }, new AbortController().signal, () => true), /cannot read this file type/i);
  assert.equal(reads, 0);
});

test("late manifest result cannot cross a cancelled receipt or changed conversation", async () => {
  for (const cancel of [true, false]) {
    const controller = new AbortController();
    let current = true;
    let resolve!: (value: WorkspaceManifest) => void;
    const pending = selection.readChatOutputSelection(artifact, () => new Promise(resolveRead => { resolve = resolveRead; }),
      controller.signal, () => current);
    if (cancel) controller.abort(); else current = false;
    resolve(manifest());
    assert.equal(await pending, null);
  }
});

test("already obsolete selection starts no read", async () => {
  const controller = new AbortController(); controller.abort();
  let reads = 0;
  const load = async () => { reads++; return manifest(); };
  assert.equal(await selection.readChatOutputSelection(artifact, load, controller.signal, () => true), null);
  assert.equal(await selection.readChatOutputSelection(artifact, load, new AbortController().signal, () => false), null);
  assert.equal(reads, 0);
});
