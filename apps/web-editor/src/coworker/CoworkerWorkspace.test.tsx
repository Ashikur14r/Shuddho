import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import CoworkerWorkspace, { TaskResult } from "./CoworkerWorkspace";
import { WorkspaceError, type Artifact, type CoworkerClient, type CoworkerTask, type WorkspaceManifest } from "./client";

test("Projects view uses the approved sidebar, recent chats, account footer and Activity & context control", async () => {
  const previousWindow = globalThis.window;
  const location = { origin: "https://rukh.test", pathname: "/coworker", search: "?view=projects" };
  globalThis.window = {
    location,
    history: {
      pushState: (_state: unknown, _title: string, url?: string | URL | null) => {
        if (!url) return;
        const next = new URL(String(url), location.origin);
        location.pathname = next.pathname;
        location.search = next.search;
      },
      replaceState() {},
    },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }),
    setTimeout, clearTimeout, setInterval, clearInterval,
    addEventListener() {}, removeEventListener() {},
    requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(() => callback(0), 0) as unknown as number,
    cancelAnimationFrame: (id: number) => clearTimeout(id),
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  } as unknown as Window & typeof globalThis;

  const now = new Date().toISOString();
  const conversation = { id: "44444444-4444-4444-8444-444444444444", title: "Launch plan for Rukh", message_sequence: 2, created_at: now, updated_at: now };
  const client = {
    me: async () => ({ account_id: "account-test", workspace_name: "Anowar", preferences: {}, usage: { tasks_today: 0 }, limits: { daily_tasks: 10, upload_bytes: 1024 } }),
    list: async () => ({ tasks: [] }),
    documents: async () => ({ documents: [] }),
    skills: async () => ({ skills: [], upload_formats: ["txt", "docx", "pdf"] }),
    conversations: async () => ({ items: [conversation] }),
    projects: async () => ({ items: [] }),
  } as unknown as CoworkerClient;

  let tree: ReactTestRenderer | undefined;
  try {
    await act(async () => { tree = create(<CoworkerWorkspace client={client} email="anowar@example.test" initialDraft="Keep this unsent Coworker draft" signOut={async () => undefined} />); });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.ok(tree!.root.findAllByType("h1").some(node => node.children.includes("Projects")));
    assert.ok(tree!.root.findByProps({ "aria-label": "Projects workspace" }));
    assert.ok(tree!.root.findByProps({ "aria-label": "Search projects" }));
    assert.equal(tree!.root.findAllByProps({ className: "rukh-project-create-form" }).length, 0);
    assert.ok(tree!.root.findAllByType("button").some(node => node.children.join("") === "+ New project"));
    assert.ok(tree!.root.findByProps({ "aria-label": "Recent chats" }));
    assert.ok(tree!.root.findAllByProps({ className: "rukh-design-history-list" }).length > 0);
    assert.ok(tree!.root.findAllByType("button").some(node => node.children.includes("Launch plan for Rukh")));
    assert.ok(tree!.root.findByProps({ className: "rukh-section-context" }));
    assert.ok(tree!.root.findByProps({ "aria-label": "Settings" }));
    assert.ok(tree!.root.findByProps({ "aria-label": "Sign out" }));
    assert.ok(tree!.root.findAllByType("strong").some(node => node.children.includes("Anowar")));
  } finally {
    if (tree) await act(async () => tree!.unmount());
    globalThis.window = previousWindow;
  }
});

test("Coworker keeps the message composer visible when workspace profile metadata is unavailable", async () => {
  const previousWindow = globalThis.window;
  globalThis.window = {
    location: { search: "" },
    matchMedia: () => ({
      matches: false,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
    }),
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    addEventListener() {},
    removeEventListener() {},
    requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(() => callback(0), 0) as unknown as number,
    cancelAnimationFrame: (id: number) => clearTimeout(id),
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  } as unknown as Window & typeof globalThis;

  const manifest: WorkspaceManifest = {
    schema_version: 1,
    workspace_id: "workspace-test",
    workspace_name: "Workspace",
    documents: [],
    artifacts: [],
    memory: [],
    revision_sha256: "a".repeat(64),
    truncated: { documents: false, artifacts: false, memory: false },
  };
  const client = {
    me: async () => { throw new WorkspaceError("Workspace profile unavailable", 503); },
    list: async () => ({ tasks: [] }),
    documents: async () => ({ documents: [] }),
    skills: async () => ({
      skills: [{
        id: "report_email",
        name: "Report & email",
        description: "Prepare a report and email draft.",
        instruction: "Prepare a report.",
        output: "Report",
      }],
      upload_formats: ["txt", "docx", "pdf"],
    }),
    conversations: async () => ({ items: [] }),
    workspaceManifest: async () => manifest,
    memory: async () => ({ enabled: false, facts: [] }),
  } as unknown as CoworkerClient;

  let tree: ReactTestRenderer | undefined;
  try {
    await act(async () => {
      tree = create(<CoworkerWorkspace client={client} email="test@example.invalid" signOut={async () => undefined} />);
    });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.ok(tree!.root.findByProps({ "aria-label": "Message composer" }));
    assert.equal(tree!.root.findByProps({ id: "cw-conversation-message" }).props.disabled, false);
    assert.ok(tree!.root.findAllByProps({ role: "alert" }).some(node => node.children.join("").includes("Workspace profile unavailable")));
  } finally {
    if (tree) await act(async () => tree!.unmount());
    globalThis.window = previousWindow;
  }
});

test("Task result aborts the previous owner's download and ignores its late failure", async () => {
  const file: Artifact = { id: "20000000-0000-4000-8000-000000000001", filename: "private.pdf",
    content_type: "application/pdf", byte_size: 1, sha256: "a".repeat(64) };
  const task = { id: "task", state: "completed", artifacts: [file] } as CoworkerTask;
  let oldSignal: AbortSignal | undefined;
  let failOld!: (error: Error) => void;
  const oldClient = { download: (_file: Artifact, signal?: AbortSignal) => {
    oldSignal = signal;
    return new Promise<void>((_resolve, reject) => { failOld = reject; });
  } } as unknown as CoworkerClient;
  let newDownloads = 0;
  const nextClient = { download: async () => { newDownloads++; } } as unknown as CoworkerClient;
  const component = (client: CoworkerClient) => <TaskResult task={task} client={client} revise={() => {}} />;
  let tree!: ReactTestRenderer;
  try {
    await act(async () => { tree = create(component(oldClient)); });
    let pending!: Promise<void>;
    await act(async () => { pending = tree.root.findByProps({ "aria-label": "Downloads" }).findByType("button").props.onClick(); });
    assert.ok(oldSignal, "a private download must be tied to its owner scope");
    await act(async () => tree.update(component(nextClient)));
    assert.equal(oldSignal.aborted, true);
    await act(async () => { failOld(new Error("Previous owner failure")); await pending; });
    assert.equal(tree.root.findAllByProps({ role: "alert" }).length, 0);
    const button = tree.root.findByProps({ "aria-label": "Downloads" }).findByType("button");
    assert.equal(button.props.disabled, false);
    await act(async () => button.props.onClick());
    assert.equal(newDownloads, 1);
  } finally {
    if (tree) await act(async () => tree.unmount());
  }
});

test("Task result navigation aborts a pending download before the late response", async () => {
  const file: Artifact = { id: "20000000-0000-4000-8000-000000000001", filename: "private.pdf",
    content_type: "application/pdf", byte_size: 1, sha256: "a".repeat(64) };
  const task = { id: "task", state: "completed", artifacts: [file] } as CoworkerTask;
  let captured: AbortSignal | undefined;
  let finish!: () => void;
  const client = { download: (_file: Artifact, signal?: AbortSignal) => {
    captured = signal;
    return new Promise<void>(resolve => { finish = resolve; });
  } } as unknown as CoworkerClient;
  let tree!: ReactTestRenderer;
  await act(async () => { tree = create(<TaskResult task={task} client={client} revise={() => {}} />); });
  let pending!: Promise<void>;
  await act(async () => { pending = tree.root.findByProps({ "aria-label": "Downloads" }).findByType("button").props.onClick(); });
  await act(async () => tree.unmount());
  assert.equal(captured?.aborted, true);
  finish();
  await pending;
});
