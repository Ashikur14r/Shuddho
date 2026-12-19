import assert from "node:assert/strict";
import { before, after, test } from "node:test";
import { createHash, randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { chromium } from "playwright";

// Real Writing and Coworker React entry points; replace only their HTTP boundary.
// The companion Python suite exercises ownership, idempotency and provenance on
// the actual FastAPI/repository routes with a migrated database.
let server, browser, base;
before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    configFile: fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, strictPort: false },
    define: {
      "import.meta.env.VITE_COWORKER_ENABLED": '"true"',
      "import.meta.env.VITE_SUPABASE_URL": '"https://identity.example.test"',
      "import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY": '"sb_publishable_writing_test"',
      "import.meta.env.VITE_COWORKER_API_BASE_URL": '"/backend"',
      "import.meta.env.VITE_COWORKER_APP_URL": '"/coworker"',
      "import.meta.env.VITE_API_BASE_URL": '"/backend"',
    },
  });
  await server.listen();
  base = `http://127.0.0.1:${server.httpServer.address().port}`;
  browser = await chromium.launch({ headless: true,
    ...(process.env.SHUDDHO_TEST_BROWSER ? { executablePath: process.env.SHUDDHO_TEST_BROWSER } : {}),
  });
});
after(async () => { await browser?.close(); await server?.close(); });

const userId = "00000000-0000-4000-8000-000000000001";
const projectId = "00000000-0000-4000-8000-000000000002";
const chatId = "00000000-0000-4000-8000-000000000003";
const artifactId = "00000000-0000-4000-8000-000000000004";
const now = "2026-12-06T00:00:00Z";
const digest = value => createHash("sha256").update(value).digest("hex");
const chat = (id = chatId, title = "Original conversation") => ({ id, title, message_sequence: 0, created_at: now, updated_at: now });
const link = (kind, id) => ({ resource_type: kind, resource_id: id, title: kind });

async function fixture(options = {}) {
  const context = await browser.newContext({ viewport: { width: 1365, height: 960 } });
  const session = {
    access_token: "test-owner-token", refresh_token: "test-refresh-token", token_type: "bearer",
    expires_in: 3600, expires_at: Math.floor(Date.now() / 1000) + 3600,
    user: { id: userId, email: "writer@example.test", aud: "authenticated", app_metadata: {}, user_metadata: {}, created_at: now },
  };
  await context.addInitScript(value => { localStorage.setItem("sb-identity-auth-token", JSON.stringify(value)); }, session);
  await context.route("https://identity.example.test/auth/v1/**", route => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(session.user) }));
  const state = {
    documents: new Map(), conversations: new Map(options.existing ? [[chatId, chat()]] : []),
    messages: new Map(), uploadKeys: new Map(), createKeys: new Map(), messageKeys: new Map(),
    uploads: 0, creates: 0, appends: 0, metadataReads: 0, loseMessage: Boolean(options.loseMessage),
    loseUpload: Boolean(options.loseUpload), stale: options.stale,
    project: { id: projectId, name: "Writing project", description: "Keep this project context.", revision: 1,
      created_at: now, updated_at: now, resources: options.existing ? [link("conversation", chatId)] : [] },
    artifactText: "পুরোনো খসড়াটি একই প্রকল্পে সম্পাদনা করুন।",
  };
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/backend/**", async route => {
    const request = route.request();
    const method = request.method();
    const path = new URL(request.url()).pathname.replace(/^\/backend/, "");
    const json = (value, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(value) });
    const denied = (message = "This item was not found in your workspace.", status = 404, code = "not_found") => json({ error: { message, code } }, status);
    if (path === "/api/v1/tasks") return json({ tasks: [] });
    if (path === "/api/v1/documents") {
      if (method === "GET") return json({ documents: [...state.documents.values()].filter(item => item.state === "uploaded") });
      const payload = request.postDataJSON();
      const key = request.headers()["idempotency-key"];
      if (key && state.uploadKeys.has(key)) return json(state.documents.get(state.uploadKeys.get(key)), 201);
      const record = { ...payload, id: randomUUID(), version_id: randomUUID(), kind: "txt", state: "awaiting_upload", created_at: now };
      state.uploads++;
      state.documents.set(record.id, record);
      if (key) state.uploadKeys.set(key, record.id);
      return json(record, 201);
    }
    const docMatch = path.match(/^\/api\/v1\/documents\/([^/]+)(\/content)?$/);
    if (docMatch) {
      if (options.staleMetadata && method === "GET" && !docMatch[2]) return denied("Not Found");
      const record = state.documents.get(docMatch[1]);
      if (!record || record.deleted || record.expired) return denied();
      if (docMatch[2] && method === "PUT") {
        record.body = request.postDataBuffer().toString("utf8");
        record.state = "uploaded";
        if (state.loseUpload) { state.loseUpload = false; return route.abort("connectionreset"); }
      }
      return json(record);
    }
    if (path === "/api/v1/workspace-manifest") return json({
      schema_version: 1, workspace_id: userId, workspace_name: "Private workspace", revision_sha256: "a".repeat(64),
      documents: [...state.documents.values()].filter(item => item.state === "uploaded").map(item => ({
        document_id: item.id, version_id: item.version_id, version: 1, name: item.filename, sha256: item.sha256,
        available: !item.deleted && !item.expired, trust: "untrusted_source",
      })), artifacts: [], memory: [], truncated: { documents: false, artifacts: false, memory: false },
    });
    if (path === "/api/v1/conversations") {
      if (method === "GET") return json({ items: [...state.conversations.values()] });
      const key = request.headers()["idempotency-key"];
      if (state.createKeys.has(key)) return json(state.conversations.get(state.createKeys.get(key)), 200);
      const record = chat(randomUUID(), request.postDataJSON().title);
      state.conversations.set(record.id, record); state.createKeys.set(key, record.id); state.creates++;
      return json(record, 201);
    }
    const conversationMatch = path.match(/^\/api\/v1\/conversations\/([^/]+)(\/messages|\/activity)?$/);
    if (conversationMatch) {
      const record = state.conversations.get(conversationMatch[1]);
      if (!record) return denied();
      if (conversationMatch[2] === "/activity") return json({ items: [], next_cursor: null, has_more: false });
      if (conversationMatch[2] === "/messages") {
        if (method === "GET") return json({ items: state.messages.get(record.id) ?? [], next_cursor: record.message_sequence });
        const payload = request.postDataJSON();
        const key = `${record.id}:${payload.client_request_key}`;
        let message = state.messageKeys.get(key);
        if (!message) {
          message = { id: randomUUID(), conversation_id: record.id, sequence: ++record.message_sequence, text: payload.text,
            selected_sources: payload.selected_resource_ids.map(id => ({ resource_id: id, resource_type: "document_version", trust: "untrusted_source" })),
            resource_links: [], assistant_reply: null, created_at: now };
          state.messageKeys.set(key, message); state.messages.set(record.id, [...state.messages.get(record.id) ?? [], message]); state.appends++;
        }
        if (state.loseMessage) { state.loseMessage = false; return route.abort("connectionreset"); }
        return json(message, 201);
      }
      return json(record);
    }
    if (path === `/api/v1/projects/${projectId}`) return options.projectUnavailable ? denied() : json(state.project);
    if (path === `/api/v1/projects/${projectId}/resources`) {
      const payload = request.postDataJSON();
      if (state.stale) {
        state.project.revision++;
        if (state.stale === "changed") state.project.description = "Changed by another tab.";
        state.stale = null;
        return denied("This project changed elsewhere. Refresh and review it before trying again.", 409, "project_revision_conflict");
      }
      if (state.project.resources.some(item => item.resource_type === payload.resource_type && item.resource_id === payload.resource_id)) return json(state.project);
      if (payload.expected_revision !== state.project.revision) return denied("Project revision conflict.", 409, "project_revision_conflict");
      state.project.resources.push(link(payload.resource_type, payload.resource_id)); state.project.revision++;
      return json(state.project);
    }
    if (path === `/api/v1/artifacts/${artifactId}`) {
      state.metadataReads++;
      if (options.artifactUnavailable || options.staleMetadata) return denied();
      return json({ artifact: { id: artifactId, filename: "old-draft.txt", content_type: "text/plain", byte_size: Buffer.byteLength(state.artifactText), sha256: digest(state.artifactText), created_at: "2020-01-01T00:00:00Z" },
        task_id: randomUUID(), origin: { conversation_id: chatId, project_id: projectId } });
    }
    if (path === `/api/v1/artifacts/${artifactId}/download`) return json({ url: null, content_path: `/api/v1/artifacts/${artifactId}/content` });
    if (path === `/api/v1/artifacts/${artifactId}/content`) return route.fulfill({ status: 200, contentType: "text/plain", body: state.artifactText });
    if (path === "/api/v1/me") return json({ account_id: userId, workspace_name: "Private workspace", preferences: {}, usage: { tasks_today: 0 }, limits: { daily_tasks: 20, upload_bytes: 8388608 } });
    if (path === "/api/v1/skills") return json({ skills: [], upload_formats: ["txt"] });
    if (path === "/api/v1/runtime-manifest") {
      const requested = new URL(request.url()).searchParams.get("editor_route_support") === "true";
      return json({
        capabilities: { conversation_replies: false, grounded_conversation_replies: false, projects: true },
        ...(requested && !options.staleMetadata ? { editor_route_support: { document_metadata: true, artifact_metadata: true } } : {}),
      });
    }
    if (path === "/api/v1/memory") return json({ enabled: false, facts: [] });
    if (path.startsWith("/health")) return json({ ok: true });
    if (path === "/api/check") return json({ suggestions: [], correctedText: request.postDataJSON().text ?? "", warnings: [] });
    return json({ items: [], enabled: false, facts: [], runs: [] });
  });
  return { page, state, errors, async close() { await context.close(); } };
}

async function draft(page, query = `?project=${projectId}`, text = "A reviewed document. বাংলা খসড়া।") {
  await page.goto(base + "/writing" + query);
  await page.getByText("Private workspace", { exact: true }).waitFor();
  await page.getByRole("button", { name: "New document", exact: true }).first().click();
  await page.getByRole("textbox", { name: "Bangla editor", exact: true }).fill(text);
}
const send = page => page.getByRole("button", { name: "Send to AI Coworker ↗", exact: true }).click();

test("project-only Writing handoff links its new conversation and exact saved copy before navigation", async () => {
  const f = await fixture();
  try {
    await draft(f.page);
    await send(f.page);
    await f.page.waitForURL(url => url.pathname === "/coworker" && url.searchParams.has("conversation"));
    const destination = new URL(f.page.url());
    const conversationId = destination.searchParams.get("conversation");
    assert.equal(destination.searchParams.get("project"), projectId);
    assert.ok(f.state.project.resources.some(item => item.resource_type === "conversation" && item.resource_id === conversationId), "the new conversation must be authoritatively linked before redirect");
    const saved = [...f.state.documents.values()][0];
    assert.ok(f.state.project.resources.some(item => item.resource_type === "document" && item.resource_id === saved.id));
    assert.equal(f.state.messages.get(conversationId)[0].selected_sources[0].resource_id, saved.version_id);
    await f.page.getByRole("region", { name: "Project context" }).waitFor();
    assert.equal(await f.page.getByText("This conversation is not linked to the selected project.", { exact: true }).count(), 0);
    assert.deepEqual(f.errors, []);
  } finally { await f.close(); }
});

test("stale metadata route rejects Writing handoff before mutations but preserves independent saving", async () => {
  const f = await fixture({ staleMetadata: true });
  try {
    await draft(f.page);
    await send(f.page);
    await f.page.getByText(/Editor handoff is unavailable on this server/).waitFor();
    assert.equal(f.state.uploads, 0);
    assert.equal(f.state.creates, 0);
    assert.equal(f.state.project.resources.length, 0);
    assert.equal(f.state.messages.size, 0);
    assert.equal(new URL(f.page.url()).pathname, "/writing");
    await f.page.getByRole("button", { name: "Save editor copy to workspace", exact: true }).click();
    await f.page.getByText("Saved to workspace", { exact: true }).waitFor();
    assert.equal(f.state.uploads, 1);
    assert.equal(f.state.creates, 0);
    assert.deepEqual(f.errors, []);
  } finally { await f.close(); }
});

test("saving then handing back to an existing project conversation attaches the saved version without another upload", async () => {
  const f = await fixture({ existing: true });
  try {
    await draft(f.page, `?project=${projectId}&conversation=${chatId}`);
    await f.page.getByRole("button", { name: "Save editor copy to workspace", exact: true }).click();
    await f.page.getByText("Saved to workspace", { exact: true }).waitFor();
    const saved = [...f.state.documents.values()][0];
    await send(f.page);
    await f.page.waitForURL(url => url.pathname === "/coworker");
    assert.equal(f.state.uploads, 1);
    assert.equal(f.state.creates, 0);
    assert.equal(f.state.messages.get(chatId)[0].selected_sources[0].resource_id, saved.version_id);
  } finally { await f.close(); }
});

test("a lost message response and tab reload reuse the upload, conversation and appended message", async () => {
  const f = await fixture({ loseMessage: true });
  try {
    await draft(f.page);
    await send(f.page);
    await f.page.getByRole("alert").filter({ hasText: /fetch|workspace|network/i }).first().waitFor();
    assert.equal(f.state.appends, 1);
    await f.page.reload();
    await f.page.getByRole("button", { name: "Continue editing", exact: true }).click();
    await send(f.page);
    await f.page.waitForURL(url => url.pathname === "/coworker");
    assert.equal(f.state.uploads, 1);
    assert.equal(f.state.creates, 1);
    assert.equal(f.state.appends, 1);
  } finally { await f.close(); }
});

test("fresh-tab old artifact opens through owned metadata and restores its originating conversation and project", async () => {
  const f = await fixture({ existing: true });
  try {
    await f.page.goto(base + `/writing?artifact_id=${artifactId}`);
    const editor = f.page.getByRole("textbox", { name: "Bangla editor", exact: true });
    await editor.waitFor();
    assert.equal(await editor.inputValue(), f.state.artifactText);
    assert.ok(f.state.metadataReads > 0, "old files must not depend on the latest 12 task outputs");
    await editor.fill(f.state.artifactText + " সম্পাদিত সংস্করণ।");
    await send(f.page);
    await f.page.waitForURL(url => url.pathname === "/coworker");
    assert.equal(new URL(f.page.url()).searchParams.get("conversation"), chatId);
    assert.equal(new URL(f.page.url()).searchParams.get("project"), projectId);
    assert.equal(f.state.creates, 0);
  } finally { await f.close(); }
});

test("artifact origin hints cannot substitute a different conversation", async () => {
  const f = await fixture({ existing: true });
  try {
    await f.page.goto(base + `/writing?artifact_id=${artifactId}&conversation=${randomUUID()}&project=${projectId}`);
    await f.page.getByRole("alert").filter({ hasText: /origin|match|conversation/i }).first().waitFor();
    assert.equal(f.state.uploads, 0);
    assert.equal(f.state.appends, 0);
    assert.equal(await f.page.getByRole("textbox", { name: "Bangla editor", exact: true }).isVisible(), false);
  } finally { await f.close(); }
});

test("stale project revision refetches unchanged context and completes the same handoff", async () => {
  const f = await fixture({ stale: "unrelated" });
  try {
    await draft(f.page);
    await send(f.page);
    await f.page.waitForURL(url => url.pathname === "/coworker");
    assert.equal(f.state.uploads, 1);
    assert.equal(f.state.creates, 1);
    assert.equal(f.state.appends, 1);
    assert.equal(f.state.project.resources.filter(item => item.resource_type === "conversation").length, 1);
  } finally { await f.close(); }
});

test("a stale revision that changed the target project conflicts without appending or navigating", async () => {
  const f = await fixture({ stale: "changed" });
  try {
    await draft(f.page);
    await send(f.page);
    await f.page.getByRole("alert").filter({ hasText: /project.*changed|changed.*project/i }).first().waitFor();
    assert.equal(new URL(f.page.url()).pathname, "/writing");
    assert.equal(f.state.appends, 0);
  } finally { await f.close(); }
});
