import type { Artifact, WorkspaceManifest } from "./client";

/** Keep the attachment picker and verified output action aligned with Chat grounding. */
export function supportsChatFilename(name: string): boolean {
  return /\.(pdf|txt|docx|csv|xlsx|pptx)$/i.test(name);
}

/** Read fresh owner-scoped metadata; a task receipt alone is not a current source grant. */
export async function readChatOutputSelection(
  artifact: Pick<Artifact, "id" | "filename" | "sha256">,
  loadManifest: (signal: AbortSignal) => Promise<WorkspaceManifest>,
  signal: AbortSignal,
  isCurrent: () => boolean,
): Promise<{ manifest: WorkspaceManifest; resourceId: string } | null> {
  if (signal.aborted || !isCurrent()) return null;
  if (!supportsChatFilename(artifact.filename)) {
    throw new Error("Chat cannot read this file type. Download it or open it in Writing if available.");
  }
  const manifest = await loadManifest(signal);
  if (signal.aborted || !isCurrent()) return null;
  const matches = manifest.artifacts.filter(item => item.artifact_id === artifact.id);
  const source = matches[0];
  if (matches.length !== 1 || !source.available || source.sha256 !== artifact.sha256
      || source.name !== artifact.filename || source.trust !== "untrusted_source") {
    throw new Error("This output is no longer available as a Chat source. Check its current access or choose another file.");
  }
  return { manifest, resourceId: source.artifact_id };
}
