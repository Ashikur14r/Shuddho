import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import ConversationRunStatus from "./ConversationRunStatus";
import { WorkspaceError, type AgentRun, type Artifact, type CoworkerClient, type CoworkerTask } from "./client";
import { FetchTimeoutError } from "../lib/fetchWithTimeout";
const run = (id = "run-1", override = {}) => ({ id, state: "completed", final_state: "completed", message: "The requested draft is ready.", plan: [], tool_results: [], ...override } as unknown as AgentRun);
async function mount(client: object, exercise: (tree: ReactTestRenderer) => Promise<void>) {
  let tree!: ReactTestRenderer;
  try {
    await act(async () => { tree = create(<ConversationRunStatus client={client as CoworkerClient} runId="run-1" />); });
    await exercise(tree);
  } finally { if (tree) await act(async () => tree.unmount()); }
}
const content = (tree: ReactTestRenderer) => JSON.stringify(tree.toJSON());
test("shows returned Agent message and tool summaries inline without invented assistant text", async () => {
  await mount({ agentRun: async () => run("run-1", { tool_results: [{ invocation_id: "i", tool: "document.create", status: "completed", summary: { title: "বাংলা নথি" } }] }) }, async tree => {
    assert.match(content(tree), /The requested draft is ready/);
    assert.match(content(tree), /বাংলা নথি/);
    assert.match(content(tree), /document.create/);
  });
});
test("partial completion is labelled partial even when the run state is completed", async () => {
  await mount({ agentRun: async () => run("run-1", { final_state: "partially_completed", message: "One source was unavailable." }) }, async tree => {
    assert.match(content(tree), /Partially completed/);
    assert.match(content(tree), /One source was unavailable/);
  });
});
test("failed run read shows an error and retry recovers without dispatch", async () => {
  let reads = 0;
  await mount({ agentRun: async () => { if (++reads === 1) throw new Error("Run temporarily unavailable"); return run(); } }, async tree => {
    assert.match(content(tree), /Run temporarily unavailable/);
    await act(async () => tree.root.findByProps({ "aria-label": "Retry Agent progress" }).props.onClick());
    assert.match(content(tree), /The requested draft is ready/); assert.equal(reads, 2);
  });
});
test("an old run response cannot replace the current run after navigation", async () => {
  let resolveOld!: (value: AgentRun) => void;
  const client = { agentRun: async (id: string) => id === "run-1" ? new Promise<AgentRun>(resolve => { resolveOld = resolve; }) : run(id, { message: "New result" }) } as unknown as CoworkerClient;
  await mount(client, async tree => {
    await act(async () => tree.update(<ConversationRunStatus client={client} runId="run-2" />));
    await act(async () => resolveOld(run("run-1", { message: "Stale result" })));
    assert.match(content(tree), /New result/); assert.doesNotMatch(content(tree), /Stale result/);
  });
});
test("rejects a response for an unrelated run", async () => {
  await mount({ agentRun: async () => run("unrelated", { message: "Other conversation" }) }, async tree => {
    assert.doesNotMatch(content(tree), /Other conversation/);
    assert.match(content(tree), /does not match/);
  });
});

const outputTaskId = "10000000-0000-4000-8000-000000000001";
const outputFiles: Artifact[] = [
  { id: "20000000-0000-4000-8000-000000000001", filename: "বাংলা প্রতিবেদন.docx",
    content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", byte_size: 200, sha256: "a".repeat(64) },
  { id: "20000000-0000-4000-8000-000000000002", filename: "report.pdf",
    content_type: "application/pdf", byte_size: 300, sha256: "b".repeat(64) },
  { id: "20000000-0000-4000-8000-000000000003", filename: "email-draft.txt",
    content_type: "text/plain; charset=utf-8", byte_size: 100, sha256: "c".repeat(64) },
];
const outputReceipt = (override = {}) => ({ invocation_id: "receipt-1", tool: "document.create", status: "completed",
  resource_type: "task", resource_id: outputTaskId, summary: {}, created_at: "2026-12-06T00:00:00Z", ...override });
const outputRun = (id = "run-1", override = {}) => run(id, { cancel_requested: false,
  tool_results: [outputReceipt()], evidence: { verified_invocation_ids: ["receipt-1"] }, ...override });
const outputTask = (override = {}) => ({ id: outputTaskId, state: "completed", artifacts: outputFiles, ...override } as CoworkerTask);
const downloads = (tree: ReactTestRenderer) => tree.root.findAllByType("button")
  .filter(node => String(node.props["aria-label"] ?? "").startsWith("Download "));

test("01C completed task receipts expose exact private native downloads and a recoverable Writing link", async () => {
  const reads: string[] = [];
  const downloaded: Artifact[] = [];
  await mount({ agentRun: async () => outputRun("run-1", { tool_results: [outputReceipt(), outputReceipt({ invocation_id: "receipt-2" })] }),
    task: async (id: string) => { reads.push(id); return outputTask(); },
    download: async (artifact: Artifact) => { downloaded.push(artifact); } }, async tree => {
    assert.deepEqual(reads, [outputTaskId], "duplicate receipts must not reread the same task");
    assert.equal(downloads(tree).length, 3);
    assert.match(content(tree), /বাংলা প্রতিবেদন.docx/);
    const links = tree.root.findAllByType("a");
    assert.deepEqual(links.map(node => node.props.href), [`/writing?artifact_id=${outputFiles[2].id}`]);
    await act(async () => downloads(tree)[0].props.onClick());
    assert.deepEqual(downloaded, [outputFiles[0]], "download must receive the exact owner-returned artifact identity");
  });
});

test("01C pending or non-task observations never turn model text into output links", async () => {
  let reads = 0;
  await mount({ agentRun: async () => outputRun("run-1", { state: "running", final_state: null, tool_results: [
    outputReceipt({ status: "pending", summary: { artifacts: outputFiles, url: "https://untrusted.example/report.pdf" } }),
    outputReceipt({ invocation_id: "receipt-2", resource_type: "action", summary: { artifacts: outputFiles } }),
  ] }), task: async () => { reads++; return outputTask(); } }, async tree => {
    assert.equal(reads, 0);
    assert.equal(downloads(tree).length, 0);
    assert.equal(tree.root.findAllByType("a").length, 0);
  });
});

test("01C missing or foreign task files remain unavailable without publishing source contents", async () => {
  await mount({ agentRun: async () => outputRun(), task: async () => { throw new Error("Not found"); } }, async tree => {
    assert.match(content(tree), /Files are unavailable/);
    assert.equal(downloads(tree).length, 0);
    assert.equal(tree.root.findAllByType("a").length, 0);
    assert.doesNotMatch(content(tree), /বাংলা প্রতিবেদন/);
  });
});

test("01C an unrelated or unfinished task response cannot publish file links", async () => {
  for (const response of [outputTask({ id: "foreign-task" }), outputTask({ state: "running" }),
    outputTask({ artifacts: [{ ...outputFiles[0], sha256: "invalid" }] })]) {
    await mount({ agentRun: async () => outputRun(), task: async () => response }, async tree => {
      assert.match(content(tree), /Files are unavailable/);
      assert.equal(downloads(tree).length, 0);
      assert.equal(tree.root.findAllByType("a").length, 0);
      assert.doesNotMatch(content(tree), /বাংলা প্রতিবেদন/);
    });
  }
});

test("01C verified needs-input files stay reviewable without claiming completion", async () => {
  await mount({ agentRun: async () => outputRun("run-1", { state: "needs_input", final_state: "waiting_for_user" }),
    task: async () => outputTask({ state: "needs_input" }) }, async tree => {
    assert.match(content(tree), /Your input is needed/);
    assert.equal(downloads(tree).length, 3);
    assert.doesNotMatch(content(tree), /\"Completed\"/);
  });
});

test("01C file-read retry recovers the same receipt without dispatching new work", async () => {
  let reads = 0;
  await mount({ agentRun: async () => outputRun(), task: async () => {
    if (++reads === 1) throw new Error("Temporary read failure");
    return outputTask();
  } }, async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Retry output files" }).props.onClick());
    assert.equal(reads, 2);
    assert.equal(downloads(tree).length, 3);
  });
});

test("01C navigation aborts the old task read and suppresses late artifact results", async () => {
  let resolveOld!: (value: CoworkerTask) => void;
  let oldSignal!: AbortSignal;
  const client = { agentRun: async (id: string) => id === "run-1" ? outputRun() : run(id),
    task: async (_id: string, signal: AbortSignal) => { oldSignal = signal; return new Promise<CoworkerTask>(resolve => { resolveOld = resolve; }); },
  } as unknown as CoworkerClient;
  await mount(client, async tree => {
    assert.ok(oldSignal, "the receipt's task must be loaded through the owned read API");
    await act(async () => tree.update(<ConversationRunStatus client={client} runId="run-2" />));
    assert.equal(oldSignal.aborted, true);
    await act(async () => resolveOld(outputTask()));
    assert.equal(downloads(tree).length, 0);
    assert.doesNotMatch(content(tree), /বাংলা প্রতিবেদন/);
  });
});

test("01C cancellation observed while task files load suppresses their late response", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let resolveFiles!: (value: CoworkerTask) => void;
  let fileSignal!: AbortSignal;
  let runReads = 0;
  await mount({ agentRun: async () => ++runReads === 1
    ? outputRun("run-1", { state: "running", final_state: null })
    : outputRun("run-1", { state: "cancelled", final_state: "cancelled", cancel_requested: true }),
  task: async (_id: string, signal: AbortSignal) => { fileSignal = signal; return new Promise<CoworkerTask>(resolve => { resolveFiles = resolve; }); },
  }, async tree => {
    assert.ok(fileSignal);
    await act(async () => context.mock.timers.tick(5000));
    assert.match(content(tree), /Cancelled/);
    assert.equal(fileSignal.aborted, true);
    await act(async () => resolveFiles(outputTask()));
    assert.equal(downloads(tree).length, 0);
    assert.doesNotMatch(content(tree), /বাংলা প্রতিবেদন/);
  });
});

test("01C an account-client change discards a pending previous owner's file response", async () => {
  let resolveOld!: (value: CoworkerTask) => void;
  let oldSignal!: AbortSignal;
  const priorClient = { agentRun: async () => outputRun(), task: async (_id: string, signal: AbortSignal) => {
    oldSignal = signal; return new Promise<CoworkerTask>(resolve => { resolveOld = resolve; });
  } } as unknown as CoworkerClient;
  const nextClient = { agentRun: async () => { throw new Error("Not found"); } } as unknown as CoworkerClient;
  await mount(priorClient, async tree => {
    assert.ok(oldSignal);
    await act(async () => tree.update(<ConversationRunStatus client={nextClient} runId="run-1" />));
    assert.equal(oldSignal.aborted, true);
    await act(async () => resolveOld(outputTask()));
    assert.equal(downloads(tree).length, 0);
    assert.doesNotMatch(content(tree), /বাংলা প্রতিবেদন/);
  });
});

test("01C changing the account cancels an outstanding private download", async () => {
  let finishDownload!: () => void;
  let downloadSignal: AbortSignal | undefined;
  const priorClient = {
    agentRun: async () => outputRun(),
    task: async () => outputTask(),
    download: (_artifact: Artifact, signal?: AbortSignal) => {
      downloadSignal = signal;
      return new Promise<void>(resolve => { finishDownload = resolve; });
    },
  };
  const nextClient = { agentRun: async () => { throw new Error("Not found"); } } as unknown as CoworkerClient;
  await mount(priorClient, async tree => {
    let pending!: Promise<void>;
    await act(async () => { pending = downloads(tree)[0].props.onClick(); });
    assert.ok(downloadSignal, "the download must use the active account's cancellation signal");
    await act(async () => tree.update(<ConversationRunStatus client={nextClient} runId="run-1" />));
    assert.equal(downloadSignal.aborted, true);
    await act(async () => { finishDownload(); await pending; });
    assert.equal(downloads(tree).length, 0);
  });
});


test("CW-07 transient run-read outage reconnects to the same private receipt without dispatch", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const reads: string[] = [];
  const tasks: string[] = [];
  const errors = [new WorkspaceError("Temporarily unavailable", 503), new FetchTimeoutError(20000)];
  await mount({
    agentRun: async (id: string) => {
      reads.push(id);
      if (reads.length === 1) return run(id, { state: "running", final_state: null });
      if (reads.length <= 3) throw errors[reads.length - 2];
      return outputRun(id);
    },
    task: async (id: string) => { tasks.push(id); return outputTask(); },
  }, async tree => {
    await act(async () => context.mock.timers.tick(5000));
    assert.match(content(tree), /Reconnecting to the same run/);
    assert.equal(downloads(tree).length, 0);
    await act(async () => context.mock.timers.tick(5000));
    assert.match(content(tree), /Reconnecting to the same run/);
    await act(async () => context.mock.timers.tick(10000));
    assert.match(content(tree), /The requested draft is ready/);
    assert.doesNotMatch(content(tree), /Reconnecting to the same run/);
    assert.equal(downloads(tree).length, 3);
    await act(async () => context.mock.timers.tick(60000));
    assert.deepEqual(reads, ["run-1", "run-1", "run-1", "run-1"]);
    assert.deepEqual(tasks, [outputTaskId]);
  });
});

test("CW-07 account change cancels a queued automatic reconnect", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let previousReads = 0;
  const priorClient = { agentRun: async () => { previousReads++; throw new WorkspaceError("Unavailable", 503); } };
  const nextClient = { agentRun: async () => { throw new WorkspaceError("Not found", 404); } } as unknown as CoworkerClient;
  await mount(priorClient, async tree => {
    assert.match(content(tree), /Reconnecting to the same run/);
    await act(async () => tree.update(<ConversationRunStatus client={nextClient} runId="run-1" />));
    await act(async () => context.mock.timers.tick(60000));
    assert.equal(previousReads, 1);
    assert.match(content(tree), /Not found/);
    assert.doesNotMatch(content(tree), /Reconnecting to the same run/);
    assert.equal(downloads(tree).length, 0);
  });
});

for (const status of [401, 403, 404, 429]) {
  test(`CW-07 HTTP ${status} requires explicit retry instead of automated access polling`, async context => {
    context.mock.timers.enable({ apis: ["setTimeout"] });
    let reads = 0;
    await mount({ agentRun: async () => { reads++; throw new WorkspaceError("Read denied", status); } }, async tree => {
      assert.match(content(tree), /Read denied/);
      assert.doesNotMatch(content(tree), /Reconnecting to the same run/);
      await act(async () => context.mock.timers.tick(60000));
      assert.equal(reads, 1);
      assert.equal(downloads(tree).length, 0);
      assert.equal(tree.root.findAllByProps({ "aria-label": "Retry Agent progress" }).length, 1);
    });
  });
}
