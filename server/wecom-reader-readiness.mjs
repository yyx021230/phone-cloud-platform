import { randomUUID } from "node:crypto";

export const WECOM_READER_UNAVAILABLE = "wecom_poco_unavailable";
const faultCodes = new Set([
  "poco_already_running", "poco_recovery_unconfirmed", "poco_owner_changed",
  "poco_owner_unconfirmed", "poco_pid_unconfirmed"
]);
const proofLifetimeMs = 120_000;
const challengeLifetimeMs = 20_000;

// A completed task is the durable evidence of a fault. Recovery is a short-lived
// device observation, never a lock change or an update to the old job.
export function latestWecomReaderFaults(jobs) {
  const observations = new Map();
  for (const job of jobs) {
    if (job.kind !== "wecom_customer_preview" || !job.deviceId || !job.jobId) continue;
    const at = Date.parse(job.completedAt || "");
    if (!Number.isFinite(at) || !["failed", "succeeded"].includes(job.status)) continue;
    const fault = faultCodes.has(job.result?.previewCode);
    const passed = job.status === "succeeded" || job.result?.diagnostic?.wecomExecution?.events?.some(
      event => event.phase === "device_preflight" && event.state === "end");
    if (!fault && !passed) continue;
    const prior = observations.get(job.deviceId);
    if (!prior || at > prior.at || (at === prior.at && fault && !prior.fault)) {
      observations.set(job.deviceId, { at, fault, jobId: job.jobId });
    }
  }
  return new Map([...observations].filter(([, row]) => row.fault).map(([deviceId, row]) => [deviceId, row.jobId]));
}

export function createWecomReaderReadiness({ jobs, findDevice, canObserve, now = Date.now, id = randomUUID }) {
  const observations = new Map();
  const pending = new Map();
  const faults = () => latestWecomReaderFaults(jobs());

  function binding(device) {
    return JSON.stringify([device?.adb?.agentId, device?.adb?.serial]);
  }

  function reason(device, current = faults()) {
    const fault = current.get(device.deviceId);
    if (!fault) return "";
    const observed = observations.get(device.deviceId);
    return observed?.fault === fault && observed.binding === binding(device)
      && observed.readersAbsent && now() - observed.at < proofLifetimeMs ? "" : WECOM_READER_UNAVAILABLE;
  }

  function candidate(agentId) {
    const at = now();
    const prior = pending.get(agentId);
    if (prior?.until > at) return null;
    const current = faults();
    for (const deviceId of observations.keys()) if (!current.has(deviceId)) observations.delete(deviceId);
    const choices = [...current].map(([deviceId, fault]) => ({ device: findDevice(deviceId), fault }))
      .filter(({ device }) => device?.adb?.agentId === agentId && canObserve(device))
      .sort((a, b) => (observations.get(a.device.deviceId)?.at ?? 0) - (observations.get(b.device.deviceId)?.at ?? 0));
    const picked = choices[0];
    if (!picked) return null;
    const { device, fault } = picked;
    const probeId = id();
    pending.set(agentId, { probeId, fault, deviceId: device.deviceId, binding: binding(device), until: at + challengeLifetimeMs });
    return { probeId, serial: device.adb.serial };
  }

  function report(agentId, body) {
    const expected = pending.get(agentId);
    if (!expected || expected.until <= now() || body?.probeId !== expected.probeId
      || typeof body.readersAbsent !== "boolean" || Object.keys(body).length !== 2) return false;
    pending.delete(agentId);
    const device = findDevice(expected.deviceId);
    if (device?.adb?.agentId !== agentId || expected.binding !== binding(device)
      || faults().get(expected.deviceId) !== expected.fault || !canObserve(device)) return false;
    observations.set(device.deviceId, { fault: expected.fault, binding: expected.binding, readersAbsent: body.readersAbsent, at: now() });
    return true;
  }

  return { reason, faults, candidate, report };
}
