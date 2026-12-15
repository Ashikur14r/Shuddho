import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import type { CoworkerClient, ProjectDetail } from "./client";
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
  assert.equal(nextDhaka(4, "09:00", Date.parse("2026-12-16T22:00Z")), "2026-12-17T03:00:00.000Z");
  assert.equal(nextDhaka(4, "09:00", Date.parse("2026-12-17T03:00Z")), "2026-12-24T03:00:00.000Z");
});

async function scenario(text: string, check: (tree: ReactTestRenderer, calls: any[]) => Promise<void>) {
  const calls: any[] = [];
  const goal = { id: "goal", revision: 1, project_id: project.id, state: "active", objective: request,
    authorized_resources: [{ kind: "document", reference: "one" }], budget: { max_runs: 4 } };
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
      subscription: id === "active" ? { grant_id: id, state: "active" } : null,
    }),
    createGoal: async (body: any, key: string) => { calls.push(["goal", body, key]); return { ...goal, ...body }; },
    createAutomation: async (body: any, key: string) => {
      calls.push(["create", body, key]);
      if (calls.length === 2) throw new Error("reply lost");
      return { ...current, ...body };
    },
    updateAutomation: async (...args: any[]) => { calls.push(args); return { ...current, output_language: "ar" }; },
  } as unknown as CoworkerClient;
  let tree!: ReactTestRenderer;
  try {
    await act(async () => { tree = create(<WeeklyBriefing client={client} project={project} messageId="msg" text={text} />); });
    await act(async () => tree.root.findByType("button").props.onClick());
    assert.equal(calls.length, 0);
    await check(tree, calls);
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
    assert.deepEqual(calls[0], calls[2]);
    assert.deepEqual(calls[1], calls[3]);
    assert.equal(calls[0][1].objective, request);
    assert.deepEqual(calls[0][1].authorized_resources.map((x: any) => x.reference), ["one", "two"]);
    assert.deepEqual(calls[1][1].schedule, { kind: "weekly", weekdays: ["thu"], hour: 9, minute: 0 });
    assert.equal(calls[1][1].output_language, "es");
    assert.equal(calls[1][1].goal_revision, 1);
    assert.equal(calls[1][1].run_profile, "briefing");
    assert.deepEqual(calls[1][1].tool_allowlist, []);
  });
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
    assert.deepEqual(calls[1][1].connector_read_grant_ids, ["active"]);
  });
});
