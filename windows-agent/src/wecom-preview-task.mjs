import {confirmedWecomAck} from './wecom-ack-proof.mjs';
import { spawn } from "node:child_process";
import path from "node:path";
import { StringDecoder } from "node:string_decoder";
import { WECOM_DIAGNOSTIC_PREFIX, wecomProgress, wecomExecution, progressSummary } from "./wecom-diagnostics.mjs";
import { createPhysicalLifecycle, WECOM_READY_PREFIX } from "./wecom-cleanup-protocol.mjs";

const evidenceLabels = new Map(Object.entries({
  user_does_not_exist: "该用户不存在", user_not_found: "用户不存在", no_matching_user: "未找到相关用户",
  search_failed: "查找失败", profile: "个人信息",
  customer_detail: "客户详情", telephone: "电话", phone_input: "手机号",
  remark_entry: "设置备注和描述", tag_entry: "设置标签", description: "描述",
  add_contact: "添加为联系人", send_invitation: "发送添加邀请", login: "登录", add_limit: "添加好友过于频繁"
}));
const evidenceReasons = new Map(Object.entries({
  page_not_observed: "没有取得可核对的企微页面",
  context_unconfirmed: "无法确认原任务或前台窗口",
  page_changed: "截屏期间页面变化",
  mask_unavailable: "画面没有可安全保留的控件",
  read_unavailable: "页面或图像读取失败",
  cleanup_only: "失败发生在清理阶段",
  worker_unavailable: "执行器未返回取证结果",
  invalid_image: "图像未通过格式校验"
}));
const PNG_SIGNATURE = Buffer.from("89504e470d0a1a0a", "hex");

function failureScreenshot(value) {
  if (value?.mimeType !== "image/png" || typeof value.dataUrl !== "string" ||
      value.dataUrl.length > 65_558 || !Number.isInteger(value.width) || !Number.isInteger(value.height) ||
      value.width < 1 || value.width > 360 || value.height < 1 || value.height > 820 ||
      typeof value.capturedAt !== "string" || !/^\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|\+00:00)$/.test(value.capturedAt)) return null;
  const match = /^data:image\/png;base64,([A-Za-z0-9+/]+={0,2})$/.exec(value.dataUrl);
  if (!match) return null;
  const bytes = Buffer.from(match[1], "base64");
  if (bytes.length !== value.sizeBytes || bytes.length < 33 || bytes.length > 48 * 1024 ||
      bytes.toString("base64") !== match[1] || !bytes.subarray(0, 8).equals(PNG_SIGNATURE) ||
      bytes.toString("ascii", 12, 16) !== "IHDR" || bytes.readUInt32BE(16) !== value.width ||
      bytes.readUInt32BE(20) !== value.height) return null;
  return {
    mimeType: "image/png", dataUrl: value.dataUrl, sizeBytes: bytes.length,
    width: value.width, height: value.height, capturedAt: value.capturedAt
  };
}

function failureEvidence(value, execution) {
  const claim = value?.diagnostic?.wecomFailureCapture;
  const screenshot = claim?.state === "captured" ? failureScreenshot(value?.screenshot) : null;
  const reason = claim?.state === "captured" ? "invalid_image"
    : evidenceReasons.has(claim?.reason) ? claim.reason : "worker_unavailable";
  const facts = {
    state: screenshot ? "captured" : "unavailable", ...(screenshot ? {} : { reason }),
    ...(Array.isArray(claim?.labels) ? { labels: [...new Set(claim.labels.filter(x => evidenceLabels.has(x)))].slice(0, 16) } : {})
  };
  if (/^[a-z][a-z0-9_]{0,99}$/.test(claim?.originalCode || "")) facts.originalCode = claim.originalCode;
  for (const name of ["targetNumberVisible", "otherNumberVisible", "recipientProfileVerified"]) {
    if (typeof claim?.[name] === "boolean") facts[name] = claim[name];
  }
  const text = [
    execution?.failurePhase && "失败阶段 " + execution.failurePhase,
    facts.originalCode && "原始错误 " + facts.originalCode,
    screenshot ? "失败截图已脱敏" : "失败截图未取得 · " + evidenceReasons.get(reason),
    facts.labels?.length && "页面标记 " + facts.labels.map(x => evidenceLabels.get(x)).join("、"),
    typeof facts.targetNumberVisible === "boolean" && "目标号码可见 " + (facts.targetNumberVisible ? "是" : "否"),
    typeof facts.otherNumberVisible === "boolean" && "存在其他完整号码 " + (facts.otherNumberVisible ? "是" : "否"),
    typeof facts.recipientProfileVerified === "boolean" && "客户资料核验通过 " + (facts.recipientProfileVerified ? "是" : "否")
  ].filter(Boolean).join("\n");
  return { facts, screenshot, text };
}

// A one-shot child with stdin-only credentials and no command-line phone data.
// It neither imports the Agent entry point nor manages the shared ADB server.
export async function runWecomPreviewTask(task, { config, agentDir, signal, spawnChild = spawn, cleanupRequest, onPhysicalPending = () => {} } = {}) {
  const sending = task.payload?.mode === "send";
  if (task.type !== "wecom_customer_preview" || ![undefined, "preview", "send"].includes(task.payload?.mode) || task.payload?.previewOnly !== !sending) throw new Error("invalid_wecom_preview_task");
  if (signal?.aborted) throw signal.reason || new Error("automation_task_cancelled");
  const startedAt = performance.now();
  const physical = task.payload?.physicalCleanup === undefined ? null : createPhysicalLifecycle(task, { config,
    remainingMs: action => (action === 'host' ? 230_000 : 245_000) - (performance.now() - startedAt),
    ...(cleanupRequest ? { request: cleanupRequest } : {}) });
  if (task.payload.runtimeMain !== undefined && (task.payload.runtimeMain !== true || !physical ||
      task.payload.appSlot !== "main" || task.payload.androidUser !== 0)) throw new Error("invalid_wecom_runtime_binding");
  const payload = { taskId: task.taskId, deviceId: task.deviceId, serial: task.adbSerial,
    deviceNumber: task.payload.deviceNumber, androidUser: task.payload.androidUser,
    ...(task.payload.appSlot === undefined ? {} : { appSlot: task.payload.appSlot }),
    ...(task.payload.remarkName === undefined ? {} : { remarkName: task.payload.remarkName }),
    ...(task.payload.description === undefined ? {} : { description: task.payload.description }),
    ...(task.payload.requireRemarkPhone === true ? {requireRemarkPhone:true} : {}),
    ...(task.payload.runtimeMain === true ? {runtimeMain:true} : {}),
    ...(physical && task.payload.reusePoco === true ? { reusePoco: true } : {}),
    phoneNumber: task.payload.phoneNumber, previewOnly: !sending, mode: sending ? "send" : "preview",
    ...(sending ? { claimDirectory: path.join(agentDir, "data", "wecom-send-claims") } : {}),
    agentId: config.agentId, serverBaseUrl: config.serverBaseUrl, agentToken: config.agentToken,
    ...(physical ? { physicalCleanup: physical.binding,causalLease:task.payload.wecomCausalLease } : {}) };
  return new Promise((resolve, reject) => {
    let stdout = "", settled = false, abortReason = null, killTimer = null;
    let stderrLine = "", discardLine = false;
    let nativeClosed = false, payloadReleased = false, readiness = null;
    const decoder = new StringDecoder("utf8"), progress = [];
    const diagnostic = value => {
      const execution = wecomExecution(value?.diagnostic?.wecomExecution) || progressSummary(progress);
      return execution ? { diagnostic: { wecomExecution: execution } } : {};
    };
    let child;
    try { child = spawnChild(config.pythonCommand, [path.join(agentDir, "scripts", "wecom_platform_preview.py"), ...(physical ? ["--physical-causal-v1"] : [])], {
      cwd: agentDir, windowsHide: true, stdio: ["pipe", "pipe", "pipe"],
      env: { ...process.env, PYTHONIOENCODING: "utf-8" }
    }); } catch { reject(new Error("wecom_preview_worker_start_failed")); return; }
    let childStarted = Number.isInteger(child.pid) && child.pid > 0;
    child.once("spawn", () => { childStarted = true; });
    const finish = (error, value) => {
      if (settled) return;
      settled = true; clearTimeout(timer); if (killTimer) clearTimeout(killTimer); signal?.removeEventListener("abort", abort);
      if (error) {
        const trace = diagnostic();
        const failure = failureEvidence(null, trace.diagnostic?.wecomExecution);
        error.diagnostic = { ...trace.diagnostic, wecomFailureCapture: failure.facts, uiSnapshot: failure.text };
        reject(error);
      } else resolve(value);
    };
    const stop = reason => {
      if (settled || abortReason) return;
      abortReason = reason;
      if (nativeClosed) return;
      try { child.stdin.end(physical && !payloadReleased ? "" : "cancel\n"); } catch {}
      // Keep the serial reserved while the child releases its own resources.
      if (!settled) killTimer = setTimeout(() => {
        // A kill attempt, including false/throw/error, is not OS exit proof.
        // Keep the task/serial owned until close; never replay uncertain work.
        try { child.kill(); } catch { /* close remains the only completion. */ }
      }, 15_000);
    };
    const abort = () => stop(signal?.reason || new Error("automation_task_cancelled"));
    const timer = setTimeout(() => stop(new Error("wecom_preview_worker_timeout_no_replay")), 230_000);
    signal?.addEventListener("abort", abort, { once: true });
    child.stdout.on("data", bytes => {
      if (settled || abortReason) return;
      if (stdout.length + bytes.length > 96_000) {
        stop(new Error("wecom_preview_invalid_output"));
        return;
      }
      stdout += bytes.toString("utf8");
    });
    // Discard library output. Only exact, bounded fixed-vocabulary records are
    // retained; never include raw lines, UI, phone numbers or exception text.
    child.stderr.on("data", bytes => {
      for (const character of decoder.write(bytes)) {
        if (character === "\n") {
          if (!discardLine && physical && stderrLine.startsWith(WECOM_READY_PREFIX)) {
            if (!nativeClosed && !settled) {
              if (readiness) stop(new Error("wecom_cleanup_host_invalid"));
              else {
                try {
                  const frame = JSON.parse(stderrLine.slice(WECOM_READY_PREFIX.length));
                  readiness = physical.ready(frame, child.pid).then(() => {
                    if (nativeClosed || settled || abortReason || signal?.aborted) return;
                    payloadReleased = true; // Unknown write delivery is never replayed.
                    child.stdin.write(JSON.stringify(payload) + "\n");
                  }).catch(error => stop(new Error(/^wecom_cleanup_[a-z0-9_]{1,70}$/.test(error.message || "") ? error.message : "wecom_cleanup_host_registration_unconfirmed")));
                } catch { stop(new Error("wecom_cleanup_host_invalid")); }
              }
            }
          } else if (!discardLine && stderrLine.startsWith(WECOM_DIAGNOSTIC_PREFIX)) {
            try {
              const frame = wecomProgress(JSON.parse(stderrLine.slice(WECOM_DIAGNOSTIC_PREFIX.length)));
              const previous = progress.at(-1);
              if (frame && (!previous || (frame.step > previous.step && frame.elapsedMs >= previous.elapsedMs))) {
                progress.push(frame); if (progress.length > 24) progress.shift();
              }
            } catch { /* Untrusted dependency output is not diagnostic data. */ }
          }
          stderrLine = ""; discardLine = false;
        } else if (!discardLine) {
          stderrLine += character;
          if (stderrLine.length > (physical && stderrLine.startsWith(WECOM_READY_PREFIX) ? 4096 : 1024)) { stderrLine = ""; discardLine = true; }
        }
      }
    });
    child.stdin.on("error", () => stop(new Error("wecom_preview_input_delivery_unknown")));
    child.on("error", () => {
      if (!childStarted && !(Number.isInteger(child.pid) && child.pid > 0)) {
        finish(new Error("wecom_preview_worker_start_failed"));
      } else stop(new Error("wecom_preview_worker_outcome_unknown"));
    });
    child.on("close", async code => {
      if (settled) return;
      nativeClosed = true;
      clearTimeout(timer); if (killTimer) clearTimeout(killTimer);
      if (physical) {
        try { await physical.closed(); }
        catch (error) { try { onPhysicalPending(/^wecom_cleanup_[a-z0-9_]{1,70}$/.test(error.message || "") ? error.message : "wecom_cleanup_host_close_unconfirmed"); } catch {} }
      }
      if (abortReason) { finish(abortReason); return; }
      if (physical && !payloadReleased) { finish(new Error("wecom_cleanup_input_not_released")); return; }
      try {
        if (code !== 0) throw new Error();
        const value = JSON.parse(stdout.trim());
        if (!(sending ? ["send_attempted", "blocked"] : ["ready_before_send", "blocked"]).includes(value.previewStatus)
          || (task.payload.requireRemarkPhone === true && value.previewStatus !== 'blocked' && value.remarkPhoneSet !== true)
          || (sending ? !((value.sendStatus === "unknown" && value.invitationSent === null) || (value.previewStatus === "blocked" && [undefined, "not_attempted"].includes(value.sendStatus) && value.invitationSent === false)) : value.invitationSent !== false)
          || !/^[a-z0-9_]{1,100}$/.test(value.previewCode || "")) throw new Error();
        const trace = diagnostic(value);
        const ack = task.payload.requireRemarkPhone === true
          ? confirmedWecomAck(value, { taskId: task.taskId, androidUser: payload.androidUser }) : {};
        const failed = value.previewStatus === "blocked" || (sending && ack.invitationRequestConfirmed !== true);
        const failure = failed ? failureEvidence(value, trace.diagnostic?.wecomExecution) : null;
        if (failure) trace.diagnostic = { ...trace.diagnostic, wecomFailureCapture: failure.facts };
        finish(null, { previewStatus: value.previewStatus, previewCode: value.previewCode,
          invitationSent: sending && value.sendStatus === "unknown" ? null : false, sendStatus: sending && value.sendStatus === "unknown" ? "unknown" : "not_attempted", remarkSaveStatus: ["not_attempted", "unknown", "confirmed", "not_needed"].includes(value.remarkSaveStatus) ? value.remarkSaveStatus : "unknown",
          ...(task.payload.requireRemarkPhone === true ? {remarkPhoneSet:value.remarkPhoneSet === true} : {}),
          ...ack,
          ...(value.previewCode === 'wecom_add_friend_too_frequent' && value.addFriendLimitConfirmed === true && value.addFriendLimitProof === 'wecom_system_dialog_v1'
            ? {addFriendLimitConfirmed:true,addFriendLimitProof:'wecom_system_dialog_v1'} : {}),
          ...(failure ? { uiSnapshot: failure.text } : {}),
          ...(failure?.screenshot ? { screenshot: failure.screenshot } : {}),
          executionMode: sending ? "wecom_poco_single_invitation" : "wecom_poco_preview_only", ...trace });
      } catch { finish(new Error("wecom_preview_worker_outcome_unknown")); }
    });
    try {
      if (!physical) { payloadReleased = true; child.stdin.write(JSON.stringify(payload) + "\n"); }
      else child.stdin.write(JSON.stringify(physical.bootstrapInput)+"\n");
    } catch { stop(new Error("wecom_preview_input_delivery_unknown")); }
    if (signal?.aborted) abort();
  });
}
