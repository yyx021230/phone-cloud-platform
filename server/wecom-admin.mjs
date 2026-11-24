import { WECOM_PREVIEW_KIND, publicPreview, previewSendState } from "./wecom-preview.mjs";

const states = new Set(["queued", "running", "sent", "already_contact", "previewed", "needs_review", "failed", "cancelled", "expired"]);
const identifier = /^[A-Za-z0-9_-]{1,100}$/;
const reject = (message, statusCode) => Object.assign(new Error(message), { statusCode });
const mask = value => String(value || "").replace(/1[3-9]\d{9}/g, phone => phone.slice(0, 3) + "****" + phone.slice(-4));

function leadId(job) {
  return /^cps_[a-f0-9]{64}$/.test(job.wecomRequestId || "")
    ? /^leadId:([1-9]\d{0,18})$/.exec(job.wecomDescription || "")?.[1] || "" : "";
}

function outcome(job, preview) {
  if (job.status === "queued" || job.status === "running") return job.status;
  if (preview.result.addFriendLimitConfirmed === true) return "failed";
  if (preview.result.invitationRequestConfirmed === true) return "sent";
  if (preview.result.code === "already_contact" && preview.result.sendStatus === "not_attempted") return "already_contact";
  if (job.status === "stalled" || previewSendState(job) === "unknown" || preview.result.remarkSaveStatus === "unknown") return "needs_review";
  if (job.status === "succeeded" && preview.result.status === "ready_before_send") return "previewed";
  return ["cancelled", "expired"].includes(job.status) ? job.status : "failed";
}

function row(job, preview) {
  return {
    jobId: preview.jobId, requestId: preview.requestId, leadId: leadId(job),
    deviceNumber: preview.deviceNumber, appSlot: preview.appSlot, mode: preview.mode,
    customerPhone: /^1[3-9]\d{9}$/.test(job.phoneNumber || "") ? mask(job.phoneNumber) : "", state: outcome(job, preview),
    code: preview.result.code, createdAt: preview.createdAt, completedAt: preview.completedAt,
  };
}

export function listWecomAdminTasks(jobs, params) {
  const after = params.get("after") || "";
  const deviceNumber = params.get("deviceNumber") || "";
  const state = params.get("state") || "";
  const reference = params.get("reference") || "";
  if ((after && !identifier.test(after)) || (deviceNumber && !/^[1-9]\d{0,2}$/.test(deviceNumber)) ||
      (state && !states.has(state)) || (reference && !identifier.test(reference))) throw reject("invalid_wecom_admin_filter", 400);

  const ordered = jobs.filter(job => job.kind === WECOM_PREVIEW_KIND)
    .sort((a,b) => String(b.createdAt).localeCompare(String(a.createdAt)) || b.jobId.localeCompare(a.jobId));
  const first = after ? ordered.findIndex(job => job.jobId === after) : -1;
  if (after && first === -1) throw reject("wecom_admin_cursor_expired", 409);
  const tasks = [];
  for (const job of ordered.slice(first + 1)) {
    if (deviceNumber && job.wecomDeviceNumber !== deviceNumber) continue;
    if (reference && ![job.jobId, job.wecomRequestId, leadId(job)].includes(reference)) continue;
    const entry = row(job, publicPreview(job));
    if (state && entry.state !== state) continue;
    tasks.push(entry);
    if (tasks.length === 21) return { tasks: tasks.slice(0, 20), nextCursor: tasks[19].jobId };
  }
  return { tasks, nextCursor: null };
}

export function wecomAdminTaskDetail(job, task, evidenceUrl) {
  const preview = publicPreview(job);
  const matchingTask = task?.type === WECOM_PREVIEW_KIND && task.payload?.automationJobId === job.jobId && task.taskId === job.windowsTaskId;
  const events = matchingTask && Array.isArray(task.events) ? task.events : [];
  const failure = events.findLast(event => event.detail?.diagnostic?.wecomFailureCapture);
  const captured = events.findLast(event => event.detail?.diagnostic?.wecomFailureCapture?.state === "captured" && event.screenshot?.evidenceId);
  const screenshotId = captured?.screenshot?.evidenceId;
  return {
    ...row(job, preview),
    execution: preview.result.execution || null,
    errorInfo: preview.result.errorInfo || null,
    failureSummary: mask(failure?.uiSnapshot || "").slice(0, 1500),
    screenshot: typeof screenshotId === "string" && identifier.test(screenshotId)
      ? { url: evidenceUrl(screenshotId), capturedAt: captured.screenshot.capturedAt || captured.createdAt } : null,
  };
}
