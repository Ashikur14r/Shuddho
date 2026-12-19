import assert from "node:assert/strict";
import { createHash } from "node:crypto";

const fixture = "http://127.0.0.1:8000/fixture/agent";

async function getJson(page, path) {
  const response = await page.request.get(fixture + path);
  assert.equal(response.ok(), true, `Fixture GET ${path} failed: ${response.status()}`);
  return response.json();
}

async function postJson(page, path) {
  const response = await page.request.post(fixture + path);
  assert.equal(response.ok(), true, `Fixture POST ${path} failed: ${response.status()}`);
  return response.json();
}

async function waitFor(check, description, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  let lastValue;
  while (Date.now() < deadline) {
    lastValue = await check();
    if (lastValue) return lastValue;
    await new Promise(resolve => setTimeout(resolve, 150));
  }
  throw new Error(`Timed out waiting for ${description}. Last value: ${JSON.stringify(lastValue)}`);
}

async function verifyRunFiles(turn, run, taskResponses) {
  const showProgress = turn.getByRole("button", { name: "Show coworker progress", exact: true });
  if (await showProgress.isVisible()) await showProgress.click();
  const progress = turn.getByRole("region", { name: "Coworker progress", exact: true });
  await progress.getByRole("status").filter({ hasText: /^Completed$/ }).waitFor();

  const receipt = run.tool_receipts[0];
  assert.equal(receipt.status, "completed");
  assert.equal(receipt.resource_type, "task");
  const response = await waitFor(() => taskResponses.get(receipt.resource_id),
    `the public task response for ${run.goal}`);
  assert.equal(response.ok(), true, `Task read failed: ${response.status()}`);
  const task = await response.json();
  assert.equal(task.id, receipt.resource_id, "inline files must belong to this run's persisted task receipt");
  assert.equal(task.state, "completed");
  assert.deepEqual(task.artifacts.map(artifact => artifact.filename).sort(),
    ["document.docx", "document.pdf", "document.txt", "source-manifest.json"]);

  const files = progress.getByRole("region", { name: "Verified output files", exact: true });
  await files.waitFor();
  const rows = files.locator("[data-artifact-id]");
  await waitFor(async () => await rows.count() === task.artifacts.length,
    `all persisted files in ${run.goal}'s own conversation turn`);
  assert.deepEqual((await rows.evaluateAll(elements => elements.map(element => element.dataset.artifactId))).sort(),
    task.artifacts.map(artifact => artifact.id).sort(), "file identities must not leak across conversation turns");
  for (const artifact of task.artifacts) {
    const row = files.locator(`[data-artifact-id="${artifact.id}"]`);
    assert.equal(await row.getByRole("button", { name: `Download ${artifact.filename}`, exact: true }).isVisible(), true);
    const writing = row.getByRole("link", { name: "Open in Writing Assistant", exact: true });
    if (artifact.filename === "document.txt") {
      assert.equal(artifact.content_type.split(";")[0], "text/plain");
      assert.equal(await writing.isVisible(), true);
      assert.equal(await writing.getAttribute("href"), `/writing?artifact_id=${artifact.id}`);
    } else {
      assert.equal(await writing.count(), 0, "native and manifest files must not open as plain text");
    }
  }
  return { ...task, artifacts: [...task.artifacts].sort((left, right) => left.id.localeCompare(right.id)) };
}

async function verifyFileDownload(page, turn, artifact) {
  const pendingDownload = page.waitForEvent("download");
  await turn.locator(`[data-artifact-id="${artifact.id}"]`)
    .getByRole("button", { name: `Download ${artifact.filename}`, exact: true }).click();
  const download = await pendingDownload;
  assert.equal(download.suggestedFilename(), artifact.filename);
  const stream = await download.createReadStream();
  assert.ok(stream, "the real download must provide file bytes");
  const chunks = [];
  for await (const chunk of stream) chunks.push(Buffer.from(chunk));
  const bytes = Buffer.concat(chunks);
  assert.equal(await download.failure(), null);
  assert.equal(bytes.length, artifact.byte_size);
  assert.equal(createHash("sha256").update(bytes).digest("hex"), artifact.sha256,
    "button downloads must match the persisted artifact's integrity receipt");
}

async function verifyCancelledFiles(turn) {
  const progress = turn.getByRole("region", { name: "Coworker progress", exact: true });
  await progress.getByRole("status").filter({ hasText: /^Cancelled$/ }).waitFor();
  assert.equal(await turn.getByRole("region", { name: "Verified output files", exact: true }).count(), 0);
  assert.equal(await turn.getByRole("button", { name: /^Download / }).count(), 0);
  assert.equal(await turn.getByRole("link", { name: "Open in Writing Assistant", exact: true }).count(), 0);
}

// The Day 4 admission boundary is review -> validated digest -> explicit confirmation.
// A preview alone must not launch an Agent run.
async function startReviewedTask(page, goal) {
  const turn = page.getByLabel("Conversation messages", { exact: true })
    .getByText(goal, { exact: true }).locator("xpath=ancestor::li");
  await turn.getByRole("button", { name: "Start task", exact: true }).click();
  const review = turn.getByRole("region", { name: "Review task brief", exact: true });
  const objective = review.getByRole("textbox", { name: "Task objective", exact: true });
  await objective.waitFor();
  assert.equal(await objective.inputValue(), goal,
    "the proposed brief must be bound to the selected conversation message");
  const unconfirmed = await getJson(page, "/runs");
  assert.equal(unconfirmed.runs.filter(run => run.goal === goal).length, 0,
    "proposing a task brief must not dispatch an Agent run");
  // Preserve the exact fixture goal so run identity and concurrent steering stay testable.
  await objective.fill(goal);
  // The proposed brief is already prevalidated. Editing any field must invalidate
  // that digest and require an explicit new server-side preview.
  await review.getByRole("textbox", { name: "Task constraints", exact: true })
    .fill("Keep the document concise.");
  assert.equal(await review.getByText(/^Validated preview:/).count(), 0,
    "Editing the brief must invalidate its previous digest.");
  const previewResponse = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === new URL(fixture).origin && url.pathname.endsWith("/task-brief/preview")
      && response.request().method() === "POST";
  });
  await review.getByRole("button", { name: "Validate task preview", exact: true }).click();
  const preview = await previewResponse;
  assert.equal(preview.ok(), true);
  const { canonical_digest } = await preview.json();
  assert.match(canonical_digest, /^[0-9a-f]{64}$/);
  await review.getByText(/^Validated preview: [0-9a-f]{12}…$/).waitFor();
  assert.equal(await review.getByText(`Validated preview: ${canonical_digest.slice(0, 12)}…`, { exact: true }).isVisible(), true,
    "The visible digest must match the reviewed server preview before confirmation.");
  const before = await getJson(page, "/runs");
  assert.equal(before.runs.filter(run => run.goal === goal).length, 0,
    "Reviewing a task must not admit an Agent run.");
  await review.getByRole("button", { name: "Confirm and start reviewed task", exact: true }).click();
  await waitFor(async () => {
    const snapshot = await getJson(page, "/runs");
    return snapshot.runs.filter(run => run.goal === goal).length === 1;
  }, `exactly one admitted Agent run for ${goal}`);
  await turn.getByRole("button", { name: "View Agent run", exact: true }).waitFor();
}

export async function verifyConversationAgentContinuity(page) {
  const taskA = "E2E Task A: Create a concise project document about the first milestone.";
  const taskB = "E2E Task B: Create a concise project document about the second milestone.";
  const taskC = "E2E Task C: Create a concise project document about the third milestone.";
  const steering = "Prioritize the Bangla summary and keep the document concise.";

  // History titles and the thread heading duplicate task text; verify message content only.
  const conversationMessage = text => page.getByLabel("Conversation messages", { exact: true }).getByText(text, { exact: true });

  await postJson(page, "/enable-v3");
  // Observe the real authenticated task reads made by the public conversation UI.
  // The fixture supplies run receipts; it does not invent the files shown below.
  const taskResponses = new Map();
  const rememberTaskResponse = response => {
    const url = new URL(response.url());
    const taskPath = /^\/api\/v1\/tasks\/([0-9a-f-]{36})$/i.exec(url.pathname);
    if (url.origin === new URL(fixture).origin && response.request().method() === "GET" && taskPath) {
      taskResponses.set(taskPath[1], response);
    }
  };
  page.on("response", rememberTaskResponse);
  try {
    // The previous chat mounted while v3 was off. Reopen it like a user after
    // rollout and verify the authenticated capabilities before testing admission.
    const [manifest] = await Promise.all([
      page.waitForResponse(response => response.url() === new URL("/api/v1/runtime-manifest?editor_route_support=true", fixture).href
        && response.request().method() === "GET" && response.ok()),
      page.reload(),
    ]);
    const { capabilities, editor_route_support } = await manifest.json();
    assert.equal(editor_route_support.conversation_task_briefs, true);
    assert.equal(capabilities.agent_runtime, true);
    assert.equal(capabilities.runtime_v3, true);

    // The visible "+" is decorative; aria-label defines the accessible name.
    const newChatButton = page.getByRole("button", { name: "New chat", exact: true });
    await newChatButton.waitFor();
    assert.equal((await newChatButton.innerText()).trim(), "+ New chat");
    await newChatButton.click();
    const composer = page.locator("#cw-conversation-message");
    await composer.waitFor();
    await composer.fill(taskA);
    await page.locator(".rukh-design-send").click();
    await conversationMessage(taskA).waitFor();
    await page.getByRole("button", { name: "Start task", exact: true }).waitFor();

    // Saving an ordinary message is not authorization to launch Agent work.
    let runs = await getJson(page, "/runs");
    assert.equal(runs.runs.filter(run => run.goal === taskA).length, 0);

    await startReviewedTask(page, taskA);
    await page.getByRole("button", { name: "Steer Agent task", exact: true }).first().waitFor();
    await waitFor(async () => {
      const calls = await getJson(page, "/planner-calls");
      return calls.calls.some(call => call.goal === taskA);
    }, "the first real Temporal-backed planner call");

    // A second task can be admitted while the first task remains in flight.
    await composer.fill(taskB);
    await page.locator(".rukh-design-send").click();
    await conversationMessage(taskB).waitFor();
    await startReviewedTask(page, taskB);

    // A third task demonstrates bounded, configurable concurrency rather than
    // accidentally coupling every run to one conversation-wide execution slot.
    await composer.fill(taskC);
    await page.locator(".rukh-design-send").click();
    await conversationMessage(taskC).waitFor();
    await startReviewedTask(page, taskC);
    await waitFor(async () => {
      const calls = await getJson(page, "/planner-calls");
      return calls.calls.filter(call => call.goal === taskA || call.goal === taskB || call.goal === taskC).length === 3;
    }, "three independent in-flight Agent runs");
    // Let the conversation activity poll refresh event_sequence before optimistic steering.
    await page.waitForTimeout(5500);
    // Runtime v3 keeps its durable state queued until its held first decision
    // commits. Each run still exposes active progress and independent controls.
    // Scope to each progress region: message metadata also has a status role.
    const progressRegions = page.getByRole("region", { name: "Coworker progress", exact: true });
    await waitFor(async () => {
      if (await progressRegions.count() !== 3) return false;
      for (let index = 0; index < 3; index++) {
        const progress = progressRegions.nth(index);
        const activeStatus = progress.getByRole("status").filter({ hasText: /^(Queued|Planning|Working)$/ });
        if (!await progress.isVisible() || await activeStatus.count() !== 1 || !await activeStatus.isVisible()) return false;
      }
      return true;
    }, "three visible active Agent progress states");

    const steerButtons = page.getByRole("button", { name: "Steer Agent task", exact: true });
    await waitFor(async () => (await steerButtons.count()) === 3, "three per-message steering controls");
    await steerButtons.nth(0).click();
    await page.getByLabel("Instruction for Agent", { exact: true }).fill(steering);
    await page.getByRole("button", { name: "Send instruction", exact: true }).click();

    // Cancel only Task B while all three model decisions are deliberately held.
    const cancelButtons = page.getByRole("button", { name: "Cancel Agent work", exact: true });
    await waitFor(async () => (await cancelButtons.count()) === 3, "three independent cancellation controls");
    await cancelButtons.nth(1).click();

    runs = await waitFor(async () => {
      const snapshot = await getJson(page, "/runs");
      const a = snapshot.runs.find(run => run.goal === taskA);
      const b = snapshot.runs.find(run => run.goal === taskB);
      const c = snapshot.runs.find(run => run.goal === taskC);
      return a?.steering_revision === 1 && b?.state === "cancelled" && c && c.state !== "cancelled" ? snapshot : null;
    }, "revision-checked steering and individual cancellation");
    assert.equal(runs.runs.find(run => run.goal === taskA).state === "cancelled", false);
    assert.equal(runs.runs.find(run => run.goal === taskC).state === "cancelled", false);

    // Refresh must restore the same conversation, active run and terminal run.
    await page.reload();
    await composer.waitFor();
    await conversationMessage(taskA).waitFor();
    const taskBMessage = conversationMessage(taskB);
    await taskBMessage.waitFor();
    await conversationMessage(taskC).waitFor();
    // Completed/cancelled history is intentionally lazy-loaded after refresh.
    await taskBMessage.locator("xpath=ancestor::li")
      .getByRole("button", { name: "Show coworker progress", exact: true }).click();
    await page.getByText("Cancelled", { exact: true }).waitFor();
    await waitFor(async () => (await page.getByRole("button", { name: "Cancel Agent work", exact: true }).count()) === 2,
      "the two uncancelled tasks retaining their cancel controls");

    await postJson(page, "/release-planner");
    runs = await waitFor(async () => {
      const snapshot = await getJson(page, "/runs");
      const a = snapshot.runs.find(run => run.goal === taskA);
      const b = snapshot.runs.find(run => run.goal === taskB);
      const c = snapshot.runs.find(run => run.goal === taskC);
      return a?.state === "completed" && b?.state === "cancelled" && c?.state === "completed" ? snapshot : null;
    }, "Tasks A and C completing without reviving cancelled Task B", 30000);

    const completedA = runs.runs.find(run => run.goal === taskA);
    const cancelledB = runs.runs.find(run => run.goal === taskB);
    const completedC = runs.runs.find(run => run.goal === taskC);
    assert.equal(completedA.decision_count, 2);
    assert.equal(completedA.tool_invocation_count, 1);
    assert.equal(completedA.tool_receipts.length, 1);
    assert.ok(completedA.tool_receipts[0].resource_id);
    assert.equal(cancelledB.decision_count, 0);
    assert.equal(cancelledB.tool_invocation_count, 0);
    assert.equal(cancelledB.tool_receipts.length, 0);
    assert.equal(completedC.decision_count, 2);
    assert.equal(completedC.tool_invocation_count, 1);
    assert.equal(completedC.tool_receipts.length, 1);
    assert.ok(completedC.tool_receipts[0].resource_id);
    assert.equal(completedA.steering_instructions.at(-1).instruction, steering);
    assert.equal(completedC.steering_revision, 0);

    await waitFor(async () => await page.getByRole("button", { name: "Cancel Agent work", exact: true }).count() === 0,
      "all three terminal task states reaching the conversation");
    const turnA = conversationMessage(taskA).locator("xpath=ancestor::li");
    const turnB = conversationMessage(taskB).locator("xpath=ancestor::li");
    const turnC = conversationMessage(taskC).locator("xpath=ancestor::li");
    const filesA = await verifyRunFiles(turnA, completedA, taskResponses);
    const filesC = await verifyRunFiles(turnC, completedC, taskResponses);
    assert.notEqual(filesA.id, filesC.id, "independent runs must retain independent task identities");
    assert.equal(filesA.artifacts.some(file => filesC.artifacts.some(other => other.id === file.id)), false);
    await verifyCancelledFiles(turnB);
    await verifyFileDownload(page, turnA, filesA.artifacts.find(file => file.filename === "document.docx"));
    await verifyFileDownload(page, turnC, filesC.artifacts.find(file => file.filename === "document.docx"));

    // Reload discards component state. Older terminal turns must reopen lazily
    // and resolve the same owner-scoped files, while the newest turn stays eager.
    taskResponses.clear();
    await page.reload();
    await composer.waitFor();
    await conversationMessage(taskA).waitFor();
    await conversationMessage(taskB).waitFor();
    await conversationMessage(taskC).waitFor();
    await turnA.getByRole("button", { name: "Show coworker progress", exact: true }).waitFor();
    await turnB.getByRole("button", { name: "Show coworker progress", exact: true }).waitFor();
    assert.equal(await turnA.getByRole("button", { name: /^Download / }).count(), 0);
    assert.equal(await turnB.getByRole("button", { name: /^Download / }).count(), 0);
    const restoredA = await verifyRunFiles(turnA, completedA, taskResponses);
    const restoredC = await verifyRunFiles(turnC, completedC, taskResponses);
    assert.deepEqual(restoredA.artifacts, filesA.artifacts, "refresh must preserve Task A's exact artifact identities and hashes");
    assert.deepEqual(restoredC.artifacts, filesC.artifacts, "refresh must preserve Task C's exact artifact identities and hashes");
    await turnB.getByRole("button", { name: "Show coworker progress", exact: true }).click();
    await verifyCancelledFiles(turnB);
    await verifyFileDownload(page, turnA, restoredA.artifacts.find(file => file.filename === "document.txt"));
    await verifyFileDownload(page, turnC, restoredC.artifacts.find(file => file.filename === "document.txt"));
    const restoredRuns = (await getJson(page, "/runs")).runs;
    for (const original of [completedA, cancelledB, completedC]) {
      assert.deepEqual(restoredRuns.find(run => run.id === original.id), original,
        "reading, downloading and refreshing files must not dispatch or resume Agent work");
      assert.equal(restoredRuns.filter(run => run.goal === original.goal).length, 1);
    }

    const calls = (await getJson(page, "/planner-calls")).calls;
    const callsA = calls.filter(call => call.goal === taskA);
    const callsB = calls.filter(call => call.goal === taskB);
    const callsC = calls.filter(call => call.goal === taskC);
    assert.ok(callsA.some(call => call.steering_revision === 0));
    assert.ok(callsA.some(call =>
      call.steering_revision === 1
      && call.steering_instructions.some(item => item.instruction === steering)
      && call.objective?.includes("Bangla")
    ), "the new instruction must affect the next planning decision");
    assert.equal(callsB.length, 1, "the cancelled task must not re-enter model planning");
    assert.ok(callsC.some(call => call.observation_count === 1), "Task C must complete from its own verified observation");
  } finally {
    page.off("response", rememberTaskResponse);
    // Always release held fixture inference so a failed assertion cannot strand a worker.
    await postJson(page, "/release-planner").catch(() => undefined);
    await postJson(page, "/disable-v3").catch(() => undefined);
  }
}
