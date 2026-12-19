import { CoworkerClient, WorkspaceError, type ProjectDetail, type SourceDocument } from "../../web-editor/src/coworker/client";
import { persistEditorCopy, verifyEditorCopy, type SavedEditorCopy } from "./persistence.mjs";

export type EditorOrigin = { conversationId: string | null; projectId: string | null; artifactId: string | null };
type ProjectSnapshot = Pick<ProjectDetail, "id" | "name" | "description">;
export type SaveAttempt = {
  fingerprint: string;
  uploadKey: string;
  uploaded?: SourceDocument;
  saved?: SavedEditorCopy;
  projectSnapshot?: ProjectSnapshot;
  documentLinked?: boolean;
  conversationLinked?: boolean;
  pendingLink?: { kind: "conversation" | "document"; id: string; revision: number };
};
export type HandoffAttempt = SaveAttempt & { createKey: string; messageKey: string; conversationId?: string };
type Checkpoint = () => void;

const projectChanged = () => new Error("The project context or its links changed. Review the project before retrying this handoff.");

export function editorCopyFilename(openedName: string): string {
  const baseName = (openedName || "Untitled document").replace(/\.[^.]+$/, "");
  const safeName = baseName.replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^\.+/, "").slice(0, 88) || "rukh-editor-draft";
  return openedName ? `${safeName}-edited.txt` : `${safeName}.txt`;
}

export function projectHasResource(project: ProjectDetail, kind: "conversation" | "document", id: string): boolean {
  return project.resources.some(item => item.resource_type === kind && item.resource_id === id);
}

export function checkProjectSnapshot(attempt: SaveAttempt, project: ProjectDetail, checkpoint: Checkpoint): void {
  const snapshot = attempt.projectSnapshot;
  if (snapshot && (snapshot.id !== project.id || snapshot.name !== project.name || snapshot.description !== project.description)) {
    throw projectChanged();
  }
  if (!snapshot) {
    attempt.projectSnapshot = { id: project.id, name: project.name, description: project.description };
    checkpoint();
  }
}

/** Route discovery never substitutes for the mandatory exact metadata read. */
export async function requireEditorMetadata(
  client: CoworkerClient, kind: "document" | "artifact", message?: string,
): Promise<void> {
  const route = kind === "document" ? "document_metadata" : "artifact_metadata";
  const runtime = await client.runtimeManifest();
  if (runtime.editor_route_support?.[route] !== true) {
    throw new Error(message ?? (kind === "document"
      ? "Saved document verification is unavailable on this server. Review the retained copy before retrying."
      : "Artifact origin verification is unavailable on this server."));
  }
}

/** URL/session hints only select records to verify; they never establish provenance. */
export async function validateEditorOrigin(client: CoworkerClient, origin: EditorOrigin): Promise<ProjectDetail | null> {
  if (origin.artifactId) {
    await requireEditorMetadata(client, "artifact");
    const detail = await client.artifact(origin.artifactId);
    if (detail.origin.conversation_id !== origin.conversationId || detail.origin.project_id !== origin.projectId) {
      throw new Error("The requested conversation or project does not match this artifact's verified origin.");
    }
  }
  if (origin.conversationId) await client.conversation(origin.conversationId);
  if (!origin.projectId) return null;
  const project = await client.project(origin.projectId);
  if (origin.conversationId && !projectHasResource(project, "conversation", origin.conversationId)) throw projectChanged();
  return project;
}

/** Recheck a stale revision once, preserving the reviewed target and existing links. */
export async function ensureProjectResource(
  client: CoworkerClient, project: ProjectDetail, kind: "conversation" | "document", id: string,
  attempt: SaveAttempt, checkpoint: Checkpoint,
): Promise<ProjectDetail> {
  checkProjectSnapshot(attempt, project, checkpoint);
  const flag = kind === "document" ? "documentLinked" : "conversationLinked";
  if (projectHasResource(project, kind, id)) {
    attempt[flag] = true;
    if (attempt.pendingLink?.kind === kind && attempt.pendingLink.id === id) delete attempt.pendingLink;
    checkpoint();
    return project;
  }
  if (attempt[flag]) throw projectChanged();
  const pending = attempt.pendingLink;
  // A lost link response plus a later revision could mean the link was removed.
  // Preserve that ambiguity for review instead of silently recreating it.
  if (pending && pending.kind === kind && pending.id === id && pending.revision !== project.revision) throw projectChanged();

  const link = async (current: ProjectDetail) => {
    attempt.pendingLink = { kind, id, revision: current.revision };
    checkpoint();
    const linked = await client.linkProjectResource(current.id, kind, id, current.revision);
    checkProjectSnapshot(attempt, linked, checkpoint);
    if (!projectHasResource(linked, kind, id)) throw projectChanged();
    attempt[flag] = true;
    delete attempt.pendingLink;
    checkpoint();
    return linked;
  };
  try {
    return await link(project);
  } catch (error) {
    if (!(error instanceof WorkspaceError) || error.code !== "project_revision_conflict") throw error;
    const refreshed = await client.project(project.id);
    checkProjectSnapshot(attempt, refreshed, checkpoint);
    // A concurrent identical link is already complete. An unrelated resource
    // update can be retried using the authoritative revision and same target.
    if (projectHasResource(refreshed, kind, id)) {
      attempt[flag] = true;
      delete attempt.pendingLink;
      checkpoint();
      return refreshed;
    }
    return link(refreshed);
  }
}

export async function saveEditorCopy(
  client: CoworkerClient,
  input: { text: string; filename: string; origin: EditorOrigin; saved?: SavedEditorCopy },
  attempt: SaveAttempt, checkpoint: Checkpoint, assertCurrent: () => void = () => {},
  requiresHandoffMetadata = false,
): Promise<SavedEditorCopy> {
  assertCurrent();
  const previous = attempt.saved ?? input.saved;
  // A fresh independent save still uses upload and the workspace manifest;
  // reusing a previous version or handing off requires exact metadata.
  if (previous || requiresHandoffMetadata) {
    await requireEditorMetadata(client, "document", requiresHandoffMetadata
      ? "Editor handoff is unavailable on this server. You can still save a new independent workspace copy."
      : undefined);
    assertCurrent();
  }
  let project = await validateEditorOrigin(client, input.origin);
  assertCurrent();
  if (project) checkProjectSnapshot(attempt, project, checkpoint);
  const saved = previous ? await verifyEditorCopy(client, previous, input.text)
    : await persistEditorCopy(client, input.text, input.filename, attempt);
  assertCurrent();
  attempt.saved = saved;
  checkpoint();
  if (project) project = await ensureProjectResource(client, project, "document", saved.documentId, attempt, checkpoint);
  assertCurrent();
  return saved;
}

export async function handoffEditorCopy(
  client: CoworkerClient,
  input: { text: string; filename: string; origin: EditorOrigin; saved?: SavedEditorCopy },
  attempt: HandoffAttempt, checkpoint: Checkpoint, assertCurrent: () => void = () => {},
): Promise<{ saved: SavedEditorCopy; conversationId: string; projectId: string | null }> {
  // Discover compatibility before creating a document, conversation or link.
  const saved = await saveEditorCopy(client, input, attempt, checkpoint, assertCurrent, true);
  assertCurrent();
  if (!attempt.conversationId) {
    if (input.origin.conversationId) attempt.conversationId = input.origin.conversationId;
    else {
      const firstLine = input.text.trim().split(/\r?\n/).find(line => line.trim())?.trim() || "Editor draft";
      attempt.conversationId = (await client.createConversation(firstLine.slice(0, 80), attempt.createKey)).id;
    }
    checkpoint();
  }
  const conversationId = attempt.conversationId;
  if (input.origin.conversationId && conversationId !== input.origin.conversationId) throw new Error("The handoff conversation changed. Review its origin before retrying.");
  await client.conversation(conversationId);
  assertCurrent();
  let project = await validateEditorOrigin(client, input.origin);
  assertCurrent();
  if (project) project = await ensureProjectResource(client, project, "conversation", conversationId, attempt, checkpoint);

  const verifyDestination = async () => {
    assertCurrent();
    await client.conversation(conversationId);
    const current = await validateEditorOrigin(client, input.origin);
    if (current) {
      checkProjectSnapshot(attempt, current, checkpoint);
      if (!projectHasResource(current, "conversation", conversationId) || !projectHasResource(current, "document", saved.documentId)) throw projectChanged();
    }
    await verifyEditorCopy(client, saved, input.text);
    assertCurrent();
  };
  await verifyDestination();
  await client.appendConversationMessage(
    conversationId,
    "I am handing off this editor draft for help. Please review the attached source, ask for missing context, and suggest the next useful step. Do not perform external actions without my explicit approval.",
    attempt.messageKey,
    [saved.versionId],
  );
  // Navigation follows a fresh owned link check, including accepted-then-lost retries.
  await verifyDestination();
  return { saved, conversationId, projectId: input.origin.projectId };
}
