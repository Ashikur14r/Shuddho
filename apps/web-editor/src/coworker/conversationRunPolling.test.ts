import assert from "node:assert/strict";
import test from "node:test";
import { watchConversationRun } from "./conversationRunPolling";

const transient = new Error("Temporary read failure");
const permanent = new Error("Access revoked");
const run = (state = "completed", id = "run-1") => ({ id, state });
const flush = async () => { await Promise.resolve(); await Promise.resolve(); };

test("reconnects to the same run after transient errors and stops at completion", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const reads: string[] = [];
  const errors: boolean[] = [];
  const states: string[] = [];
  const stop = watchConversationRun("run-1", async (id, signal) => {
    assert.equal(signal.aborted, false); reads.push(id);
    if (reads.length < 3) throw transient;
    return run();
  }, value => states.push(value.state), (_cause, retrying) => errors.push(retrying), cause => cause === transient);
  try {
    await flush(); assert.deepEqual(errors, [true]);
    context.mock.timers.tick(4999); await flush(); assert.equal(reads.length, 1);
    context.mock.timers.tick(1); await flush(); assert.deepEqual(errors, [true, true]);
    context.mock.timers.tick(9999); await flush(); assert.equal(reads.length, 2);
    context.mock.timers.tick(1); await flush(); assert.deepEqual(states, ["completed"]);
    context.mock.timers.tick(60000); await flush(); assert.deepEqual(reads, ["run-1", "run-1", "run-1"]);
  } finally { stop(); }
});

test("exhausts two automatic retries without an endless polling loop", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let reads = 0;
  const errors: boolean[] = [];
  const stop = watchConversationRun("run-1", async () => { reads++; throw transient; },
    () => assert.fail("unexpected run"), (_cause, retrying) => errors.push(retrying), cause => cause === transient);
  try {
    await flush(); context.mock.timers.tick(5000); await flush();
    context.mock.timers.tick(10000); await flush(); context.mock.timers.tick(60000); await flush();
    assert.equal(reads, 3); assert.deepEqual(errors, [true, true, false]);
  } finally { stop(); }
});

test("successful progress resets the transient failure budget", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let reads = 0;
  const errors: boolean[] = [];
  const states: string[] = [];
  const stop = watchConversationRun("run-1", async () => {
    reads++;
    if ([1, 2, 4, 5].includes(reads)) throw transient;
    return run(reads === 3 ? "running" : "completed");
  }, value => states.push(value.state), (_cause, retrying) => errors.push(retrying), cause => cause === transient);
  try {
    await flush();
    for (const delay of [5000, 10000, 5000, 5000, 10000]) { context.mock.timers.tick(delay); await flush(); }
    assert.equal(reads, 6); assert.deepEqual(errors, [true, true, true, true]);
    assert.deepEqual(states, ["running", "completed"]);
  } finally { stop(); }
});

test("permanent access failures do not retry automatically", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let reads = 0;
  const errors: unknown[] = [];
  const stop = watchConversationRun("run-1", async () => { reads++; throw permanent; },
    () => assert.fail("unexpected run"), (cause, retrying) => errors.push([cause, retrying]), cause => cause === transient);
  try {
    await flush(); context.mock.timers.tick(60000); await flush();
    assert.equal(reads, 1); assert.deepEqual(errors, [[permanent, false]]);
  } finally { stop(); }
});

test("an unrelated response fails closed even when the retry classifier accepts errors", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let reads = 0;
  const errors: boolean[] = [];
  const stop = watchConversationRun("run-1", async () => { reads++; return run("completed", "other-run"); },
    () => assert.fail("unrelated run published"), (cause, retrying) => {
      assert.match(String(cause), /does not match/); errors.push(retrying);
    }, () => true);
  try {
    await flush(); context.mock.timers.tick(60000); await flush();
    assert.equal(reads, 1); assert.deepEqual(errors, [false]);
  } finally { stop(); }
});

test("navigation cancels a scheduled reconnect and fences a late in-flight response", async context => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let reads = 0;
  const stop = watchConversationRun("run-1", async () => { reads++; throw transient; },
    () => assert.fail("unexpected run"), () => {}, cause => cause === transient);
  await flush(); stop(); context.mock.timers.tick(60000); await flush(); assert.equal(reads, 1);
  let resolve!: (value: ReturnType<typeof run>) => void;
  let signal!: AbortSignal;
  const stopPending = watchConversationRun("run-1", async (_id, currentSignal) => {
    signal = currentSignal; return new Promise<ReturnType<typeof run>>(done => { resolve = done; });
  }, () => assert.fail("stale run published"), () => assert.fail("stale error published"), () => true);
  stopPending(); assert.equal(signal.aborted, true); resolve(run()); await flush();
});
