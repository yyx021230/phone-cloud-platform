import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { on, once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import pg from "pg";
import WebSocket from "ws";

const url = process.env.SMS_REFRESH_TEST_DATABASE_URL;

test("SMS refresh HTTP commit, lost reply, relay liveness and checkpoint-free restart", {skip: !url, timeout: 45_000}, async () => {
  const db = new URL(url);
  assert.equal(db.hostname, "localhost");
  assert.equal(db.pathname, "/sms_refresh_fixture");
  assert.ok(db.searchParams.get("host")?.startsWith(os.tmpdir()) || db.searchParams.get("host")?.startsWith("/tmp/"));
  const pool = new pg.Pool({connectionString: url, statement_timeout: 5000});
  const tmp = await mkdtemp(path.join(os.tmpdir(), "sms-refresh-http-"));
  const listener = net.createServer();
  listener.listen(0, "127.0.0.1");
  await once(listener, "listening");
  const base = "http://127.0.0.1:" + listener.address().port;
  await new Promise(resolve => listener.close(resolve));
  const admin = randomUUID(), agent = randomUUID(), user = randomUUID();
  let app, relay, browser, lock;
  const agentHeaders = {authorization: "Bearer " + agent};
  async function start() {
    app = spawn(process.execPath, ["server/index.mjs"], {cwd: new URL("../", import.meta.url), stdio: ["ignore", "ignore", "pipe"], env: {
      PATH: process.env.PATH, HOST: "127.0.0.1", PORT: new URL(base).port, DATA_DIR: tmp,
      STORAGE_BACKEND: "postgres", DATABASE_URL: url, POSTGRES_BOOTSTRAP_FROM_JSON: "true",
      ADMIN_API_TOKEN: admin, WINDOWS_AGENT_TOKEN: agent, WINDOWS_AGENT_ONLINE_SECONDS: "600",
      USER_SMS_REFRESH_COOLDOWN_SECONDS: "1"
    }});
    let diagnostic = "";
    app.stderr.on("data", chunk => { diagnostic = (diagnostic + chunk).slice(-2000); });
    app.diagnostic = () => diagnostic;
    for (let i = 0; i < 200; i++) {
      assert.equal(app.exitCode, null, "fixture service exited before ready");
      if (await fetch(base + "/healthz").then(r => r.ok, () => false)) return;
      await sleep(30);
    }
    assert.fail("fixture service did not start");
  }
  async function stop() {
    if (!app || app.exitCode !== null || app.signalCode) return;
    const done = once(app, "exit");
    app.kill("SIGKILL"); // crash before the scheduled checkpoint
    await done;
  }
  function refresh(device, source = "sms_panel_open", signal, token = user) {
    return fetch(base + "/api/v1/user/devices/" + device + "/sms-library/refresh", {
      method: "POST", headers: {authorization: "Bearer " + token, "content-type": "application/json"},
      body: JSON.stringify({source}), signal
    });
  }
  const snapshot = async () => (await pool.query("select xmin::text as revision from phone_cloud_state")).rows;
  const counts = async () => (await pool.query(`select
    (select count(*)::int from phone_cloud_sms_refresh_cooldowns) as rates,
    (select count(*)::int from phone_cloud_windows_tasks where data->>'type'='sms_sync_now') as tasks,
    (select count(*)::int from phone_cloud_audit_events where data->>'action'='user_sms_library_refresh') as audits`)).rows[0];
  try {
    assert.equal((await pool.query("select to_regclass('public.phone_cloud_state') as existing")).rows[0].existing, null, "use an empty disposable database");
    await writeFile(path.join(tmp, "state.json"), JSON.stringify({
      users: [{userId: "test-user", username: "fixture-user", role: "user"}],
      sessions: [{sessionId: "fixture-session", userId: "test-user", role: "user",
        tokenHash: createHash("sha256").update(user).digest("hex"), expiresAt: new Date(Date.now() + 600_000).toISOString()}],
      windowsAgents: [{agentId: "fixture", lastSeenAt: new Date().toISOString()}],
      devices: ["A", "B", "waiting", "expired"].map(id => ({deviceId: id, adb: {state: "device", serial: id,
        agentId: ["A", "B"].includes(id) ? "fixture" : "offline-agent", lastSeenAt: new Date().toISOString()}})),
      windowsTasks: ["waiting", "expired"].map(id => {
        const at = new Date(Date.now() - (id === "expired" ? 600_000 : 2000)).toISOString();
        return {taskId: id, type: "sms_sync_now", deviceId: id, adbSerial: id, agentId: "offline-agent",
          status: "stalled", recoverable: true, createdAt: at, updatedAt: at, stalledAt: at};
      }),
      smsLibraryRefreshes: [{key: "test-user:B:auto", at: Date.now()}]
    }));
    await start();
    const before = await snapshot();
    assert.equal((await refresh("B")).status, 429, "upgrade respects legacy cooldown");
    await pool.query("alter table phone_cloud_audit_events add constraint fixture_fault check (data->>'action' <> 'user_sms_library_refresh')");
    assert.equal((await refresh("A")).status, 500);
    assert.deepEqual(await counts(), {rates: 0, tasks: 0, audits: 0}, "all three writes roll back");
    const next = () => fetch(base + "/api/v1/windows-agents/fixture/tasks/next", {headers: agentHeaders}).then(r => r.json());
    assert.equal((await next()).task, null, "failed transaction never dispatches");

    await pool.query("alter table phone_cloud_audit_events drop constraint fixture_fault");
    lock = await pool.connect();
    await lock.query("begin");
    await lock.query("select pg_advisory_xact_lock(hashtext('fixture'), hashtext('A'))");
    const controller = new AbortController();
    const lost = refresh("A", "sms_panel_open", controller.signal).catch(err => err);
    let waiting = false;
    for (let i = 0; i < 100 && !waiting; i++) {
      waiting = (await pool.query("select exists(select 1 from pg_locks where locktype='advisory' and not granted and database=(select oid from pg_database where datname=current_database())) as waiting")).rows[0].waiting;
      if (!waiting) await sleep(10);
    }
    assert.ok(waiting, "real HTTP request is blocked in the fixture transaction");
    // A separate synthetic phone uses both production control sockets while the SMS transaction waits.
    const wsBase = base.replace("http:", "ws:");
    relay = new WebSocket(wsBase + "/api/v1/windows-agents/fixture/screen-relay", {headers: agentHeaders});
    relay.on("message", data => {
      const message = JSON.parse(data);
      if (message.type === "screen_control") relay.send(JSON.stringify({
        type: "screen_control_ack", sessionId: message.sessionId,
        sequenceId: message.control.sequenceId, action: "key", status: "injected", agentElapsedMs: 0
      }));
    });
    await once(relay, "open");
    const sessionResponse = await fetch(base + "/api/v1/user/devices/B/screen-sessions", {
      method: "POST", headers: {authorization: "Bearer " + admin, "content-type": "application/json"}, body: "{}"
    });
    assert.equal(sessionResponse.status, 201);
    const session = await sessionResponse.json();
    browser = new WebSocket(wsBase + "/realtime/v1/sessions/" + session.session.sessionId + "/control", [session.browserToken]);
    await once(browser, "open");
    for (let sequenceId = 1; sequenceId <= 8; sequenceId++) {
      const replies = on(browser, "message", {signal: AbortSignal.timeout(2000)});
      browser.send(JSON.stringify({type: "key", key: "back", sequenceId}));
      for await (const [data] of replies) {
        const ack = JSON.parse(data);
        if (ack.type !== "screen_control_ack") continue;
        assert.equal(ack.sequenceId, sequenceId);
        assert.equal(ack.status, "injected");
        break;
      }
    }
    assert.equal((await next()).task, null, "uncommitted task is invisible to agent");
    controller.abort();
    assert.equal((await lost).name, "AbortError");
    const repeated = Array.from({length: 12}, () => refresh("A"));
    const manual = refresh("A", "manual_user_request");
    await lock.query("commit");
    lock.release();
    lock = null;
    assert.deepEqual((await Promise.all(repeated)).map(r => r.status), Array(12).fill(429));
    const accepted = await manual;
    assert.equal(accepted.status, 202);
    const {task} = await accepted.json();
    assert.deepEqual(await counts(), {rates: 2, tasks: 1, audits: 2});
    const other = await refresh("A", "sms_panel_open", undefined, admin);
    assert.equal(other.status, 202, "a different caller has an independent cooldown");
    assert.equal((await other.json()).task.taskId, task.taskId);
    assert.deepEqual(await snapshot(), before, "accepted refresh never rewrote full checkpoint");
    browser.terminate();
    relay.terminate();
    await stop();
    // Displace the durable task from the normal recent-history overlay.
    await pool.query(`insert into phone_cloud_windows_tasks(task_id,status,updated_at,data)
      select 'noise-'||n, 'success', now()+interval '1 hour', jsonb_build_object('taskId','noise-'||n,'status','success')
      from generate_series(1,5001) as n`);
    await start();
    const rejected = await refresh("A");
    assert.equal(rejected.status, 429);
    assert.ok((await rejected.json()).retryAfterSeconds > 0);
    const delivered = await next();
    assert.equal(delivered.task?.taskId, task.taskId, JSON.stringify(delivered) + app.diagnostic());
    await sleep(1100);
    const expired = await refresh("A", "manual_user_request");
    assert.equal(expired.status, 202);
    assert.equal((await expired.json()).task.taskId, task.taskId, "expired manual cooldown reuses the running task");
    assert.deepEqual(await counts(), {rates: 3, tasks: 1, audits: 4});
    const offlineReply = await refresh("waiting");
    assert.equal(offlineReply.status, 202);
    assert.equal((await offlineReply.json()).task.taskId, "waiting", "recoverable offline task is reused");
    const replacement = await refresh("expired");
    assert.equal(replacement.status, 202);
    assert.notEqual((await replacement.json()).task.taskId, "expired", "expired recovery cannot block a fresh refresh");
  } finally {
    if (lock) { await lock.query("rollback"); lock.release(); }
    browser?.terminate();
    relay?.terminate();
    await stop();
    await pool.end();
    await rm(tmp, {recursive: true, force: true});
  }
});
