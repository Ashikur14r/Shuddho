import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { act, create, type ReactTestInstance, type ReactTestRenderer } from "react-test-renderer";
import AutomationWorkspace from "./AutomationWorkspace";
import { type CoworkerClient, type PersonalAutomation, type PersonalGoal } from "./client";

type AutomationInput = Parameters<CoworkerClient["createAutomation"]>[0];
const timestamp = "2026-12-05T00:00:00Z";

function fixture({ lostResponse = false } = {}) {
  const goal: PersonalGoal = {
    id: "goal-study", objective: "Prepare the project briefing", success_criteria: [], constraints: [],
    deadline_at: null, timezone: "Asia/Dhaka", project_id: "project-study", revision: 2,
    state: "active", milestones: [], budget: { max_runs: 20, max_planner_tokens: null },
    authorized_resources: [{ kind: "document", reference: "document-syllabus" }],
    next_review_at: null, created_at: timestamp, updated_at: timestamp, run_links: [],
  };
  const requests: Array<{ input: AutomationInput; key: string }> = [];
  const accepted = new Map<string, { fingerprint: string; automation: PersonalAutomation }>();
  let lose = lostResponse;
  const client = {
    goals: async () => ({ enabled: true, goals: [goal] }),
    automations: async () => ({ enabled: true, automations: [] }),
    connectorReadGrants: async () => ({ enabled: false, grants: [] }),
    notifications: async () => ({ notifications: [] }),
    notificationPreferences: async () => ({
      in_app_enabled: true, automation_updates_enabled: true, browser_push_enabled: false,
    }),
    notificationDigests: async () => ({ digests: [] }),
    browserPushConfig: async () => ({ enabled: false, application_server_key: "" }),
    createAutomation: async (input: AutomationInput, key: string) => {
      requests.push({ input, key });
      const fingerprint = JSON.stringify(input);
      const replay = accepted.get(key);
      if (replay && replay.fingerprint !== fingerprint) throw new Error("idempotency_conflict");
      const automation: PersonalAutomation = replay?.automation ?? {
        ...input, id: `automation-${accepted.size + 1}`, revision: 1, state: "active",
        schedule_applied_revision: null, schedule_applied_enabled: false, schedule_error_code: null,
        created_at: timestamp, updated_at: timestamp,
      };
      if (!replay) accepted.set(key, { fingerprint, automation });
      if (lose) {
        lose = false;
        throw new Error("automation admission response lost");
      }
      return automation;
    },
  };
  return { client, requests, accepted };
}

async function mounted(
  action: (tree: ReactTestRenderer, data: ReturnType<typeof fixture>) => Promise<void>,
  options?: Parameters<typeof fixture>[0],
) {
  const data = fixture(options);
  let tree!: ReactTestRenderer;
  try {
    await act(async () => {
      tree = create(<AutomationWorkspace client={data.client as unknown as CoworkerClient} />);
    });
    await action(tree, data);
  } finally {
    if (tree) await act(async () => { tree.unmount(); });
  }
}

function control(root: ReactTestInstance, label: string, type: "select" | "input") {
  const parent = root.findAllByType("label").find(item =>
    item.children.some(child => typeof child === "string" && child.trim().startsWith(label)));
  assert.ok(parent, `Missing labelled control: ${label}`);
  return parent.findByType(type);
}

async function selectLanguage(tree: ReactTestRenderer, value: string) {
  await act(async () => {
    control(tree.root, "Output language", "select").props.onChange({ target: { value } });
  });
}

async function submit(tree: ReactTestRenderer) {
  await act(async () => {
    await tree.root.findByType("form").props.onSubmit({ preventDefault: () => undefined });
  });
}

test("new automations preserve the English output default", async () => {
  await mounted(async (tree, data) => {
    await submit(tree);
    assert.equal(data.requests.length, 1);
    assert.equal(data.requests[0].input.output_language, "en");
  });
});

test("selecting Bangla sends the requested language with the automation", async () => {
  await mounted(async (tree, data) => {
    await selectLanguage(tree, "bn");
    await submit(tree);
    assert.equal(data.requests.length, 1);
    assert.equal(data.requests[0].input.output_language, "bn");
    assert.equal(data.requests[0].input.goal_id, "goal-study");
    assert.equal(data.requests[0].input.goal_revision, 2);
  });
});

for (const kind of ["daily", "weekly"] as const) {
  test(`${kind} briefing language changes require fresh exact approval`, async () => {
    await mounted(async (tree, data) => {
      await act(async () => {
        control(tree.root, "Trigger", "select").props.onChange({ target: { value: kind } });
      });
      await act(async () => {
        control(tree.root, "Create a private daily/weekly briefing", "input")
          .props.onChange({ target: { checked: true } });
      });
      await act(async () => {
        control(tree.root, "I approve this exact", "input").props.onChange({ target: { checked: true } });
      });
      assert.equal(control(tree.root, "I approve this exact", "input").props.checked, true);

      await selectLanguage(tree, "bn");
      assert.equal(control(tree.root, "I approve this exact", "input").props.checked, false);
      assert.equal(tree.root.findByProps({ type: "submit" }).props.disabled, true);
      await submit(tree);
      assert.equal(data.requests.length, 0, "a stale language approval must not create an automation");

      await selectLanguage(tree, "en");
      assert.equal(control(tree.root, "I approve this exact", "input").props.checked, false,
        "changing back must not silently restore the old approval");
      await selectLanguage(tree, "bn");
      const review = tree.root.findAllByType("fieldset").find(item =>
        item.findAllByType("legend").some(legend => legend.children.includes("Approve this exact recurring briefing")));
      assert.ok(review);
      assert.ok(review.findByType("p").children.some(child =>
        typeof child === "string" && child.includes("Bangla")), "the exact review must show the selected output language");
      await act(async () => {
        control(tree.root, "I approve this exact", "input").props.onChange({ target: { checked: true } });
      });
      await submit(tree);
      assert.equal(data.requests.length, 1);
      assert.equal(data.requests[0].input.output_language, "bn");
      assert.equal(data.requests[0].input.run_profile, "briefing");
      assert.equal(data.requests[0].input.schedule.kind, kind);
    });
  });
}

test("unchanged Bangla automation retries reuse the admitted request identity", async () => {
  await mounted(async (tree, data) => {
    await selectLanguage(tree, "bn");
    await submit(tree);
    assert.ok(tree.root.findAllByProps({ role: "alert" }).some(item =>
      item.children.includes("automation admission response lost")));
    await submit(tree);
    assert.equal(data.requests.length, 2);
    assert.equal(data.requests[0].key, data.requests[1].key);
    assert.deepEqual(data.requests.map(item => item.input.output_language), ["bn", "bn"]);
    assert.equal(data.accepted.size, 1);
  }, { lostResponse: true });
});

test("changing output language after a lost response creates a distinct reviewed request", async () => {
  await mounted(async (tree, data) => {
    await submit(tree);
    await selectLanguage(tree, "bn");
    await submit(tree);
    assert.equal(data.requests.length, 2);
    assert.deepEqual(data.requests.map(item => item.input.output_language), ["en", "bn"]);
    assert.notEqual(data.requests[0].key, data.requests[1].key);
    assert.equal(data.accepted.size, 2);
    assert.equal(tree.root.findAllByProps({ role: "alert" }).length, 0);
  }, { lostResponse: true });
});

test("named output languages and automatic selection use the existing automation contract", async () => {
  await mounted(async (tree, data) => {
    for (const tag of ["ar", "es", "hi", "auto"]) {
      const options = control(tree.root, "Output language", "select").findAllByType("option");
      assert.ok(options.some(option => option.props.value === tag), `Missing selectable language: ${tag}`);
      await selectLanguage(tree, tag);
      await submit(tree);
      assert.equal(data.requests.at(-1)?.input.output_language, tag);
    }
  });
});

test("custom language tags bind exact briefing review and retry identity", async () => {
  await mounted(async (tree, data) => {
    await selectLanguage(tree, "custom");
    const enterTag = async (value: string) => {
      await act(async () => {
        control(tree.root, "Language code", "input").props.onChange({ target: { value } });
      });
    };
    await act(async () => {
      control(tree.root, "Create a private daily/weekly briefing", "input")
        .props.onChange({ target: { checked: true } });
    });
    const approval = () => control(tree.root, "I approve this exact", "input");
    const approve = async () => {
      await act(async () => { approval().props.onChange({ target: { checked: true } }); });
    };

    for (const invalid of ["", "Brazilian Portuguese", "pt_BR", "zh-" + "a".repeat(33)]) {
      await enterTag(invalid);
      assert.equal(approval().props.disabled, true);
      assert.equal(tree.root.findByProps({ type: "submit" }).props.disabled, true);
      await submit(tree);
      assert.equal(data.requests.length, 0);
    }

    await enterTag("pt-BR");
    const review = tree.root.findAllByType("fieldset").find(item =>
      item.findAllByType("legend").some(legend => legend.children.includes("Approve this exact recurring briefing")));
    assert.ok(review);
    assert.ok(review.findByType("p").children.includes("pt-BR"));
    await approve();
    await submit(tree);
    await submit(tree);
    assert.deepEqual(data.requests.map(item => item.input.output_language), ["pt-BR", "pt-BR"]);
    assert.equal(data.requests[0].key, data.requests[1].key);
    assert.equal(data.accepted.size, 1);

    await approve();
    await enterTag("zh-Hant");
    assert.equal(approval().props.checked, false);
    await submit(tree);
    assert.equal(data.requests.length, 2);
    await approve();
    await submit(tree);
    assert.equal(data.requests[2].input.output_language, "zh-Hant");
    assert.notEqual(data.requests[2].key, data.requests[1].key);
  }, { lostResponse: true });
});

test("reviewing an existing briefing binds language, time, and the current goal revision", async () => {
  const { client } = fixture();
  const goal = (await client.goals()).goals[0];
  const changes: unknown[][] = [];
  const editor = {
    ...client,
    automations: async () => ({ enabled: true, automations: [{
      id: "weekly", state: "active", goal_id: goal.id, goal_revision: 1, revision: 5,
      run_profile: "briefing", timezone: goal.timezone, output_language: "es",
      schedule: { kind: "weekly", weekdays: ["thu"], hour: 9, minute: 0 },
      connector_read_grant_ids: [], expires_at: "2027-01-01T00:00:00Z",
    }] }),
    updateAutomation: async (...args: unknown[]) => { changes.push(args); },
  };
  let tree!: ReactTestRenderer;
  await act(async () => { tree = create(<AutomationWorkspace client={editor as unknown as CoworkerClient} />); });
  try {
    const button = (name: string) => tree.root.findAllByType("button").find(x => x.children[0] === name)!;
    await act(async () => button("Edit").props.onClick());
    assert.equal(button("Save edit").props.disabled, true);
    const review = () => tree.root.findByProps({ "aria-label": "Review briefing changes" });
    await act(async () => review().props.onChange({ target: { checked: true } }));
    await act(async () => tree.root.findAllByType("select").find(x => x.props.value === "es")!.props.onChange({ target: { value: "ar" } }));
    assert.equal(button("Save edit").props.disabled, true);
    await act(async () => button("Save edit").props.onClick());
    assert.equal(changes.length, 0);
    await act(async () => review().props.onChange({ target: { checked: true } }));
    await act(async () => button("Save edit").props.onClick());
    assert.deepEqual(changes, [["weekly", 5, { goal_revision: 2, output_language: "ar",
      schedule: { kind: "weekly", weekdays: ["thu"], hour: 9, minute: 0 } }]]);
  } finally { await act(async () => tree.unmount()); }
});
