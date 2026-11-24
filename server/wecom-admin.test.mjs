import assert from "node:assert/strict";
import test from "node:test";
import { listWecomAdminTasks, wecomAdminTaskDetail } from "./wecom-admin.mjs";

const fixture = number => ({
  kind: "wecom_customer_preview", status: "failed", wecomDeviceNumber: "203", wecomAppSlot: "main",
  phoneNumber: "19900000005", jobId: "job-" + number, windowsTaskId: "task-" + number,
  wecomRequestId: "fixture-" + number, createdAt: new Date(Date.UTC(2026, 10, 23, 0, number)).toISOString(),
  result: { previewCode: "not_found", previewStatus: "blocked" }
});

test("admin task paging stays on the same history when newer tasks arrive", () => {
  const jobs = Array.from({ length: 25 }, (_, index) => fixture(index));
  jobs.push({ ...fixture(70), kind: "alipay_name_query" });
  const first = listWecomAdminTasks(jobs, new URLSearchParams("state=failed"));
  assert.equal(first.tasks.length, 20);
  assert.equal(first.tasks[0].jobId, "job-24");
  assert.equal(first.tasks[0].customerPhone, "199****0005");
  assert.equal(first.nextCursor, "job-5");
  const second = listWecomAdminTasks([fixture(50), ...jobs], new URLSearchParams("after=" + first.nextCursor));
  assert.deepEqual(second.tasks.map(task => task.jobId), ["job-4", "job-3", "job-2", "job-1", "job-0"]);
  assert.equal(second.nextCursor, null);
  assert.throws(() => listWecomAdminTasks(jobs, new URLSearchParams("after=missing")), /wecom_admin_cursor_expired/);
});

test("admin detail uses only marked screenshots from the same task", () => {
  const job = fixture(5);
  const evidence = { screenshot:{evidenceId:"fixture-proof"}, uiSnapshot:"目标 19900000005" };
  const source = { type: job.kind, taskId: job.windowsTaskId, payload:{ automationJobId: job.jobId }, events:[evidence] };
  const url = id => "/fixture/" + id;
  assert.equal(wecomAdminTaskDetail(job, source, url).screenshot, null);
  evidence.detail = { diagnostic:{ wecomFailureCapture:{ state:"captured" } } };
  const detail = wecomAdminTaskDetail(job, source, url);
  assert.equal(detail.screenshot.url, "/fixture/fixture-proof");
  assert.equal(detail.failureSummary, "目标 199****0005");
  assert.equal(wecomAdminTaskDetail(job, { ...source, taskId:"another-task" }, url).screenshot, null);
});

test("a proven rate-limit failure is displayed as failed while the send claim stays fenced", () => {
  const job = { ...fixture(1), wecomMode: "send", wecomSendClaimAt: "2026-11-23T07:21:00Z",
    result: { previewCode: "wecom_add_friend_too_frequent", previewStatus: "blocked", sendStatus: "unknown",
      addFriendLimitConfirmed: true, addFriendLimitProof: "wecom_system_dialog_v1" } };
  assert.equal(listWecomAdminTasks([job], new URLSearchParams("state=failed")).tasks[0].state, "failed");
  delete job.result.addFriendLimitProof;
  assert.equal(listWecomAdminTasks([job], new URLSearchParams("state=needs_review")).tasks[0].state, "needs_review");
});
