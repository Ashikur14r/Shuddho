import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import type { CoworkerClient, ProjectDetail } from "./client";
import { WorkspaceError } from "./client";
import WeeklyBriefing, { weeklyIntent, nextDhaka } from "./WeeklyBriefing";

const request = "প্রতি বৃহস্পতিবার ঢাকা সময় সকাল ৯টায় আমার প্রজেক্টের সারাংশ স্প্যানিশে তৈরি করো। টিমকে পাঠানোর আগে আমাকে দেখাও।";
const followup = "আগামী সপ্তাহ থেকে শুধু রিপোর্টটা আরবিতে দাও";
const project = { id: "project", name: "Delta", resources: [
  { resource_type: "document", resource_id: "one", title: "Scope" },
  { resource_type: "document", resource_id: "two", title: "Plan" },
  { resource_type: "conversation", resource_id: "thread", title: "Conversation" },
] } as ProjectDetail;

test("Bangla and English weekly requests are suggestions, never send permission", () => {
  assert.equal(weeklyIntent(request), "create");
  assert.equal(weeklyIntent(followup), "revise");
  assert.equal(weeklyIntent("Every Thursday at 09:00 Dhaka time make a Spanish project brief"), "create");
  assert.equal(weeklyIntent("Send this report to the team"), null);
  assert.equal(weeklyIntent("আমার একটি প্রতিবেদন তৈরি করে দাও"), null);
  assert.equal(weeklyIntent("Review every report and summarize the risks"), null);
  assert.equal(weeklyIntent("Every Friday at 10:00 Europe/Paris prepare a brief"), null);
  assert.equal(weeklyIntent("ঢাকা সম্পর্কে একটি প্রতিবেদন তৈরি করো"), null);
  assert.equal(weeklyIntent("Review every report about Dhaka"), null);
  assert.equal(weeklyIntent("Starting next week, every Thursday at 9 Dhaka time create a Spanish brief"), "create");
  assert.equal(nextDhaka(4, "09:00", Date.parse("2026-12-16T22:00Z")), "2026-12-17T03:00:00.000Z");
  assert.equal(nextDhaka(4, "09:00", Date.parse("2026-12-17T03:00Z")), "2026-12-24T03:00:00.000Z");
});

async function scenario(text: string, check: (tree: ReactTestRenderer, calls: any[], client: CoworkerClient) => Promise<void>,
  options: { goalRevision?: number; rejectSchedule?: boolean; loseCorrected?: boolean; throttleRetry?: boolean; creationAvailable?: boolean } = {}) {
  const calls: any[] = [];
  const goal = { id: "goal", revision: options.goalRevision ?? 1, project_id: project.id, state: "active", objective: request,
    constraints: ["Private only"], authorized_resources: [{ kind: "document", reference: "one" }], budget: { max_runs: 4 } };
  const current = { id: "schedule", goal_id: goal.id, goal_revision: 1, revision: 3, state: "active",
    run_profile: "briefing", timezone: "Asia/Dhaka", output_language: "es", connector_read_grant_ids: [],
    schedule: { kind: "weekly", weekdays: ["thu"], hour: 9, minute: 0 }, expires_at: "2099-01-01T00:00:00Z" };
  const client = {
    goals: async () => ({ enabled: true, goals: [goal] }),
    automations: async () => ({ enabled: true, automations: [current, { ...current, goal_id: "other", id: "other" }] }),
    connectorReadGrants: async () => ({ enabled: true, grants: ["active", "unsubscribed"].map(id => ({
      id, state: "active", provider: "google", capability: "calendar_read", purpose: "agent_context",
      destination: "planner_context", expires_at: "2099-01-01T00:00:00Z",
    })) }),
    connectorReadSubscription: async (id: string) => ({
      subscription: id === "active" ? { grant_id: id, state: "active", expires_at: "2099-01-01T00:00:00Z" } : null,
    }),
    createWeeklyBriefing: async (body: any, key: string) => {
      calls.push(["weekly", body, key]);
      if (calls.length === 2 && options.throttleRetry) throw new WorkspaceError("Slow down", 429);
      if (calls.length === 1 && options.rejectSchedule) throw new WorkspaceError("Invalid", 422);
      if (calls.length === 1 || (calls.length === 2 && options.loseCorrected)) throw new Error("reply lost");
      return { ...current, output_language: body.output_language };
    },
    updateAutomation: async (...args: any[]) => { calls.push(args); return { ...current, output_language: "ar" }; },
  } as unknown as CoworkerClient;
  let tree!: ReactTestRenderer;
  try {
    await act(async () => { tree = create(<WeeklyBriefing client={client} project={project} messageId="msg" text={text} creationAvailable={options.creationAvailable ?? true} />); });
    await act(async () => tree.root.findByType("button").props.onClick());
    assert.equal(calls.length, 0);
    await check(tree, calls, client);
  } finally { if (tree) await act(async () => tree.unmount()); }
}

test("weekly private review requires selected documents and reuses both identities after lost acknowledgement", async () => {
  await scenario(request, async (tree, calls) => {
    const save = () => tree.root.findByProps({ type: "submit" });
    assert.equal(save().props.disabled, true);
    const boxes = tree.root.findAllByProps({ type: "checkbox" });
    assert.equal(boxes.length, 2);
    for (const box of boxes) await act(async () => box.props.onChange({ target: { checked: true } }));
    assert.equal(save().props.disabled, false);
    const submit = () => act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    await submit();
    await submit();
    assert.equal(calls.length, 2);
    assert.deepEqual(calls[0], calls[1]);
    assert.equal(calls[0][2], "msg");
    assert.equal(calls[0][1].objective, request);
    assert.deepEqual(calls[0][1].document_ids, ["one", "two"]);
    const due = new Date(calls[0][1].first_due_at);
    assert.equal(due.getUTCDay(), 4);
    assert.equal(due.getUTCHours(), 3);
    assert.equal(calls[0][1].output_language, "es");
    assert.equal(calls[0][1].calendar_grant_id, null);
    assert.equal(calls[0][1].project_id, "project");
    assert.equal(calls[0][1].tool_allowlist, undefined);
  });
});

test("language-only approval cannot silently accept a changed goal", async () => {
  await scenario(followup, async (tree, calls) => {
    const select = tree.root.findByProps({ "aria-label": "Weekly briefing" });
    await act(async () => select.props.onChange({ target: { value: "schedule" } }));
    assert.equal(tree.root.findByProps({ type: "submit" }).props.disabled, true);
    assert.equal(calls.length, 0);
    await act(async () => tree.root.findByProps({ type: "checkbox" }).props.onChange({ target: { checked: true } }));
    await act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(calls, [["schedule", 3, { goal_revision: 2, output_language: "ar" }]]);
  }, { goalRevision: 2 });
});

test("correcting sources after a rejected review retries one atomic request", async () => {
  await scenario(request, async (tree, calls) => {
    for (const i of [0, 1]) {
      await act(async () => tree.root.findAllByProps({ type: "checkbox" })[i].props.onChange({ target: { checked: true } }));
      await act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    }
    assert.deepEqual(calls.map(call => call[0]), ["weekly", "weekly"]);
    assert.deepEqual(calls[0][1].document_ids, ["one"]);
    assert.deepEqual(calls[1][1].document_ids, ["one", "two"]);
    assert.equal(calls[0][2], calls[1][2]);
  }, { rejectSchedule: true });
});

test("Arabic follow-up explicitly selects the project schedule and pins both revisions", async () => {
  await scenario(followup, async (tree, calls) => {
    const select = tree.root.findByProps({ "aria-label": "Weekly briefing" });
    assert.equal(select.findAllByType("option").length, 2);
    assert.equal(tree.root.findByProps({ type: "submit" }).props.disabled, true);
    await act(async () => select.props.onChange({ target: { value: "schedule" } }));
    await act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(calls, [["schedule", 3, { goal_revision: 1, output_language: "ar" }]]);
  });
});

test("review checks selected calendar sync before creating a goal", async () => {
  await scenario(request, async (tree, calls) => {
    await act(async () => tree.root.findAllByProps({ type: "checkbox" })[0].props.onChange({ target: { checked: true } }));
    async function saveWith(value: string) {
      await act(async () => tree.root.findByProps({ "aria-label": "Calendar" }).props.onChange({ target: { value } }));
      await act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    }
    await saveWith("unsubscribed");
    assert.equal(calls.length, 0);
    assert.match(tree.root.findByProps({ role: "alert" }).children.join(""), /ক্যালেন্ডার/);
    await saveWith("active");
    assert.equal(calls[0][1].calendar_grant_id, "active");
  });
});

test("a lost reply after a source correction retries the same reviewed revision", async () => {
  await scenario(request, async (tree, calls) => {
    const submit = () => act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    for (const i of [0, 1]) {
      await act(async () => tree.root.findAllByProps({ type: "checkbox" })[i].props.onChange({ target: { checked: true } }));
      await submit();
    }
    await submit();
    assert.equal(calls.length, 3);
    assert.deepEqual(calls[2], calls[1]);
  }, { rejectSchedule: true, loseCorrected: true });
});

test("rate limiting after an ambiguous reply cannot reopen the approved scope", async () => {
  await scenario(request, async (tree, calls) => {
    const submit = () => act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    await act(async () => tree.root.findAllByProps({ type: "checkbox" })[0].props.onChange({ target: { checked: true } }));
    await submit();
    await submit();
    assert.equal(tree.root.findAllByProps({ type: "checkbox" }).length, 0);
    await submit();
    assert.deepEqual(calls[2], calls[0]);
    assert.equal(tree.root.findByProps({ role: "status" }).type, "p");
  }, { throttleRetry: true });
});

test("a stale creation route does not remove the existing weekly language revision flow", async () => {
  await scenario(followup, async (tree, calls) => {
    await act(async () => tree.root.findByProps({ "aria-label": "Weekly briefing" }).props.onChange({ target: { value: "schedule" } }));
    await act(async () => tree.root.findByType("form").props.onSubmit({ preventDefault() {} }));
    assert.deepEqual(calls, [["schedule", 3, { goal_revision: 1, output_language: "ar" }]]);
  }, { creationAvailable: false });
});

test("a captured weekly approval cannot create after its route support is withdrawn", async () => {
  await scenario(request, async (tree, calls, client) => {
    await act(async () => tree.root.findAllByProps({ type: "checkbox" })[0].props.onChange({ target: { checked: true } }));
    const approval = tree.root.findByType("form").props.onSubmit;
    await act(async () => tree.update(<WeeklyBriefing client={client} project={project} messageId="msg" text={request} creationAvailable={false} />));
    await act(async () => approval({ preventDefault() {} }));
    assert.deepEqual(calls, []);
  });
});

test("withdrawn weekly route support is checked again after calendar subscription validation", async () => {
  await scenario(request, async (tree, calls, client) => {
    await act(async () => tree.root.findAllByProps({ type: "checkbox" })[0].props.onChange({ target: { checked: true } }));
    await act(async () => tree.root.findByProps({ "aria-label": "Calendar" }).props.onChange({ target: { value: "active" } }));
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    Object.assign(client, { connectorReadSubscription: async () => {
      await pending;
      return { subscription: { grant_id: "active", state: "active", expires_at: "2099-01-01T00:00:00Z" } };
    } });
    const approve = tree.root.findByType("form").props.onSubmit;
    let approval!: Promise<void>;
    await act(async () => { approval = approve({ preventDefault() {} }); });
    await act(async () => tree.update(<WeeklyBriefing client={client} project={project} messageId="msg" text={request} creationAvailable={false} />));
    await act(async () => { release(); await approval; });
    assert.deepEqual(calls, []);
  });
});
