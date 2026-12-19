import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import ConversationWorkspace from "./ConversationWorkspace";
import { WorkspaceError, type CoworkerClient, type ConversationMessageRecord, type AgentRun, type MemoryFact, type MemoryPin, type WorkspaceManifest } from "./client";

const timestamp = "2026-11-04T00:00:00Z";
const record = { id: "conversation-1", title: "Research brief", message_sequence: 0, created_at: timestamp, updated_at: timestamp };
function fixture(initial = [] as typeof record[]) {
  let items = [...initial];
  const calls = { reads: [] as string[], titles: [] as string[], creates: [] as string[], messages: [] as { id: string; text: string; key: string }[], renames: [] as { id: string; title: string; expectedUpdatedAt: string }[], dispatches: 0 };
  const client = {
    conversations: async () => ({ items }),
    workspaceManifest: async (): Promise<WorkspaceManifest> => ({
      schema_version: 1, workspace_id: "workspace-1", workspace_name: "Workspace",
      documents: [], artifacts: [], memory: [], revision_sha256: "a".repeat(64),
      truncated: { documents: false, artifacts: false, memory: false },
    }),
    upload: async (file: File) => ({ id: "document-1", filename: file.name, state: "uploaded", byte_size: file.size }),
    memory: async () => ({ enabled: false, facts: [] }),
    conversationHistory: async () => ({ items: [] as ConversationMessageRecord[] }),
    agentRun: async (id: string) => { calls.reads.push(id); return { id, state: "completed", final_state: "completed", message: "Ready", plan: [], tool_results: [] } as unknown as AgentRun; },
    conversationActivityHistory: async () => ({ items: [] }),
    createConversation: async (title: string, key: string) => { calls.creates.push(key); calls.titles.push(title); const next = { ...record, title }; items = [next]; return next; },
    renameConversation: async (id: string, title: string, expectedUpdatedAt: string) => {
      calls.renames.push({ id, title, expectedUpdatedAt });
      const next = { ...record, id, title, updated_at: "2026-11-04T00:01:00Z" };
      items = items.map(item => item.id === id ? next : item);
      return next;
    },
    appendConversationMessage: async (id: string, text: string, key: string) => { calls.messages.push({ id, text, key }); return {}; },
    dispatchConversationMessage: async () => { calls.dispatches++; },
  };
  return { client, calls };
}
async function mount(run: (tree: ReactTestRenderer, data: ReturnType<typeof fixture>) => Promise<void>, data = fixture(), extraProps: Partial<React.ComponentProps<typeof ConversationWorkspace>> = {}, search = "") {
  const previous = globalThis.window;
  globalThis.window = { location: { search }, setInterval, clearInterval } as unknown as Window & typeof globalThis;
  let tree!: ReactTestRenderer;
  try {
    await act(async () => { tree = create(<ConversationWorkspace client={data.client as unknown as CoworkerClient} openAgent={() => undefined} {...extraProps} />); });
    await run(tree, data);
  } finally { if (tree) await act(async () => tree.unmount()); globalThis.window = previous; }
}
async function send(tree: ReactTestRenderer, text: string) {
  await act(async () => tree.root.findByProps({ id: "cw-conversation-message" }).props.onChange({ target: { value: text } }));
  await act(async () => tree.root.findByProps({ "aria-label": "Message composer" }).props.onSubmit({ preventDefault() {} }));
}

test("empty workspace has a composer and first message creates a conversation without dispatch", async () => {
  await mount(async (tree, { calls }) => {
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.disabled, false);
    await send(tree, "আমার কাজের পরিকল্পনা করুন");
    assert.equal(calls.creates.length, 1);
    assert.equal(calls.messages[0].text, "আমার কাজের পরিকল্পনা করুন");
    assert.equal(calls.dispatches, 0);
  });
});

test("changing task memories requires a new brief preview before Agent admission", async () => {
  const data = fixture([{ ...record, message_sequence: 1 }]);
  const brief = { objective: "Create a report", deliverables: ["Report"], constraints: [], source_ids: [], output_language: "en" };
  const facts: MemoryFact[] = ["a", "b"].map(id => ({
    id, namespace: "preferences", key: id, value: `Preference ${id}`, language: "en", version: 2, active: true,
  }));
  const previews: MemoryPin[][] = [];
  const starts: { pins: MemoryPin[] | undefined; digest: string | undefined }[] = [];
  Object.assign(data.client, {
    memory: async () => ({ enabled: true, facts }),
    conversationHistory: async () => ({ items: [{
      id: "message-1", conversation_id: record.id, sequence: 1, text: "Create a report", created_at: timestamp,
      selected_sources: [], resource_links: [],
    }] }),
    proposeConversationTaskBrief: async () => ({ state: "ready", brief, canonical_digest: "unbound-preview" }),
    previewConversationTaskBrief: async (...args: Parameters<CoworkerClient["previewConversationTaskBrief"]>) => {
      const pins = args[5] ?? [];
      previews.push(pins);
      return { state: "ready", brief, canonical_digest: `review-${previews.length}`, memory_pins: pins };
    },
    dispatchConversationMessage: async (...args: Parameters<CoworkerClient["dispatchConversationMessage"]>) => {
      starts.push({ pins: args[4], digest: args[6] });
    },
  });
  await mount(async tree => {
    const choose = (id: string, checked: boolean) => act(async () =>
      tree.root.findByProps({ "aria-label": `Use memory preferences / ${id} in next task` }).props.onChange({ target: { checked } }));
    const submit = () => act(async () => tree.root.findByProps({ "aria-label": "Review task brief" })
      .findByType("form").props.onSubmit({ preventDefault() {} }));
    await choose("a", true);
    await act(async () => tree.root.findAllByType("button").find(button => button.children.includes("Start task"))!.props.onClick());
    await submit();
    assert.deepEqual(previews, [[{ fact_id: "a", expected_version: 2 }]]);
    await choose("b", true);
    await submit();
    assert.equal(starts.length, 0);
    await submit();
    assert.deepEqual(starts, [{ pins: [
      { fact_id: "a", expected_version: 2 }, { fact_id: "b", expected_version: 2 },
    ], digest: "review-2" }]);
  }, data);
});

test("editing every reviewed brief field and source selection requires fresh validation", async () => {
  const data = fixture([{ ...record, message_sequence: 1 }]);
  const sourceId = "00000000-0000-4000-8000-000000000001";
  const brief = { objective: "Write a report", deliverables: ["Summary"], constraints: [],
    source_ids: [] as string[], relevant_message_ids: ["message-1"], output_language: "en" };
  const previews: string[] = [];
  const starts: { digest: string | undefined; sourceIds: string[]; messageIds: string[] }[] = [];
  Object.assign(data.client, {
    conversationHistory: async () => ({ items: [{
      id: "message-1", conversation_id: record.id, sequence: 1, text: "Write a report", created_at: timestamp,
      selected_sources: [{ resource_type: "document_version", resource_id: sourceId,
        sha256: "a".repeat(64), version: 1 }], resource_links: [],
    }] }),
    proposeConversationTaskBrief: async () => ({ state: "ready", brief, canonical_digest: "proposed" }),
    previewConversationTaskBrief: async (...args: Parameters<CoworkerClient["previewConversationTaskBrief"]>) => {
      previews.push(JSON.stringify(args[3]));
      return { state: "ready", brief: args[3], canonical_digest: `validated-${previews.length}`,
        memory_pins: [] };
    },
    dispatchConversationMessage: async (...args: Parameters<CoworkerClient["dispatchConversationMessage"]>) => {
      starts.push({ digest: args[6], sourceIds: args[5]?.source_ids ?? [], messageIds: args[5]?.relevant_message_ids ?? [] });
    },
  });
  await mount(async tree => {
    await act(async () => tree.root.findAllByType("button")
      .find(button => button.children.includes("Start task"))!.props.onClick());
    const form = tree.root.findByProps({ "aria-label": "Review task brief" }).findByType("form");
    const submit = () => act(async () => form.props.onSubmit({ preventDefault() {} }));
    const invalidateAndRevalidate = async (change: () => void, count: number) => {
      await act(async () => { change(); });
      assert.ok(form.findByType("button").children.includes("Validate task preview"));
      await submit();
      assert.equal(previews.length, count);
      assert.equal(starts.length, 0);
      assert.ok(form.findByType("button").children.includes("Confirm and start reviewed task"));
    };

    const areas = form.findAllByType("textarea");
    await invalidateAndRevalidate(() => areas[0].props.onChange({ target: { value: "Write an edited report" } }), 1);
    await invalidateAndRevalidate(() => areas[1].props.onChange({ target: { value: "Maximum two pages" } }), 2);
    await invalidateAndRevalidate(() => areas[2].props.onChange({ target: { value: "Summary\nComparison table" } }), 3);
    await invalidateAndRevalidate(() => form.findByProps({ "aria-label": "Task output language" })
      .props.onChange({ target: { value: "en-GB" } }), 4);
    await invalidateAndRevalidate(() => form.findAllByType("input")
      .find(input => input.props.type === "checkbox")!.props.onChange({ target: { checked: true } }), 5);
    await invalidateAndRevalidate(() => form.findByProps({ "aria-label": "Use message 1 in task brief" })
      .props.onChange({ target: { checked: false } }), 6);
    await submit();
    assert.deepEqual(starts, [{ digest: "validated-6", sourceIds: [sourceId], messageIds: [] }]);
  }, data);
});

test("lost first-message response retries in the same conversation with the same key", async () => {
  const data = fixture(); const append = data.client.appendConversationMessage;
  data.client.appendConversationMessage = async (...args) => { await append(...args); if (data.calls.messages.length === 1) throw new Error("response lost"); return {}; };
  await mount(async (tree, { calls }) => {
    await send(tree, "A research brief");
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.value, "A research brief");
    await send(tree, "A research brief");
    assert.equal(calls.creates.length, 1);
    assert.equal(calls.messages[0].key, calls.messages[1].key);
    assert.equal(calls.messages[0].id, calls.messages[1].id);
  }, data);
});

test("conversation search filters history without changing the selected thread", async () => {
  await mount(async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Search conversations" }).props.onChange({ target: { value: "missing" } }));
    assert.equal(tree.root.findByProps({ className: "rukh-conversation-items" }).findAllByType("li").length, 0);
    assert.ok(tree.root.findAllByType("h2").some(node => node.children.includes("Research brief")));
  }, fixture([record]));
});

test("prompt starters fill the composer without sending or dispatching", async () => {
  await mount(async (tree, { calls }) => {
    await act(async () => tree.root.findByProps({ "aria-label": "Start with a research brief" }).props.onClick());
    assert.match(tree.root.findByProps({ id: "cw-conversation-message" }).props.value, /Research/);
    assert.equal(calls.creates.length, 0); assert.equal(calls.dispatches, 0);
  });
});

test("new conversation clears the old draft without creating an empty server record", async () => {
  await mount(async (tree, { calls }) => {
    await act(async () => tree.root.findByProps({ id: "cw-conversation-message" }).props.onChange({ target: { value: "Old draft" } }));
    await act(async () => tree.root.findByProps({ "aria-label": "New conversation" }).props.onClick());
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.value, "");
    assert.equal(calls.creates.length, 0);
  }, fixture([record]));
});

test("Enter submits while Shift Enter and IME composition keep editing", async () => {
  await mount(async tree => {
    let submits = 0;
    const invoke = (extra: object) => tree.root.findByProps({ id: "cw-conversation-message" }).props.onKeyDown({ key: "Enter", shiftKey: false, nativeEvent: {}, preventDefault() {}, currentTarget: { form: { requestSubmit() { submits++; } } }, ...extra });
    await act(async () => tree.root.findByProps({ id: "cw-conversation-message" }).props.onChange({ target: { value: "Draft" } }));
    invoke({ shiftKey: true }); invoke({ nativeEvent: { isComposing: true } });
    assert.equal(submits, 0); invoke({}); assert.equal(submits, 1);
  });
});

test("rollout-disabled conversations show an explanation in the visible thread and prevent sending", async () => {
  const data = fixture(); data.client.conversations = async () => { throw new WorkspaceError("Conversations disabled", 403); };
  await mount(async tree => {
    const thread = tree.root.findByProps({ "aria-label": "Conversation" });
    assert.ok(thread.findAllByProps({ role: "alert" }).length);
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.disabled, true);
  }, data);
});

test("a transient initial list failure offers retry and unlocks the composer only after success", async () => {
  const data = fixture(); let reads = 0;
  data.client.conversations = async () => { if (++reads === 1) throw new WorkspaceError("Temporary outage", 503); return { items: [] }; };
  await mount(async tree => {
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.disabled, true);
    await act(async () => tree.root.findByProps({ "aria-label": "Retry conversations" }).props.onClick());
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.disabled, false);
    assert.equal(reads, 2);
  }, data);
});

test("lost conversation-create response retries with the identical title request identity", async () => {
  const data = fixture(); const createConversation = data.client.createConversation;
  data.client.createConversation = async (...args) => { const result = await createConversation(...args); if (data.calls.creates.length === 1) throw new Error("Create response lost"); return result; };
  await mount(async (tree, { calls }) => {
    await send(tree, "My topic"); await send(tree, "My topic");
    assert.equal(calls.creates.length, 2);
    assert.equal(calls.creates[0], calls.creates[1]);
    assert.equal(calls.messages.length, 1);
  }, data);
});

test("manual title creation errors remain visible inside an open Conversations drawer", async () => {
  const data = fixture(); data.client.createConversation = async () => { throw new Error("Could not create this conversation"); };
  await mount(async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Open navigation" }).props.onClick({ currentTarget: {} }));
    await act(async () => tree.root.findByProps({ id: "cw-conversation-title" }).props.onChange({ target: { value: "New title" } }));
    const input = tree.root.findByProps({ id: "cw-conversation-title" });
    await act(async () => input.parent!.props.onSubmit({ preventDefault() {} }));
    const dialog = tree.root.findByProps({ role: "dialog" });
    assert.ok(dialog.findAllByProps({ role: "alert" }).some(item => item.children.includes("Could not create this conversation")));
  }, data);
});


test("first-message title keeps a complete emoji at the truncation boundary", async () => {
  await mount(async (tree, { calls }) => {
    await send(tree, "a".repeat(79) + "😀" + "more");
    assert.equal(calls.titles[0], "a".repeat(79) + "😀");
    assert.equal(Array.from(calls.titles[0]).length, 80);
  });
});


test("a mature conversation loads only its newest run eagerly and expands older runs on demand", async () => {
  const data = fixture([{ ...record, message_sequence: 20 }]);
  data.client.conversationHistory = async () => ({ items: Array.from({ length: 20 }, (_, index) => ({
    id: `message-${index}`, conversation_id: record.id, sequence: index + 1, text: `Brief ${index}`,
    selected_sources: [], resource_links: [{ resource_type: "agent_run", resource_id: `run-${index}` }], created_at: timestamp,
  })) });
  await mount(async (tree, { calls }) => {
    assert.deepEqual(calls.reads, ["run-19"]);
    await act(async () => tree.root.findAllByProps({ "aria-label": "Show coworker progress" })[0].props.onClick());
    assert.deepEqual(calls.reads, ["run-19", "run-0"]);
  }, data);
});

test("selected conversation can be renamed with its current revision", async () => {
  const data = fixture([record]);
  await mount(async (tree, { calls }) => {
    await act(async () => tree.root.findByProps({ "aria-label": "Rename conversation" }).props.onClick());
    const input = tree.root.findByProps({ id: "cw-conversation-rename" });
    await act(async () => input.props.onChange({ target: { value: "Updated title" } }));
    const form = tree.root.findByProps({ "aria-label": "Rename conversation form" });
    await act(async () => form.props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(calls.renames, [{ id: record.id, title: "Updated title", expectedUpdatedAt: timestamp }]);
    assert.ok(tree.root.findAllByType("h2").some(node => node.children.includes("Updated title")));
  }, data);
});

test("conversation context uploads a source and attaches it only for explicit Agent tasks", async () => {
  const data = fixture();
  const document = {
    document_id: "document-1", version_id: "version-1", name: "brief.pdf",
    version: 1, sha256: "a".repeat(64), available: true, trust: "untrusted_source" as const,
  };
  data.client.workspaceManifest = async () => ({
    schema_version: 1, workspace_id: "workspace-1", workspace_name: "Workspace",
    revision_sha256: "b".repeat(64), documents: [document], artifacts: [],
    memory: [], truncated: { documents: false, artifacts: false, memory: false },
  });
  data.client.upload = async (file: File) => ({
    id: "document-1", filename: file.name, state: "uploaded", byte_size: file.size,
  });
  await mount(async tree => {
    const input = tree.root.findByProps({ "aria-label": "Upload a source file" });
    await act(async () => input.props.onChange({
      currentTarget: { files: [{ name: "brief.pdf", size: 12 }], value: "" },
    }));
    const checkbox = tree.root.findByProps({ "aria-label": "Attach source file brief.pdf" });
    assert.equal(checkbox.props.checked, true);
    assert.match(JSON.stringify(tree.toJSON()), /Ask Rukh for supported files/i);
  }, data);
});

test("conversation source picker advertises only accepted upload types", async () => {
  await mount(async tree => {
    const input = tree.root.findByProps({ "aria-label": "Upload a source file" });
    assert.equal(input.props.accept, ".txt,.docx,.pdf");
    const upload = tree.root.findByProps({ className: "rukh-context-upload" });
    assert.ok(upload.findAllByType("small").some(node =>
      node.children.join("") === "TXT, DOCX or PDF · maximum 8 MB"));
  });
});

test("conversation context reports upload failures without selecting an invalid source", async () => {
  const data = fixture();
  data.client.upload = async () => { throw new Error("Storage rejected the upload"); };
  await mount(async tree => {
    const input = tree.root.findByProps({ "aria-label": "Upload a source file" });
    await act(async () => input.props.onChange({
      currentTarget: { files: [{ name: "blocked.pdf", size: 12 }], value: "" },
    }));
    const alert = tree.root.findByProps({ role: "alert" });
    assert.match(alert.children.join(""), /Storage rejected the upload/);
    assert.equal(tree.root.findAll(node => node.props["aria-label"]?.startsWith("Attach source file ")).length, 0);
  }, data);
});

test("source selection enforces five items across uploaded documents and generated artifacts", async () => {
  const data = fixture();
  const documents = Array.from({ length: 4 }, (_, index) => ({
    document_id: "document-" + index, version_id: "version-" + index,
    name: "Source " + (index + 1) + ".pdf", version: 1,
    sha256: String(index).repeat(64), available: true, trust: "untrusted_source" as const,
  }));
  const artifacts = Array.from({ length: 2 }, (_, index) => ({
    artifact_id: "artifact-" + index, name: "Artifact " + (index + 1) + ".docx",
    sha256: String(index + 4).repeat(64), available: true, trust: "untrusted_source" as const,
  }));
  data.client.workspaceManifest = async () => ({
    schema_version: 1, workspace_id: "workspace-1", workspace_name: "Workspace",
    revision_sha256: "b".repeat(64), documents, artifacts, memory: [],
    truncated: { documents: false, artifacts: false, memory: false },
  });
  await mount(async tree => {
    for (const document of documents) {
      const checkbox = tree.root.findByProps({ "aria-label": "Attach source file " + document.name });
      await act(async () => checkbox.props.onChange({ target: { checked: true } }));
    }
    const fifth = tree.root.findByProps({ "aria-label": "Attach generated artifact Artifact 1.docx" });
    await act(async () => fifth.props.onChange({ target: { checked: true } }));
    const sixth = tree.root.findByProps({ "aria-label": "Attach generated artifact Artifact 2.docx" });
    assert.equal(sixth.props.disabled, true);
    const selected = tree.root.findAll(node => node.props.type === "checkbox" && node.props.checked === true);
    assert.equal(selected.length, 5);
  }, data);
});

test("saved messages display the names of their attached sources", async () => {
  const data = fixture([record]);
  const document = {
    document_id: "document-1", version_id: "version-1", name: "brief.pdf",
    version: 1, sha256: "a".repeat(64), available: true, trust: "untrusted_source" as const,
  };
  data.client.workspaceManifest = async () => ({
    schema_version: 1, workspace_id: "workspace-1", workspace_name: "Workspace",
    revision_sha256: "b".repeat(64), documents: [document], artifacts: [],
    memory: [], truncated: { documents: false, artifacts: false, memory: false },
  });
  data.client.conversationHistory = async () => ({ items: [{
    id: "message-with-source", conversation_id: record.id, sequence: 1, text: "Review this file",
    selected_sources: [{ resource_type: "document_version", resource_id: "version-1", document_id: "document-1", version: 1, sha256: "a".repeat(64), trust: "untrusted_source" }],
    resource_links: [], created_at: timestamp,
  }] });
  await mount(async tree => {
    const attached = tree.root.findByProps({ className: "rukh-message-sources" });
    assert.deepEqual(attached.findAllByType("li").map(item => item.children.join("")), ["brief.pdf"]);
  }, data);
});

test("chat mode saves once and shows the real assistant reply without starting Agent work", async () => {
  const data = fixture();
  Object.assign(data.client, {
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true } }),
    replyToConversationMessage: async () => ({ state: "completed", text: "বাংলায় উত্তর", context_truncated: false }),
  });
  data.client.appendConversationMessage = async (id, text, key) => {
    data.calls.messages.push({ id, text, key });
    const saved = { id: "saved-message", conversation_id: id, sequence: 1, text, selected_sources: [], resource_links: [], created_at: timestamp };
    data.client.conversationHistory = async () => ({ items: [saved] });
    return saved;
  };
  await mount(async (tree, { calls }) => {
    await send(tree, "Explain recursion");
    assert.equal(calls.messages.length, 1);
    assert.equal(calls.dispatches, 0);
    assert.match(JSON.stringify(tree.toJSON()), /বাংলায় উত্তর/);
  }, data);
});

test("chat mode applies incremental streamed reply updates without dispatching Agent work", async () => {
  const data = fixture([record]);
  const updates: string[] = [];
  const message = {
    id: "saved-message", conversation_id: record.id, sequence: 1, text: "Explain recursion",
    selected_sources: [], resource_links: [], created_at: timestamp,
  };
  data.client.conversationHistory = async () => ({ items: [message] });
  data.client.appendConversationMessage = async (id, text, key) => {
    data.calls.messages.push({ id, text, key });
    return message;
  };
  Object.assign(data.client, {
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true } }),
    replyToConversationMessageStream: async (
      _id: string, _messageId: string, _sequence: number,
      onUpdate: (reply: { state: "generating" | "completed"; text: string }) => void,
    ) => {
      onUpdate({ state: "generating", text: "Partial " });
      updates.push("Partial ");
      onUpdate({ state: "generating", text: "Partial answer" });
      updates.push("Partial answer");
      const completed = { state: "completed" as const, text: "Partial answer", context_truncated: false };
      onUpdate(completed);
      return completed;
    },
  });
  await mount(async (tree, { calls }) => {
    await send(tree, "Explain recursion");
    assert.deepEqual(updates, ["Partial ", "Partial answer"]);
    assert.equal(calls.messages.length, 1);
    assert.equal(calls.dispatches, 0);
    assert.match(JSON.stringify(tree.toJSON()), /Partial answer/);
  }, data);
});

test("composer stays disabled while an admitted streamed reply is still generating", async () => {
  const data = fixture([record]);
  const message = {
    id: "saved-message", conversation_id: record.id, sequence: 1, text: "Explain recursion",
    assistant_reply: null, selected_sources: [], resource_links: [], created_at: timestamp,
  };
  data.client.conversationHistory = async () => ({ items: [message] });
  data.client.appendConversationMessage = async () => message;
  Object.assign(data.client, {
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true } }),
    replyToConversationMessageStream: async (
      _id: string, _messageId: string, _sequence: number,
      onUpdate: (reply: { state: "generating"; text: string }) => void,
    ) => {
      onUpdate({ state: "generating", text: "Partial response" });
      throw new Error("Connection lost");
    },
  });
  await mount(async tree => {
    await send(tree, "Explain recursion");
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.disabled, true);
    assert.ok(tree.root.findAllByProps({ role: "alert" }).some(node => node.children.join("").includes("Connection lost")));
  }, data);
});

test("failed reply transport preserves the saved message and retries the reply only", async () => {
  const data = fixture(); let requests = 0;
  const message = { id: "saved-message", conversation_id: record.id, sequence: 1, text: "Explain recursion", selected_sources: [], resource_links: [], created_at: timestamp };
  data.client.conversationHistory = async () => ({ items: [message] });
  data.client.appendConversationMessage = async (id, text, key) => { data.calls.messages.push({ id, text, key }); return message; };
  Object.assign(data.client, {
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true } }),
    replyToConversationMessage: async () => { if (++requests === 1) throw new Error("Connection lost"); return { state: "completed", text: "Recovered answer" }; },
  });
  await mount(async (tree, { calls }) => {
    await send(tree, message.text);
    await act(async () => tree.root.findByProps({ "aria-label": "Retry AI reply" }).props.onClick());
    assert.equal(requests, 2); assert.equal(calls.messages.length, 1);
    assert.match(JSON.stringify(tree.toJSON()), /Recovered answer/);
  }, data);
});

test("authenticated conversation composer receives and synchronizes the pre-auth draft", async () => {
  const data = fixture();
  let latestDraft = "first prompt";
  await mount(async tree => {
    const textarea = tree.root.findByProps({ id: "cw-conversation-message" });
    assert.equal(textarea.props.value, "first prompt");
    await act(async () => textarea.props.onChange({ target: { value: "edited prompt" } }));
    assert.equal(latestDraft, "edited prompt");
    await act(async () => tree.root.findByProps({ "aria-label": "Message composer" }).props.onSubmit({ preventDefault() {} }));
    assert.equal(data.calls.messages[0].text, "edited prompt");
    assert.equal(latestDraft, "");
  }, data, {
    initialDraft: "first prompt",
    onInitialDraftChange: (value: string) => { latestDraft = value; },
  });
});

test("failed first-message admission keeps the pre-auth draft available for retry", async () => {
  const data = fixture();
  data.client.appendConversationMessage = async () => { throw new Error("Temporary network failure"); };
  let latestDraft = "keep this draft";
  await mount(async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Message composer" }).props.onSubmit({ preventDefault() {} }));
    assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.value, "keep this draft");
    assert.equal(latestDraft, "keep this draft");
  }, data, {
    initialDraft: "keep this draft",
    onInitialDraftChange: (value: string) => { latestDraft = value; },
  });
});


test("active Runtime v3 conversation task can be steered at its current revision", async () => {
  const data = fixture([{ ...record, message_sequence: 1 }]);
  const message = {
    id: "message-steer", conversation_id: record.id, sequence: 1, text: "Prepare a report",
    selected_sources: [], resource_links: [{ resource_type: "agent_run", resource_id: "run-steer" }],
    created_at: timestamp,
  };
  data.client.conversationHistory = async () => ({ items: [message] });
  data.client.conversationActivityHistory = async () => ({ items: [{
    message_id: message.id, sequence: 1, run_id: "run-steer", state: "running", phase: "planning",
    cancel_requested: false, event_sequence: 4, steering_revision: 2, runtime_version: 3,
    updated_at: timestamp, detail: "Planning the report",
  }] });
  const steers: unknown[][] = [];
  Object.assign(data.client, {
    steerConversationAgent: async (...args: unknown[]) => {
      steers.push(args);
      return { run_id: "run-steer", steering_revision: 3 };
    },
  });
  await mount(async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Steer Agent task" }).props.onClick());
    const input = tree.root.findByProps({ "aria-label": "Instruction for Agent" });
    await act(async () => input.props.onChange({ target: { value: "Prioritize the Bangla summary." } }));
    const form = tree.root.findByProps({ "aria-label": "Steer Agent form" });
    await act(async () => form.props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(steers, [[record.id, message.id, 1, 2, "Prioritize the Bangla summary."]]);
  }, data, {}, "?conversation=conversation-1");
});


test("three queued conversation tasks show independent progress and controls", async () => {
  const data = fixture([{ ...record, message_sequence: 3 }]);
  const messages = [1, 2, 3].map(sequence => ({
    id: "message-" + sequence, conversation_id: record.id, sequence,
    text: "Task " + sequence, selected_sources: [],
    resource_links: [{ resource_type: "agent_run", resource_id: "run-" + sequence }],
    created_at: timestamp,
  }));
  data.client.conversationHistory = async () => ({ items: messages });
  data.client.conversationActivityHistory = async () => ({ items: [1, 2, 3].map(sequence => ({
    message_id: "message-" + sequence, sequence, run_id: "run-" + sequence,
    state: "queued", phase: "planning", cancel_requested: false, event_sequence: 1,
    steering_revision: 0, runtime_version: 3, updated_at: timestamp, detail: "Conversation work accepted.",
  })) });
  data.client.agentRun = async (id: string) => {
    data.calls.reads.push(id);
    return { id, state: "queued", final_state: null, message: "Conversation work accepted.",
      plan: [], tool_results: [] } as unknown as AgentRun;
  };
  await mount(async (tree, { calls }) => {
    assert.deepEqual(calls.reads.sort(), ["run-1", "run-2", "run-3"]);
    const progress = tree.root.findAllByType("section").filter(node => node.props["aria-label"] === "Coworker progress");
    assert.equal(progress.length, 3);
    for (const region of progress) {
      const statuses = region.findAllByProps({ role: "status" });
      assert.equal(statuses.length, 1);
      assert.deepEqual(statuses[0].children, ["Queued"]);
    }
    assert.equal(tree.root.findAllByProps({ "aria-label": "Steer Agent task" }).length, 3);
    assert.equal(tree.root.findAllByType("button").filter(node => node.children.join("") === "Cancel Agent work").length, 3);
  }, data, {}, "?conversation=conversation-1");
});

test("selected task memory is previewed, corrected versions are cleared, and only reviewed pins dispatch", async () => {
  const data = fixture([{ ...record, message_sequence: 1 }]);
  const factId = "11111111-1111-4111-8111-111111111111";
  let facts = [
    { id: factId, namespace: "project" as const, key: "release_language",
      value: "Write the customer report in English.", language: "en", version: 1, active: true },
    { id: "22222222-2222-4222-8222-222222222222", namespace: "project" as const,
      key: "unselected_code", value: "PRIVATE UNSENT VALUE", language: "en", version: 1, active: true },
  ];
  const admissions: Array<unknown> = [];
  data.client.conversationHistory = async () => ({ items: [{
    id: "message-1", conversation_id: record.id, sequence: 1, text: "Prepare a report",
    selected_sources: [], resource_links: [], created_at: timestamp,
  }] });
  Object.assign(data.client, {
    memory: async () => ({ enabled: true, facts }),
    updateMemoryFact: async (id: string, value: string, _language: string, expectedVersion: number) => {
      const original = facts.find(item => item.id === id)!;
      assert.equal(expectedVersion, original.version);
      const updated = { ...original, value, version: original.version + 1 };
      facts = facts.map(item => item.id === id ? updated : item);
      return updated;
    },
    proposeConversationTaskBrief: async () => ({
      state: "ready", brief: {
        objective: "Prepare a report", constraints: ["English"],
        deliverables: ["Report"], source_ids: [], output_language: "en",
      }, canonical_digest: null, question: null,
    }),
    previewConversationTaskBrief: async (_conversation: string, _message: string, _sequence: number,
      brief: unknown, _project: string | null, pins?: MemoryPin[]) => ({
      state: "ready", brief, canonical_digest: "a".repeat(64), memory_pins: pins,
      question: null,
    }),
    dispatchConversationMessage: async (_conversation: string, _message: string, _sequence: number,
      _project: string | null, pins?: unknown) => {
      admissions.push(pins);
      return { run_id: "run-day5", state: "queued", replayed: false };
    },
  });
  await mount(async tree => {
    const preview = () => tree.root.findByProps({ "aria-label": "Task preview" });
    const pick = () => tree.root.findByProps({
      "aria-label": "Use memory project / release_language in next task",
    });
    assert.ok(preview().findAllByType("p").some(node =>
      node.children.includes("No saved memory selected. This task will not use other saved facts.")));
    await act(async () => pick().props.onChange({ target: { checked: true } }));
    assert.ok(preview().findAllByType("p").some(node =>
      node.children.includes("Write the customer report in English.")));
    assert.equal(preview().findAllByType("p").some(node =>
      node.children.includes("PRIVATE UNSENT VALUE")), false);

    const edit = tree.root.findAllByType("button").find(node => node.children.includes("Edit"));
    assert.ok(edit);
    await act(async () => edit!.props.onClick());
    await act(async () => tree.root.findByProps({ id: "cw-memory-edit" }).props.onChange({
      target: { value: "Use corrected English." },
    }));
    const save = tree.root.findAllByType("button").find(node => node.children.includes("Save edit"));
    assert.ok(save);
    await act(async () => { await save!.props.onClick(); });
    assert.equal(pick().props.checked, false);
    assert.ok(preview().findAllByType("p").some(node =>
      node.children.includes("No saved memory selected. This task will not use other saved facts.")));

    await act(async () => pick().props.onChange({ target: { checked: true } }));
    assert.ok(preview().findAllByType("p").some(node =>
      node.children.includes("Use corrected English.")));
    const start = tree.root.findAllByType("button").find(node => node.children.includes("Start task"));
    assert.ok(start);
    await act(async () => { await start!.props.onClick(); });
    // Day 4 requires proposal, preview and explicit confirmation. Starting
    // the review must not bypass the Day 5 memory-selection contract.
    assert.equal(admissions.length, 0);
    const review = tree.root.findByProps({ "aria-label": "Review task brief" });
    const taskForm = review.findByType("form");
    await act(async () => {
      taskForm.props.onSubmit({ preventDefault() {} });
    });
    assert.equal(admissions.length, 0);

    // Changing selected memories after validation invalidates the preview.
    await act(async () => pick().props.onChange({ target: { checked: false } }));
    await act(async () => {
      taskForm.props.onSubmit({ preventDefault() {} });
    });
    assert.equal(admissions.length, 0);

    // Re-selecting a memory also requires a fresh validation before admission.
    await act(async () => pick().props.onChange({ target: { checked: true } }));
    await act(async () => {
      taskForm.props.onSubmit({ preventDefault() {} });
    });
    assert.equal(admissions.length, 0);
    await act(async () => {
      taskForm.props.onSubmit({ preventDefault() {} });
    });
    assert.deepEqual(admissions, [[{ fact_id: factId, expected_version: 2 }]]);
  }, data);
});


test("explicitly empty memory selection requires its own validated digest", async () => {
  const data = fixture([{ ...record, message_sequence: 1 }]);
  const brief = { objective: "Create a report", deliverables: ["Report"], constraints: [], source_ids: [], output_language: "en" };
  const previews: (MemoryPin[] | undefined)[] = [];
  const starts: { pins: MemoryPin[] | undefined; digest: string | undefined }[] = [];
  Object.assign(data.client, {
    memory: async () => ({ enabled: true, facts: [], max_selected_facts: 2 }),
    conversationHistory: async () => ({ items: [{
      id: "message-1", conversation_id: record.id, sequence: 1, text: "Create a report", created_at: timestamp,
      selected_sources: [], resource_links: [],
    }] }),
    proposeConversationTaskBrief: async () => ({ state: "ready", brief, canonical_digest: "legacy-v1", memory_pins: [] }),
    previewConversationTaskBrief: async (...args: Parameters<CoworkerClient["previewConversationTaskBrief"]>) => {
      previews.push(args[5]);
      return { state: "ready", brief, canonical_digest: "explicit-empty-v2", memory_pins: args[5] };
    },
    dispatchConversationMessage: async (...args: Parameters<CoworkerClient["dispatchConversationMessage"]>) => {
      starts.push({ pins: args[4], digest: args[6] });
      return { run_id: "run-day5", state: "queued", replayed: false };
    },
  });
  await mount(async tree => {
    await act(async () => tree.root.findAllByType("button").find(button => button.children.includes("Start task"))!.props.onClick());
    const form = tree.root.findByProps({ "aria-label": "Review task brief" }).findByType("form");
    assert.ok(form.findByType("button").children.includes("Validate task preview"));
    await act(async () => form.props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(previews, [[]]);
    assert.equal(starts.length, 0);
    assert.ok(form.findByType("button").children.includes("Confirm and start reviewed task"));
    await act(async () => form.props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(starts, [{ pins: [], digest: "explicit-empty-v2" }]);
  }, data);
});

test("selected-memory preview displays exact IDs and enforces lower server cap", async () => {
  const data = fixture([{ ...record, message_sequence: 1 }]);
  const facts: MemoryFact[] = ["a", "b", "c", "expired"].map((id, index) => ({
    id: "fact-" + id, namespace: "project", key: id, value: "Synthetic memory " + id,
    language: "en", version: 2, active: index < 3,
  }));
  Object.assign(data.client, {
    memory: async () => ({ enabled: true, facts, max_selected_facts: 2 }),
    conversationHistory: async () => ({ items: [{
      id: "message-1", conversation_id: record.id, sequence: 1, text: "Create a report", created_at: timestamp,
      selected_sources: [], resource_links: [],
    }] }),
  });
  await mount(async tree => {
    const pick = (id: string) => tree.root.findByProps({ "aria-label": "Use memory project / " + id + " in next task" });
    assert.equal(pick("expired").props.disabled, true);
    for (const id of ["a", "b"]) await act(async () => pick(id).props.onChange({ target: { checked: true } }));
    assert.equal(pick("c").props.disabled, true);
    const preview = tree.root.findByProps({ "aria-label": "Selected task memories" });
    assert.deepEqual(preview.findAllByType("code").map(node => node.children.join("")), ["fact-a", "fact-b"]);
    // A queued event must not exceed the configured cap even if delivered
    // after the checkbox became disabled.
    await act(async () => pick("c").props.onChange({ target: { checked: true } }));
    assert.equal(pick("c").props.checked, false);
    await act(async () => pick("a").props.onChange({ target: { checked: false } }));
    assert.equal(pick("c").props.disabled, false);
  }, data);
});

for (const enabled of [true, false]) {
  test(`task brief confirmation binds ${enabled ? "explicit empty" : "legacy omitted"} memory selection`, async () => {
    const data = fixture([{ ...record, message_sequence: 1 }]);
    const brief = { objective: "Create a report", deliverables: ["Report"], constraints: [],
      source_ids: [] as string[], output_language: "en" };
    const previews: Array<MemoryPin[] | undefined> = [];
    const admissions: Array<{ pins: MemoryPin[] | undefined; digest: string | undefined }> = [];
    Object.assign(data.client, {
      memory: async () => ({ enabled, facts: [] }),
      conversationHistory: async () => ({ items: [{
        id: "message-1", conversation_id: record.id, sequence: 1, text: "Create a report",
        created_at: timestamp, selected_sources: [], resource_links: [],
      }] }),
      proposeConversationTaskBrief: async () => ({ state: "ready", brief,
        canonical_digest: "legacy-digest", memory_pins: [] }),
      previewConversationTaskBrief: async (...args: Parameters<CoworkerClient["previewConversationTaskBrief"]>) => {
        previews.push(args[5]);
        return { state: "ready", brief: args[3], canonical_digest: "explicit-empty-digest", memory_pins: args[5] };
      },
      dispatchConversationMessage: async (...args: Parameters<CoworkerClient["dispatchConversationMessage"]>) => {
        admissions.push({ pins: args[4], digest: args[6] });
      },
    });
    await mount(async tree => {
      await act(async () => tree.root.findAllByType("button").find(button => button.children.includes("Start task"))!.props.onClick());
      const review = tree.root.findByProps({ "aria-label": "Review task brief" });
      const submit = () => act(async () => review.findByType("form").props.onSubmit({ preventDefault() {} }));
      assert.equal(admissions.length, 0);
      if (enabled) {
        assert.ok(review.findByType("button").children.includes("Validate task preview"));
        await submit();
        assert.deepEqual(previews, [[]]);
        assert.equal(admissions.length, 0);
      }
      assert.ok(review.findByType("button").children.includes("Confirm and start reviewed task"));
      await submit();
      assert.deepEqual(admissions, enabled
        ? [{ pins: [], digest: "explicit-empty-digest" }]
        : [{ pins: undefined, digest: "legacy-digest" }]);
      if (!enabled) assert.deepEqual(previews, []);
    }, data);
  });
}


for (const unavailable of ["pending", "error"] as const) {
  test(`unknown memory capability (${unavailable}) requires explicit empty reviewed selection`, async () => {
    const data = fixture([{ ...record, message_sequence: 1 }]);
    const brief = { objective: "Create a report", deliverables: ["Report"], constraints: [],
      source_ids: [] as string[], output_language: "en" };
    const previews: Array<MemoryPin[] | undefined> = [];
    const admissions: Array<{ pins: MemoryPin[] | undefined; digest: string | undefined }> = [];
    Object.assign(data.client, {
      memory: async () => {
        if (unavailable === "error") throw new Error("Memory endpoint unavailable");
        return new Promise<{ enabled: boolean; facts: MemoryFact[] }>(() => {});
      },
      conversationHistory: async () => ({ items: [{
        id: "message-1", conversation_id: record.id, sequence: 1, text: "Create a report",
        created_at: timestamp, selected_sources: [], resource_links: [],
      }] }),
      proposeConversationTaskBrief: async () => ({ state: "ready", brief,
        canonical_digest: "legacy-digest", memory_pins: [] }),
      previewConversationTaskBrief: async (...args: Parameters<CoworkerClient["previewConversationTaskBrief"]>) => {
        previews.push(args[5]);
        return { state: "ready", brief: args[3], canonical_digest: "explicit-empty-digest", memory_pins: args[5] };
      },
      dispatchConversationMessage: async (...args: Parameters<CoworkerClient["dispatchConversationMessage"]>) => {
        admissions.push({ pins: args[4], digest: args[6] });
      },
    });
    await mount(async tree => {
      await act(async () => tree.root.findAllByType("button").find(button => button.children.includes("Start task"))!.props.onClick());
      const review = tree.root.findByProps({ "aria-label": "Review task brief" });
      const submit = () => act(async () => review.findByType("form").props.onSubmit({ preventDefault() {} }));
      assert.ok(review.findByType("button").children.includes("Validate task preview"));
      await submit();
      assert.deepEqual(previews, [[]]);
      assert.equal(admissions.length, 0);
      await submit();
      assert.deepEqual(admissions, [{ pins: [], digest: "explicit-empty-digest" }]);
    }, data);
  });
}

test("first Work submission in a project uses its accepted turn exactly once and waits for review", async () => {
  const data = fixture();
  const events: string[] = [];
  const items: ConversationMessageRecord[] = [];
  const project = { id: "p", name: "Planning", revision: 1, resources: [] };
  Object.assign(data.client, {
    project: async () => project,
    linkProjectResource: async (id: string, type: string, link: string) => {
      events.push([id, type, link].join("/"));
      return { ...project, resources: [{ resource_type: type, resource_id: link }] };
    },
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true, agent_runtime: true, runtime_v3: true },
      editor_route_support: { conversation_task_briefs: true, weekly_briefing_create: true } }),
    conversationHistory: async () => ({ items: [...items] }),
    conversations: async () => ({ items: items.length ? [{ ...record, message_sequence: 1 }] : [] }),
    appendConversationMessage: async (id: string, text: string) => {
      events.push("append");
      items.push({ id: "m", conversation_id: id, sequence: 1, text, selected_sources: [], resource_links: [], created_at: timestamp });
      return items[0];
    },
    replyToConversationMessage: async () => { events.push("reply"); },
    proposeConversationTaskBrief: async (...args: unknown[]) => {
      events.push(args.slice(0, 4).join("/"));
      return { state: "ready", canonical_digest: "approved-preview",
        brief: { objective: "Draft the report", constraints: [], deliverables: ["Report"], source_ids: [], output_language: "bn" } };
    },
  });
  await mount(async tree => {
    const composer = tree.root.findByProps({ id: "cw-conversation-message" });
    await act(async () => composer.props.onChange({ target: { value: "রিপোর্ট লিখুন" } }));
    for (const label of ["Work", "Chat with Rukh", "Work"]) {
      await act(async () => tree.root.findByProps({ "aria-label": label }).props.onClick());
      assert.equal(composer.props.value, "রিপোর্ট লিখুন");
      assert.deepEqual(events, []);
    }
    const submit = () => tree.root.findByProps({ "aria-label": "Message composer" }).props.onSubmit({ preventDefault() {} });
    await act(async () => { await Promise.all([submit(), submit()]); });
    assert.deepEqual(events, ["p/conversation/conversation-1", "append", "conversation-1/m/1/p"]);
    assert.equal(data.calls.creates.length, 1);
    assert.equal(data.calls.dispatches, 0);
    assert.equal(tree.root.findAllByProps({ "aria-label": "Review task brief" }).length, 1);
  }, data, {}, "?project=p");
});

test("disabled Work and unsupported Chat require an explicit alternative, Save only never asks or proposes", async () => {
  const data = fixture();
  const manifest = await data.client.workspaceManifest();
  manifest.artifacts.push({ artifact_id: "zip", name: "archive.zip", available: true, sha256: "a".repeat(64), trust: "untrusted_source" });
  const calls: string[] = [];
  Object.assign(data.client, {
    workspaceManifest: async () => manifest,
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true, grounded_conversation_replies: true, agent_runtime: false } }),
    replyToConversationMessage: async () => calls.push("reply"),
    proposeConversationTaskBrief: async () => calls.push("proposal"),
  });
  await mount(async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Work" }).props.onClick());
    await send(tree, "Archive");
    await act(async () => tree.root.findByProps({ "aria-label": "Chat with Rukh" }).props.onClick());
    await act(async () => tree.root.findByProps({ "aria-label": "Attach generated artifact archive.zip" }).props.onChange({ target: { checked: true } }));
    await send(tree, "Archive");
    assert.equal(data.calls.messages.length, 0);
    await act(async () => tree.root.findByProps({ "aria-label": "Save only" }).props.onClick());
    await send(tree, "Archive");
    assert.equal(data.calls.messages.length, 1);
    assert.deepEqual(calls, []);
    assert.equal(data.calls.dispatches, 0);
  }, data);
});

test("stale runtime manifest cannot offer unimplemented task-brief routes despite enabled Agent flags", async () => {
  const { data, proposals, previews } = handoffFixture();
  // Production's older manifest advertised these broad flags, not the reviewed
  // proposal/preview route contract introduced by later API code.
  Object.assign(data.client, {
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true, agent_runtime: true, runtime_v3: true } }),
  });
  await mount(async tree => {
    assert.equal(tree.root.findAllByProps({ "aria-label": "Turn into work" }).length, 0);
    await act(async () => tree.root.findByProps({ "aria-label": "Work" }).props.onClick());
    await send(tree, "Draft the document");
    assert.equal(data.calls.messages.length, 0);
    assert.deepEqual(proposals, []);
    assert.deepEqual(previews, []);
    await act(async () => tree.root.findByProps({ "aria-label": "Save only" }).props.onClick());
    await send(tree, "Draft the document");
    assert.equal(data.calls.messages.length, 1);
    assert.equal(data.calls.dispatches, 0);
  }, data);
});

for (const supported of [false, true]) {
  test(`${supported ? "matching" : "stale"} runtime manifest gates new weekly briefing creation independently in a linked project`, async () => {
    const conversationId = "12345678-1234-4234-8234-123456789012";
    const data = fixture([{ ...record, id: conversationId, message_sequence: 1 }]);
    let preflight = 0;
    const project = { id: "p", name: "Planning", revision: 1, resources: [
      { resource_type: "conversation", resource_id: conversationId },
      { resource_type: "document", resource_id: "doc", title: "Plan" },
    ] };
    Object.assign(data.client, {
      project: async () => project,
      runtimeManifest: async () => ({
        capabilities: { conversation_replies: true, agent_runtime: true, runtime_v3: true, personal_goals: true, automations: true },
        ...(supported ? { editor_route_support: { weekly_briefing_create: true } } : {}),
      }),
      conversationHistory: async () => ({ items: [{
        id: "m", conversation_id: conversationId, sequence: 1, text: "Every Thursday at 09:00 Dhaka time make a Spanish project brief",
        created_at: timestamp, selected_sources: [], resource_links: [],
      }] }),
      goals: async () => { preflight++; return { enabled: true, goals: [] }; },
      automations: async () => ({ enabled: true, automations: [] }),
      connectorReadGrants: async () => ({ enabled: false, grants: [] }),
    });
    await mount(async tree => {
      const review = tree.root.findAllByType("button").filter(button => button.children.includes("Review weekly briefing"));
      assert.equal(review.length, supported ? 1 : 0);
      assert.equal(preflight, 0);
      assert.equal(JSON.stringify(tree.toJSON()).includes("Weekly briefing creation is unavailable"), !supported);
      if (supported) {
        await act(async () => review[0].props.onClick());
        assert.equal(preflight, 1);
      }
    }, data, {}, "?project=p&conversation=" + conversationId);
  });
}

function handoffFixture() {
  const data = fixture();
  const items: ConversationMessageRecord[] = [1, 2].map(sequence => ({
    id: "m" + sequence, sequence, text: "Meeting " + sequence, conversation_id: record.id, created_at: timestamp,
    assistant_reply: { state: "completed", text: "Nadia Rahman · BDT 48,500 · 17 December 2026" },
    selected_sources: [], resource_links: [],
  }));
  const proposals: string[] = [];
  const previews: unknown[] = [];
  const brief = { objective: "Write the decision report", deliverables: ["Report", "Team email"],
    relevant_message_ids: ["m1", "m2"], constraints: ["Do not send"], source_ids: [],
    output_language: "auto", interaction_language: "bn", source_languages: ["en"], timezone: "Asia/Dhaka",
    deliverable_languages: { Report: "bn", "Team email": "en" } };
  Object.assign(data.client, {
    runtimeManifest: async () => ({ capabilities: { conversation_replies: true, agent_runtime: true, runtime_v3: true },
      editor_route_support: { conversation_task_briefs: true, weekly_briefing_create: true } }),
    conversations: async () => ({ items: [{ ...record, message_sequence: items.length }] }),
    conversationHistory: async () => ({ items: [...items] }),
    appendConversationMessage: async (id: string, text: string, key: string) => {
      data.calls.messages.push({ id, text, key });
      const item = { ...items[0], text, sequence: items.length + 1, id: "m" + (items.length + 1), assistant_reply: null };
      items.push(item);
      return item;
    },
    proposeConversationTaskBrief: async (_id: string, message: string) => {
      proposals.push(message);
      return { state: "ready", brief, canonical_digest: "old-digest" };
    },
    previewConversationTaskBrief: async (...args: Parameters<CoworkerClient["previewConversationTaskBrief"]>) => {
      previews.push(args[3]);
      return { state: "ready", brief: args[3], canonical_digest: "new-digest" };
    },
  });
  return { data, items, proposals, previews, brief };
}

test("Turn into work reuses latest, preserves independent languages on rename, invalidates the digest", async () => {
  const { data, proposals, previews, brief } = handoffFixture();
  await mount(async tree => {
    await act(async () => tree.root.findAllByProps({ "aria-label": "Turn into work" })[1].props.onClick());
    assert.deepEqual(proposals, ["m2"]);
    assert.equal(data.calls.messages.length, 0);
    const form = tree.root.findByProps({ "aria-label": "Review task brief" }).findByType("form");
    const rename = (value: string) => act(async () => form.findByProps({ "aria-label": "Task deliverables" }).props.onChange({ target: { value } }));
    await rename("Report\nReport");
    assert.equal(form.findByType("button").props.disabled, true);
    await rename("Report\nLetter");
    await act(async () => form.findByProps({ "aria-label": "Language for Letter" }).props.onChange({ target: { value: "ar" } }));
    await act(async () => form.props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(previews, [{ ...brief, deliverables: ["Report", "Letter"], deliverable_languages: { Report: "bn", Letter: "ar" } }]);
    assert.equal(data.calls.dispatches, 0);
  }, data);
});

test("older answers require one user follow-up, never another reply or silently starting work", async () => {
  const { data, proposals } = handoffFixture();
  await mount(async tree => {
    await act(async () => tree.root.findAllByProps({ "aria-label": "Turn into work" })[0].props.onClick());
    assert.equal(data.calls.messages.length, 0);
    assert.equal(proposals.length, 0);
    const instruction = "আগের রিপোর্টটা রেখো। শুধু ইমেইলটা আরবিতে লিখো।";
    await send(tree, instruction);
    assert.deepEqual(data.calls.messages.map(value => value.text), [instruction]);
    assert.deepEqual(proposals, ["m3"]);
    assert.equal(data.calls.dispatches, 0);
  }, data);
});

test("reconnect reads the completed reply before asking the inference endpoint again", async () => {
  const { data, items } = handoffFixture();
  let inferences = 0;
  Object.assign(data.client, { replyToConversationMessage: async () => { inferences++; throw new Error("Lost stream"); } });
  await mount(async tree => {
    await send(tree, "What was agreed?");
    items[2].assistant_reply = { state: "completed", text: "Recovered from history" };
    await act(async () => tree.root.findByProps({ "aria-label": "Retry AI reply" }).props.onClick());
    assert.equal(inferences, 1);
    assert.equal(data.calls.messages.length, 1);
    assert.match(JSON.stringify(tree.toJSON()), /Recovered from history/);
  }, data);
});

test("two simultaneous confirms with a lost acknowledgement recover one existing run", async () => {
  const { data, items } = handoffFixture();
  data.client.dispatchConversationMessage = async () => {
    data.calls.dispatches++;
    items[1].resource_links = [{ resource_type: "agent_run", resource_id: "existing" }];
    throw new Error("Response lost");
  };
  await mount(async tree => {
    await act(async () => tree.root.findAllByProps({ "aria-label": "Turn into work" })[1].props.onClick());
    const form = tree.root.findByProps({ "aria-label": "Review task brief" }).findByType("form");
    await act(async () => {
      form.props.onSubmit({ preventDefault() {} });
      form.props.onSubmit({ preventDefault() {} });
    });
    assert.equal(data.calls.dispatches, 1);
    assert.equal(data.calls.messages.length, 0);
    assert.deepEqual(data.calls.reads, ["existing"]);
    assert.equal(tree.root.findAllByProps({ "aria-label": "Review task brief" }).length, 0);
  }, data);
});

test("offline proposals preserve an editable objective without claiming approval", async () => {
  const { data } = handoffFixture();
  Object.assign(data.client, { proposeConversationTaskBrief: async () => { throw new Error("Offline"); } });
  await mount(async tree => {
    await act(async () => tree.root.findByProps({ "aria-label": "Work" }).props.onClick());
    await send(tree, "Make the report");
    const form = tree.root.findByProps({ "aria-label": "Review task brief" }).findByType("form");
    assert.equal(form.findAllByType("textarea")[0].props.value, "Make the report");
    assert.ok(form.findByType("button").children.includes("Validate task preview"));
    assert.equal(data.calls.dispatches, 0);
  }, data);
});

for (const available of [true, false]) {
  test(`Ask about a verified output ${available ? "attaches once without executing" : "rejects revoked access"}`, async () => {
    const taskId = "10000000-0000-4000-8000-000000000001";
    const artifact = { id: "20000000-0000-4000-8000-000000000001", filename: "বাংলা প্রতিবেদন.docx",
      content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      byte_size: 200, sha256: "a".repeat(64) };
    const source = { artifact_id: artifact.id, name: artifact.filename, sha256: artifact.sha256, available,
      trust: "untrusted_source" as const };
    const data = fixture([{ ...record, message_sequence: 1 }]);
    const oldManifest = await data.client.workspaceManifest();
    let manifestReads = 0, replies = 0, proposals = 0;
    const history: ConversationMessageRecord[] = [{ id: "old-message", conversation_id: record.id, sequence: 1,
      text: "Prepare a report", selected_sources: [], resource_links: [{ resource_type: "agent_run", resource_id: "run-1" }],
      created_at: timestamp }];
    const selectedIds: string[][] = [];
    data.client.workspaceManifest = async () => ++manifestReads === 1 ? oldManifest : { ...oldManifest, artifacts: [source] };
    data.client.conversationHistory = async () => ({ items: [...history] });
    data.client.agentRun = async id => ({ id, state: "completed", final_state: "completed", message: "Ready", plan: [],
      tool_results: [{ invocation_id: "receipt-1", tool: "document.create", status: "completed", resource_type: "task",
        resource_id: taskId, summary: {} }] } as unknown as AgentRun);
    Object.assign(data.client, {
      runtimeManifest: async () => ({ capabilities: { conversation_replies: true, grounded_conversation_replies: true,
        agent_runtime: true, runtime_v3: true }, editor_route_support: { conversation_task_briefs: true, weekly_briefing_create: true } }),
      task: async () => ({ id: taskId, state: "completed", artifacts: [artifact] }),
      proposeConversationTaskBrief: async () => { proposals++; },
      replyToConversationMessage: async () => { replies++; return { state: "completed", text: "The deadline is 17 December. [[src-1]]",
        sources: [{ source_id: "src-1", label: artifact.filename, resource_type: "artifact" }] }; },
      appendConversationMessage: async (id: string, text: string, key: string, sources: string[] = []) => {
        data.calls.messages.push({ id, text, key }); selectedIds.push(sources);
        const saved = { id: "follow-up", conversation_id: id, sequence: 2, text, created_at: timestamp,
          selected_sources: sources.map(resource_id => ({ resource_id, resource_type: "artifact", sha256: artifact.sha256 })),
          resource_links: [] };
        history.push(saved); return saved;
      },
    });
    await mount(async tree => {
      await act(async () => tree.root.findByProps({ "aria-label": "Work" }).props.onClick());
      await act(async () => tree.root.findByProps({ id: "cw-conversation-message" }).props.onChange({ target: { value: "Which deadline needs attention?" } }));
      const ask = () => tree.root.findByProps({ "aria-label": "Ask about this file: " + artifact.filename });
      await act(async () => ask().props.onClick());
      assert.equal(manifestReads, 2);
      assert.equal(data.calls.messages.length, 0);
      assert.equal(data.calls.dispatches, 0);
      assert.equal(replies, 0);
      assert.equal(proposals, 0);
      assert.equal(tree.root.findByProps({ id: "cw-conversation-message" }).props.value, "Which deadline needs attention?");
      if (!available) {
        assert.match(JSON.stringify(tree.toJSON()), /no longer available as a Chat source/);
        assert.equal(tree.root.findAllByProps({ "aria-label": "Selected attachments" }).length, 0);
        assert.equal(tree.root.findByProps({ "aria-label": "Work" }).props["aria-pressed"], true);
        return;
      }
      assert.equal(tree.root.findByProps({ "aria-label": "Chat with Rukh" }).props["aria-pressed"], true);
      await act(async () => ask().props.onClick());
      assert.equal(tree.root.findAllByProps({ "aria-label": "Remove " + artifact.filename }).length, 1);
      await act(async () => tree.root.findByProps({ "aria-label": "Remove " + artifact.filename }).props.onClick());
      assert.equal(tree.root.findAllByProps({ "aria-label": "Selected attachments" }).length, 0);
      await act(async () => ask().props.onClick());
      await act(async () => tree.root.findByProps({ "aria-label": "Message composer" }).props.onSubmit({ preventDefault() {} }));
      assert.deepEqual(selectedIds, [[artifact.id]]);
      assert.equal(data.calls.messages.length, 1);
      assert.equal(replies, 1);
      assert.equal(data.calls.dispatches, 0);
      assert.equal(proposals, 0);
      assert.match(JSON.stringify(tree.toJSON()), /The deadline is 17 December/);
    }, data);
  });
}
