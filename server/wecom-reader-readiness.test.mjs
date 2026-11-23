import assert from "node:assert/strict";
import test from "node:test";
import { createWecomReaderReadiness, latestWecomReaderFaults, WECOM_READER_UNAVAILABLE } from "./wecom-reader-readiness.mjs";

test("a Poco fault survives process startup and only a fresh matching idle-device proof clears it", () => {
  const device = { deviceId: "adb:fixture200", adb: { agentId: "agent-a", serial: "fixture200" } };
  const completedAt = "2026-11-19T06:50:55.030Z";
  const job = { jobId: "fault", kind: "wecom_customer_preview", deviceId: device.deviceId,
    status: "failed", completedAt, result: { previewCode: "poco_already_running" } };
  let now = Date.parse("2026-11-19T07:00:00Z"), idle = true, jobs = [job], seq = 0;
  const readiness = createWecomReaderReadiness({ jobs: () => jobs, findDevice: () => device, canObserve: () => idle,
    now: () => now, id: () => `proof-${++seq}` });
  assert.equal(readiness.reason(device), WECOM_READER_UNAVAILABLE);
  assert.equal(readiness.reason({ deviceId: "adb:fixture201" }), "");
  assert.equal(readiness.candidate("agent-b"), null);
  const initial = readiness.candidate("agent-a");
  assert.equal(readiness.candidate("agent-a"), null);
  assert.equal(readiness.report("agent-b", { probeId: initial.probeId, readersAbsent: true }), false);
  idle = false;
  assert.equal(readiness.report("agent-a", { probeId: initial.probeId, readersAbsent: true }), false);
  assert.equal(readiness.candidate("agent-a"), null);
  assert.equal(readiness.reason(device), WECOM_READER_UNAVAILABLE);

  idle = true;
  const timed = readiness.candidate("agent-a");
  now += 21_000;
  assert.equal(readiness.report("agent-a", { probeId: timed.probeId, readersAbsent: true }), false);
  const fresh = readiness.candidate("agent-a");
  assert.equal(readiness.report("agent-a", { probeId: fresh.probeId, readersAbsent: true }), true);
  assert.equal(readiness.reason(device), "");
  assert.equal(readiness.reason({ ...device, adb: { ...device.adb, serial: "replacement" } }), WECOM_READER_UNAVAILABLE);
  now += 120_001;
  assert.equal(readiness.reason(device), WECOM_READER_UNAVAILABLE);
  jobs = [job, { ...job, jobId: "newer-unrelated", completedAt: "2026-11-19T06:55:00Z",
    result: { previewCode: "wecom_launch_not_ready" } }];
  assert.equal(readiness.reason(device), WECOM_READER_UNAVAILABLE);
  jobs.push({ ...job, jobId: "newer-success", completedAt: "2026-11-19T06:56:00Z", status: "succeeded", result: {} });
  assert.equal(readiness.reason(device), "");
  assert.equal(readiness.candidate("agent-a"), null);
  assert.deepEqual(job.result, { previewCode: "poco_already_running" });
});

test("the Agent only observes the server's idle candidate and avoids stale reports during local use", async () => {
  const { observeWecomReader } = await import("../windows-agent/src/wecom-reader-readiness.mjs");
  const config = { agentId: "agent-a" };
  let idle = true;
  const calls = [];
  const api = async (route, opts) => {
    calls.push({ route, opts });
    return { probe: { probeId: "valid-id", serial: "fixture200" } };
  };
  const options = { config, agentDir: "/fixture", api, canObserve: serial => idle && serial === "fixture200" };
  await observeWecomReader({ ...options, probe: async (input, opts) => {
    assert.deepEqual(input, { serial: "fixture200" });
    assert.equal(opts.script, "wecom_reader_readiness.py");
    assert.throws(() => opts.validate({}), /observation_invalid/);
    return opts.validate(false);
  } });
  assert.deepEqual(calls.at(-1).opts, { method: "POST", body: { probeId: "valid-id", readersAbsent: false } });
  const before = calls.length;
  await observeWecomReader({ ...options, probe: async () => { idle = false; return true; } });
  assert.equal(calls.length, before + 1);
  await observeWecomReader({ ...options, probe: async () => assert.fail("busy phone was probed") });
  assert.equal(calls.length, before + 2);
});

test("a Poco launch identity failure marks only its own phone unavailable after a successful preflight", () => {
  const device = { deviceId: "adb:fixture202", adb: { agentId: "agent-a", serial: "fixture202" } };
  const otherDevice = { deviceId: "adb:fixture201" };
  const completedAt = "2026-11-20T05:01:02.651Z";
  for (const code of ["poco_owner_unconfirmed", "poco_pid_unconfirmed"]) {
    const job = { jobId: "launch-failure", kind: "wecom_customer_preview", deviceId: device.deviceId, status: "failed",
      completedAt, result: { previewCode: code, diagnostic: { wecomExecution: {
        events: [{ phase: "device_preflight", state: "end" }]
      } } } };
    const readiness = createWecomReaderReadiness({ jobs: () => [job], findDevice: () => device, canObserve: () => true, id: () => "probe-202" });
    assert.deepEqual([...latestWecomReaderFaults([job])], [[device.deviceId, job.jobId]]);
    assert.equal(readiness.reason(device), WECOM_READER_UNAVAILABLE);
    assert.equal(readiness.reason(otherDevice), "");
    const probe = readiness.candidate(device.adb.agentId);
    assert.equal(readiness.report(device.adb.agentId, { probeId: probe.probeId, readersAbsent: false }), true);
    assert.equal(readiness.reason(device), WECOM_READER_UNAVAILABLE);
    const next = readiness.candidate(device.adb.agentId);
    assert.equal(readiness.report(device.adb.agentId, { probeId: next.probeId, readersAbsent: true }), true);
    assert.equal(readiness.reason(device), "");
  }
});
