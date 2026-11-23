import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs/promises";
import { BatchEngine, validateClients } from "./engine.mjs";
import { memoryStore } from "./fixtures.mjs";
import { createBatchStore } from "./store.mjs";
import { notifyDailyLogouts, parseLoginNotificationConfig } from "./feishu-login-notifier.mjs";

const WAIT = 120_000;
function fixture(count = 2, store = memoryStore()) {
  let now = Date.parse("2026-11-11T02:00:00+08:00"), inventoryCalls = 0, peak = 0;
  const targets = Array.from({ length: count }, (_, n) => ({ deviceId: `synthetic-device-${Math.floor(n / 2)}`,
    deviceName: String(Math.floor(n / 2) + 1), appSlot: n % 2 ? "app2" : "app1",
    xhsId: `synthetic-account-${n}`, accountName: `合成账号 ${n}` }));
  const clients = validateClients([{ clientId: "recovery-fixture", username: "fixture", password: "fixture",
    secret: "s".repeat(32), targets }]);
  const devices = [...new Set(targets.map(t => t.deviceId))].map(deviceId => ({ deviceId, adbOnline: true,
    xhsDataCollectionReady: true, xhsAccounts: targets.filter(t => t.deviceId === deviceId) }));
  const jobs = new Map(), posts = [];
  const platform = { devices: async () => { inventoryCalls++; return structuredClone(devices); },
    job: async id => structuredClone(jobs.get(id)),
    submission: async ref => structuredClone([...jobs.values()].find(j => j.clientRequestId === ref) ?? null),
    submit: async item => {
      assert.ok(![...jobs.values()].some(j => j.status === "running" && j.deviceId === item.deviceId));
      assert.ok(!posts.some(p => p.clientRequestId === item.clientRequestId));
      posts.push(structuredClone(item));
      const job = { jobId: `synthetic-job-${posts.length}`, kind: "xhs_data_collect", deviceId: item.deviceId,
        clientRequestId: item.clientRequestId, xhsAppSlot: item.appSlot, xhsAccountId: item.xhsId,
        accountIdentitySource: "platform_binding_snapshot", status: "running", createdAt: new Date(now).toISOString() };
      jobs.set(job.jobId, job);
      peak = Math.max(peak, [...jobs.values()].filter(j => j.status === "running").length);
      assert.ok(peak <= 5); return structuredClone(job);
    } };
  const makeEngine = () => new BatchEngine({ store, clients, platforms: new Map([[clients[0].clientId, platform]]), clock: () => now });
  const engine = makeEngine();
  const create = async () => {
    await engine.configure(clients[0].clientId, { enabled: false, time: "02:00", windowMinutes: 240, concurrency: 5 });
    return engine.create(clients[0].clientId, "synthetic-recovery-run");
  };
  const result = run => engine.results(clients[0].clientId, run.runId, 0, 20);
  return { engine, makeEngine, create, result, devices, store, clients, jobs, posts, platform,
    advance: ms => { now += ms; }, get now() { return now; },
    get inventoryCalls() { return inventoryCalls; }, get peak() { return peak; } };
}
function fail(job, message = "data-center loading timed out; UI elements stayed incomplete or unstable") {
  Object.assign(job, { status: "failed", result: { errorCode: "xhs_data_collection_failed",
    diagnostic: { runnerReason: JSON.stringify({ error: message }), restorationErrors: [] } } });
}
function collection(job, { complete = true, title = null } = {}) {
  return { schema_version: 3, window_days: 30, window_start_date: "2026-10-13", window_end_date: "2026-11-11",
    app_slot: job.xhsAppSlot, complete, stop_reason: complete ? "list_end_visible" : "elements_unproven",
    notes: title ? [{ title, published_date: "2026-11-10", list_view_count: 3, list_like_count: 2, list_comment_count: 1 }] : [] };
}
function finish(job, options) { Object.assign(job, { status: "succeeded", result: { collection: collection(job, options) } }); }

function unstartedOffline(job, overrides = {}) {
  Object.assign(job, { status: "failed", result: {
    errorCode: "xhs_data_device_offline",
    diagnostic: { code: "xhs_data_device_offline", version: 1, phase: "before_device_actions",
      collectionStarted: false, jobId: job.jobId, appSlot: job.xhsAppSlot, reason: "adb_not_online", ...overrides }
  } });
}

test("ADB loss after acceptance waits two minutes without consuming a collection retry", async () => {
  const f = fixture(2), run = await f.create(); await f.engine.tick();
  const first = f.jobs.get("synthetic-job-1");
  unstartedOffline(first);
  const original = structuredClone(first);
  await f.engine.tick();
  let result = await f.result(run);
  assert.equal(result.items[0].status, "queued");
  assert.equal(result.items[0].reason, "device_offline");
  assert.equal(result.items[0].deferredAttempts[0].jobId, first.jobId);
  assert.equal(result.items[0].collectionAttempts, undefined);
  f.advance(WAIT - 1); await f.makeEngine().tick();
  assert.equal(f.posts.length, 1);
  f.advance(1); await f.makeEngine().tick();
  assert.equal(f.posts.length, 2);
  assert.notEqual(f.posts[0].clientRequestId, f.posts[1].clientRequestId);
  assert.equal(f.posts[1].appSlot, "app1");
  finish(f.jobs.get("synthetic-job-2")); await f.engine.tick();
  finish(f.jobs.get("synthetic-job-3")); await f.engine.tick();
  result = await f.result(run);
  assert.equal(result.counts.succeeded, 2);
  assert.deepEqual(first, original);
});

test("only the exact before-device offline receipt enters the scheduled wait", async () => {
  for (const change of [{ collectionStarted: true }, { phase: "collection" },
    { jobId: "another" }, { appSlot: "app2" }, { reason: "device_not_found" }, { version: 2 }]) {
    const f = fixture(1), run = await f.create(); await f.engine.tick();
    unstartedOffline(f.jobs.get("synthetic-job-1"), change);
    await f.engine.tick(); f.advance(WAIT); await f.makeEngine().tick();
    assert.equal(f.posts.length, 1);
    assert.equal((await f.result(run)).items[0].status, "failed");
  }
});

test("unstarted offline receipts preserve the dispatch deadline and any prior executed failure", async () => {
  for (const hasFirstFailure of [false, true]) {
    const f = fixture(1), run = await f.create(); await f.engine.tick();
    if (hasFirstFailure) {
      fail(f.jobs.get("synthetic-job-1")); await f.engine.tick();
      f.advance(WAIT); await f.engine.tick();
    }
    unstartedOffline(f.jobs.get(hasFirstFailure ? "synthetic-job-2" : "synthetic-job-1"));
    await f.engine.tick();
    f.advance(4 * 3600_000); await f.makeEngine().tick();
    const result = await f.result(run);
    assert.equal(result.status, "completed");
    assert.equal(f.posts.length, hasFirstFailure ? 2 : 1);
    assert.equal(result.items[0].status, hasFirstFailure ? "failed" : "skipped");
    assert.equal(result.items[0].reason, hasFirstFailure ? "failed" : "device_offline");
    if (hasFirstFailure) assert.equal(result.items[0].jobId, "synthetic-job-1");
  }
});

test("offline checks wait two minutes across restart, then recover both slots serially", async () => {
  const f = fixture(), run = await f.create(); f.devices[0].adbOnline = false;
  await f.engine.tick(); assert.equal(f.posts.length, 0); assert.equal(f.inventoryCalls, 1);
  assert.ok((await f.result(run)).items.every(i => i.status === "queued" && i.reason === "device_offline"));
  f.devices[0].adbOnline = true; f.advance(WAIT - 1); await f.makeEngine().tick();
  assert.equal(f.inventoryCalls, 1); assert.equal(f.posts.length, 0);
  f.advance(1); await f.makeEngine().tick(); assert.equal(f.posts.length, 1);
  finish(f.jobs.get("synthetic-job-1")); await f.engine.tick(); assert.equal(f.posts.length, 2);
  finish(f.jobs.get("synthetic-job-2")); await f.engine.tick(); assert.equal((await f.result(run)).counts.succeeded, 2);
});

for (const kind of ["busy", "occupancy", "screenControlBusy", "agentOffline", "notListed"]) {
  test(`${kind} waits without device actions and resumes only at the next two-minute check`, async () => {
    const f = fixture(1), run = await f.create(), device = f.devices[0];
    if (kind === "agentOffline") device.automationStatus = { windowsAgentOnline: false };
    else if (kind === "notListed") f.devices.pop();
    else device[kind] = true;
    await f.engine.tick(); assert.equal(f.posts.length, 0);
    if (kind === "agentOffline") device.automationStatus.windowsAgentOnline = true;
    else if (kind === "notListed") f.devices.push(device);
    else device[kind] = false;
    f.advance(WAIT - 1); await f.engine.tick(); assert.equal(f.inventoryCalls, 1);
    f.advance(1); await f.engine.tick(); assert.equal(f.posts.length, 1);
    finish(f.jobs.get("synthetic-job-1")); await f.engine.tick(); assert.equal((await f.result(run)).complete, true);
  });
}

test("offline for the whole window is finalized at 06:00 and never dispatches late", async () => {
  const f = fixture(), run = await f.create(); f.devices[0].adbOnline = false;
  await f.engine.tick(); f.advance(4 * 3600_000); f.devices[0].adbOnline = true;
  await f.makeEngine().tick(); const result = await f.result(run);
  assert.equal(result.status, "completed"); assert.equal(result.counts.skipped, 2); assert.equal(f.posts.length, 0);
  assert.ok(result.items.every(i => i.reason === "device_offline")); assert.equal(f.inventoryCalls, 1);
});

test("one full transient retry uses a new durable reference and never alters the first failure", async () => {
  const f = fixture(1), run = await f.create(); await f.engine.tick(); const original = f.jobs.get("synthetic-job-1"); fail(original);
  const before = structuredClone(original); await f.engine.tick(); let result = await f.result(run);
  assert.equal(result.items[0].status, "queued"); assert.equal(result.items[0].data, null);
  assert.equal(result.items[0].collectionAttempts[0].jobId, original.jobId);
  f.advance(WAIT - 1); await f.makeEngine().tick(); assert.equal(f.posts.length, 1);
  f.advance(1); await f.makeEngine().tick(); assert.equal(f.posts.length, 2);
  assert.notEqual(f.posts[0].clientRequestId, f.posts[1].clientRequestId);
  fail(f.jobs.get("synthetic-job-2")); await f.engine.tick(); f.advance(WAIT * 2); await f.makeEngine().tick();
  result = await f.result(run); assert.equal(result.items[0].status, "failed"); assert.equal(f.posts.length, 2);
  assert.deepEqual(original, before); assert.equal(result.items[0].collectionAttempts.length, 1);
});

test("slow task polling cannot consume the two-minute recovery wait", async () => {
  const f = fixture(1); await f.create(); await f.engine.tick(); fail(f.jobs.get("synthetic-job-1"));
  const read = f.platform.job;
  f.platform.job = async id => { f.advance(180_000); return read(id); };
  await f.engine.tick(); assert.equal(f.posts.length, 1);
  f.advance(WAIT - 1); await f.makeEngine().tick(); assert.equal(f.posts.length, 1);
  f.advance(1); await f.makeEngine().tick(); assert.equal(f.posts.length, 2);
});

test("partial result is archived, hidden while retry waits, and never unioned with the fresh result", async () => {
  const f = fixture(1), run = await f.create(); await f.engine.tick(); const first = f.jobs.get("synthetic-job-1");
  first.status = "failed"; first.result = { errorCode: "recent_window_not_proven", collection: collection(first, { complete: false, title: "old partial row" }) };
  await f.engine.tick(); let result = await f.result(run); const attempt = result.items[0].collectionAttempts[0];
  assert.equal(result.items[0].data, null); assert.equal((await f.store.get(attempt.resultRecordKey)).data.notes[0].title, "old partial row");
  f.advance(WAIT); await f.makeEngine().tick(); finish(f.jobs.get("synthetic-job-2"), { title: "fresh independent row" });
  await f.engine.tick(); result = await f.result(run);
  assert.equal(result.complete, true); assert.deepEqual(result.items[0].data.notes.map(n => n.title), ["fresh independent row"]);
  assert.equal((await f.store.get(attempt.resultRecordKey)).data.complete, false);
});

test("platform success with a validated incomplete window still needs one full retry, never a complete success", async () => {
  const f = fixture(1), run = await f.create(); await f.engine.tick(); const first = f.jobs.get("synthetic-job-1");
  finish(first, { complete: false }); first.result.errorCode = "recent_window_not_proven";
  await f.engine.tick(); assert.equal((await f.result(run)).items[0].status, "queued");
  f.advance(WAIT); await f.makeEngine().tick(); assert.equal(f.posts.length, 2);
});

for (const restorationErrors of [["unconfirmed"], {}, null, "unproven"]) {
  test(`incomplete snapshot with restoration errors ${JSON.stringify(restorationErrors)} is never retried`, async () => {
    const f = fixture(1), run = await f.create(); await f.engine.tick(); const first = f.jobs.get("synthetic-job-1");
    first.status = "failed"; first.result = { errorCode: "recent_window_not_proven", restorationErrors,
      collection: collection(first, { complete: false }) };
    await f.engine.tick(); f.advance(WAIT); await f.makeEngine().tick();
    assert.equal(f.posts.length, 1); assert.equal((await f.result(run)).items[0].status, "failed");
  });
}

for (const message of [
  "Xiaohongshu account is logged out; manual login is required", "account identity unproven: unsupported foreground before profile",
  "account identity mismatch", "device unauthorized", "target phone is offline or occupied", "privacy agreement requires manual acceptance",
  "Creator Center service is unavailable; collection skipped", "Command failed", "input keyevent 224 timed out after 7 seconds",
]) {
  test(`non-transient or unproven failure is not replayed: ${message}`, async () => {
    const f = fixture(1), run = await f.create(); await f.engine.tick(); fail(f.jobs.get("synthetic-job-1"), message);
    await f.engine.tick(); f.advance(WAIT); await f.makeEngine().tick();
    assert.equal(f.posts.length, 1); assert.equal((await f.result(run)).items[0].status, "failed");
  });
}

for (const kind of ["restoreFailed", "restoreUnproven", "badDiagnostic", "wrongErrorCode", "cancelled", "expired", "wrongScope"]) {
  test(`${kind} cannot become a transient collection retry`, async () => {
    const f = fixture(1), run = await f.create(); await f.engine.tick(); const job = f.jobs.get("synthetic-job-1"); fail(job);
    if (kind === "restoreFailed") job.result.diagnostic.restorationErrors = ["not restored"];
    if (kind === "restoreUnproven") delete job.result.diagnostic.restorationErrors;
    if (kind === "badDiagnostic") job.result.diagnostic.runnerReason = "not-json";
    if (kind === "wrongErrorCode") job.result.errorCode = "xhs_data_settings_restore_failed";
    if (kind === "cancelled" || kind === "expired") job.status = kind;
    if (kind === "wrongScope") {
      job.result = { errorCode: "recent_window_not_proven", collection: { ...collection(job, { complete: false }), app_slot: "app2" } };
    }
    await f.engine.tick(); f.advance(WAIT); await f.makeEngine().tick();
    assert.equal(f.posts.length, 1); assert.equal((await f.result(run)).items[0].status, "failed");
  });
}

for (const field of ["jobId", "deviceId", "xhsAppSlot", "xhsAccountId", "clientRequestId"]) {
  test(`wrong ${field} is unknown and never grants a new attempt`, async () => {
    const f = fixture(1), run = await f.create(); await f.engine.tick(); const job = f.jobs.get("synthetic-job-1"); fail(job); job[field] = "wrong";
    await f.engine.tick(); f.advance(WAIT); await f.makeEngine().tick();
    assert.equal(f.posts.length, 1); assert.equal((await f.result(run)).items[0].status, "unknown");
  });
}

for (const stop of [true, false]) {
  test(`${stop ? "stop" : "deadline"} retains an executed failure instead of converting it to an untested skip`, async () => {
    const f = fixture(1), run = await f.create(); await f.engine.tick(); const first = f.jobs.get("synthetic-job-1");
    first.status = "failed"; first.result = { errorCode: "recent_window_not_proven", collection: collection(first, { complete: false, title: "retained" }) };
    await f.engine.tick();
    if (stop) await f.engine.stop(f.clients[0].clientId, run.runId); else f.advance(4 * 3600_000);
    await f.makeEngine().tick(); const result = await f.result(run);
    assert.equal(result.status, "completed"); assert.equal(f.posts.length, 1); assert.equal(result.items[0].status, "failed");
    assert.equal(result.items[0].jobId, first.jobId); assert.equal(result.items[0].clientRequestId, first.clientRequestId);
    assert.equal(result.items[0].data.notes[0].title, "retained"); assert.ok(result.items[0].retryNotRunReason);
  });
}

test("unknown reply on the fresh collection only queries that reference, including after deadline", async () => {
  const f = fixture(1), run = await f.create(); await f.engine.tick(); fail(f.jobs.get("synthetic-job-1")); await f.engine.tick();
  const submit = f.platform.submit; f.platform.submit = async item => { await submit(item); throw new Error("reply lost"); };
  f.advance(WAIT); await f.engine.tick(); const ref = f.posts[1].clientRequestId;
  f.platform.submission = async lookup => { assert.equal(lookup, ref); return structuredClone(f.jobs.get("synthetic-job-2")); };
  f.advance(4 * 3600_000); finish(f.jobs.get("synthetic-job-2")); await f.makeEngine().tick();
  assert.equal(f.posts.length, 2); assert.equal((await f.result(run)).complete, true);
});

test("persistence failure in a retry plan prevents POST; restart safely keeps the single retry budget", async () => {
  const f = fixture(1), run = await f.create(); await f.engine.tick(); fail(f.jobs.get("synthetic-job-1")); const set = f.store.set;
  f.store.set = async (k, v) => { if (v.items?.some(i => i.collectionAttempts?.length)) throw Error("write failed"); return set(k, v); };
  await assert.rejects(f.engine.tick(), /write failed/); assert.equal(f.posts.length, 1);
  f.store.set = set; await f.makeEngine().tick(); f.advance(WAIT); await f.makeEngine().tick(); assert.equal(f.posts.length, 2);
  assert.equal((await f.result(run)).items[0].collectionAttempts.length, 1);
});

test("cooldowns release global capacity, cap five phones and preserve the 100-slot denominator", async () => {
  const f = fixture(100), run = await f.create();
  for (let tick = 0; tick < 100; tick++) {
    await f.makeEngine().tick();
    for (const job of f.jobs.values()) if (job.status === "running") {
      if (!job.clientRequestId.endsWith(":collect1")) fail(job); else finish(job);
    }
    f.advance(WAIT);
  }
  await f.makeEngine().tick();
  const rows = [];
  for (let offset = 0; offset !== null;) {
    const page = await f.engine.results(f.clients[0].clientId, run.runId, offset, 20); rows.push(...page.items); offset = page.nextOffset;
  }
  assert.equal(f.peak, 5); assert.equal(f.posts.length, 200); assert.equal(rows.length, 100);
  assert.ok(rows.every(i => i.status === "succeeded" && i.collectionAttempts.length === 1));
  assert.equal(new Set(f.posts.map(i => i.clientRequestId)).size, 200);
});

test("pre-upgrade active runs retain the old policy and completed historical runs remain byte-for-byte intact", async () => {
  const f = fixture(1), run = await f.create(); const key = `run/${run.runId}`, saved = await f.store.get(key);
  delete saved.recoveryPolicyVersion; await f.store.set(key, saved); f.devices[0].adbOnline = false;
  await f.engine.tick(); const completed = await f.store.get(key); assert.equal(completed.items[0].status, "skipped");
  f.devices[0].adbOnline = true; f.advance(WAIT); await f.makeEngine().tick(); assert.deepEqual(await f.store.get(key), completed);
  assert.equal(f.posts.length, 0);
});

test("real PostgreSQL restart retains original partial data, final offline notice waits until window end", {
  skip: !process.env.XHS_BATCH_TEST_DATABASE_URL, timeout: 20_000,
}, async t => {
  const url = new URL(process.env.XHS_BATCH_TEST_DATABASE_URL);
  assert.ok(["127.0.0.1", "localhost"].includes(url.hostname) && url.pathname.startsWith("/xhs_batch_test_"));
  const { default: pg } = await import("pg"); const control = new pg.Pool({ connectionString: url.href });
  const name = `xhs_batch_test_recovery_${crypto.randomBytes(6).toString("hex")}`;
  await control.query(`create database ${name}`); url.pathname = "/" + name;
  const pool = new pg.Pool({ connectionString: url.href, max: 4 }); let store;
  t.after(async () => { if (store) await store.close(); await pool.end(); await control.query(`drop database ${name}`); await control.end(); });
  await pool.query(await fs.readFile(new URL("../../deploy/xhs-batch/schema.sql", import.meta.url), "utf8"));
  store = await createBatchStore(pool); const f = fixture(3, store);
  await f.engine.configure(f.clients[0].clientId, { enabled: true, time: "02:00", windowMinutes: 240, concurrency: 5 });
  f.devices[1].adbOnline = false; await f.engine.tick(); const [run] = await store.runs(); const first = f.jobs.get("synthetic-job-1");
  first.status = "failed"; first.result = { errorCode: "recent_window_not_proven", collection: collection(first, { complete: false, title: "old row" }) };
  await f.engine.tick(); const before = await store.get(`run/${run.runId}`); await store.close(); store = await createBatchStore(pool);
  f.store.get = store.get; f.store.set = store.set; f.store.runs = store.runs; f.store.assertHealthy = store.assertHealthy;
  assert.deepEqual(await store.get(`run/${run.runId}`), before);
  const sent = [], config = parseLoginNotificationConfig({ clientId: f.clients[0].clientId,
    from: "2026-11-10T18:00:00.000Z", webhookUrl: "https://open.feishu.cn/open-apis/bot/v2/hook/00000000-0000-4000-8000-000000000000" });
  const sender = { send: async text => { sent.push(text); return { status: "sent" }; } };
  const notify = () => notifyDailyLogouts(pool, config, sender, () => f.now);
  await notify(); assert.equal(sent.length, 0);
  f.advance(WAIT); await f.makeEngine().tick(); finish(f.jobs.get("synthetic-job-2")); await f.makeEngine().tick();
  finish(f.jobs.get("synthetic-job-3")); await f.makeEngine().tick();
  await notify(); assert.equal(sent.length, 0);
  f.advance(4 * 3600_000 - WAIT); await f.makeEngine().tick(); const result = await f.result(run);
  assert.equal(result.counts.succeeded, 2); assert.equal(result.counts.skipped, 1);
  assert.equal(result.items[0].data.notes.length, 0);
  assert.equal((await store.get(result.items[0].collectionAttempts[0].resultRecordKey)).data.notes[0].title, "old row");
  await notify(); await notify();
  assert.equal(sent.length, 1); assert.match(sent[0], /采集时手机离线/);
});
