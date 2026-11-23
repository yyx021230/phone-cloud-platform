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
