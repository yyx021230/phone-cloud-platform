import { isWecomCleanupPending, publicWecomCleanupState } from "./wecom-physical-cleanup.mjs";
export const isHumanLookupResume = job => job?.resumeAfterHumanVerification === true && !['page','state','device','network','automatic'].includes(job.recoveryOrigin);
import {lookupAccountOfflineEvidence,latestAccountWork} from './lookup-account-offline.mjs';

function occupancyLabel(lockType, appSlot) {
  if (lockType === "screen_control") return "实时控制";
  if (lockType === "sms_wait") return "等待短信";
  if (lockType === "xhs_qr") return `${appSlot === "app2" ? "小红书 2" : "小红书 1"} 扫码`;
  if (lockType === "xhs_data_collect") return `${appSlot === "app2" ? "小红书 2" : "小红书 1"} 数据采集`;
  if (lockType === "xhs_publish") return `${appSlot === "app2" ? "小红书 2" : "小红书 1"} 发布`;
  if (lockType === "alipay_name_lookup") return "支付宝查名字";
  if (lockType === "wecom_customer_preview") return "企微加好友";
  return "设备任务";
}

function resolveOwner(ownerUserId, viewer, users) {
  if (viewer?.role === "user" && viewer.userId === ownerUserId) return { label: "你", visible: true };
  const normalizedOwnerUserId = String(ownerUserId || "").trim();
  if (normalizedOwnerUserId.startsWith("admin:")) return { label: "管理员", visible: true };
  if (normalizedOwnerUserId === "system" || normalizedOwnerUserId.startsWith("system:")) {
    return { label: "系统任务", visible: true };
  }
  const owner = users.find((user) => user.userId === ownerUserId);
  if (!owner) return { label: "未知用户", visible: false };
  if (owner.role === "admin") return { label: "管理员", visible: true };
  return { label: owner.displayName || owner.username || "未知用户", visible: true };
}

export function buildDeviceOccupancy({ lock, viewer = null, users = [], lookupSession = null, lookupChannel = null, lookupJobs = [] } = {}) {
  if (!lock) return null;
  const appSlot = String(lock.appSlot || "");
  const owner = resolveOwner(String(lock.ownerUserId || ""), viewer, users);
  const isScreenControl = lock.lockType === "screen_control";
  const cleanup = isWecomCleanupPending(lock) ? publicWecomCleanupState(lock) : null;
  const activeWecom = Boolean(cleanup && ["awaiting_host", "awaiting_host_close"].includes(cleanup.phase)
    && lock.physicalCleanup?.binding && !lock.physicalCleanup.originalTerminalAt);
  const deviceFault = Boolean(cleanup && !activeWecom);
  const lookup = lookupSession ? buildLookupCardStatus(lookupSession, lookupChannel, lookupJobs) : null;
  const offlineCleanup = lock.lockType === "alipay_name_lookup" && lock.taskId === lookupSession?.sessionId
    && lookup?.state === "offline_cleanup";
  return {
    ...(lookup ? {lookup} : {}),
    kind: activeWecom ? "wecom_customer_preview" : String(lock.lockType || "task"),
    label: activeWecom ? "企微加好友" : cleanup?.label || (offlineCleanup ? lookup.label : occupancyLabel(lock.lockType, appSlot)),
    ...(cleanup && !activeWecom ? { cleanup, ...(deviceFault ? { deviceFault: true } : {}) } : {}),
    ownerLabel: deviceFault ? "" : owner.label,
    ownerVisible: !deviceFault && owner.visible,
    startedAt: String(lock.createdAt || ""),
    appSlot,
    taskId: isScreenControl || deviceFault ? "" : String(lock.taskId || ""),
    sessionId: isScreenControl ? String(lock.taskId || "") : ""
  };
}

// Read-only presentation evidence. Never return phone numbers, account IDs,
// result names, diagnostics or raw error messages to the inventory card.
export function buildLookupCardStatus(session, channel = null, jobs = []) {
  const value = (state, label, hint, needsHuman = false) => ({state, label, hint, needsHuman});
  const sameChannel = channel?.sessionId === session.sessionId ? channel : null;
  // This is a persisted offline fence, not a physical cleanup ACK. Keep the
  // reservation while reporting the scheduler's non-dispatching state.
  if (sameChannel?.phase === 'quarantined' && sameChannel.deviceId === session.deviceId
    && typeof sameChannel.generation === 'string' && sameChannel.generation
    && sameChannel.generation === session.managedLookupGeneration
    && (Number.isFinite(sameChannel.offlineHandoffAt) || Number.isFinite(sameChannel.roundStopDetachedAt))) {
    return value('offline_cleanup', '离线隔离 · 待清理', '已退出查名调度名额；保留旧执行记录，设备恢复后确认清理再使用');
  }
  if (session.status === 'stopping' || sameChannel?.phase === 'stopping' || sameChannel?.roundStopPreparationId) {
    return value('stopping', '查名释放中', '正在等待手机确认停止，占用确认后释放');
  }
  const latestJob = latestAccountWork(jobs, session.sessionId);
  if (lookupAccountOfflineEvidence(latestJob, session)) {
    return value('login_required', '账号掉线 · 需登录', '请到实时控制重新授权登录；后续启动时重新探测', true);
  }
  if (['ended', 'failed', 'expired'].includes(session.status)) {
    return value('checking', '查名状态待确认', '任务已结束或异常，正在核对占用状态');
  }
  if (sameChannel?.phase === 'unknown') {
    return value('checking', '查名状态待确认', '正在核对设备执行状态，请勿重复提交查询');
  }
  const pending = session.pendingJobId && jobs.find(j => j.jobId === session.pendingJobId && j.sessionId === session.sessionId);
  if (session.pendingJobId) {
    if (session.status === 'switching' || pending?.kind === 'alipay_name_switch') return value('switching', '正在切换账号', '系统自动处理，暂不需要人工');
    if (pending?.resumeAfterHumanVerification) return isHumanLookupResume(pending)
      ? value('resuming', '验证后接续中', '已检测到验证完成，正在继续原任务')
      : value('recovering', '查名自动恢复中', '正在继续读取原号码结果，不需要人工操作');
    if (session.status === 'starting' || pending?.kind === 'alipay_name_start') return value('preparing', '查名准备中', '正在启动并检查账号');
    return value('running', '查名执行中', '正在执行探测或号码查询');
  }
  const observation=sameChannel?.humanObservation;
  const freshObservation = observation && Date.now()-observation.at>=0 && Date.now()-observation.at<=30000;
  if(sameChannel?.phase==='human'&&observation){
    if(!freshObservation)return value('checking','验证检测中','上次检测已过期，正在重新确认手机状态');
    if(observation.state==='account_limited')return value('switching','检测到账户限制',observation.confirmed?'等待执行位置复核账号并记录冷却；控屏占用时等待退出':'正在复核限制页面，不会直接记错账号');
    if(observation.state==='login_required')return value('login_required','检测到登录页面','系统复核后通知并暂停本轮分配；请重新授权登录',true);
    if(observation.state==='recoverable_page')return value('recovering','验证后页面恢复中','已检测到首页或已知弹窗，复核后继续原任务');
    if(observation.state==='loading')return value('checking','页面加载中','先等待页面稳定；持续超时后只读复核，原请求保留');
    if(observation.state==='network_busy')return value('checking','支付宝网络异常','等待页面恢复；持续超时后保留原请求转异常处理');
    if(observation.state==='screen_off')return value('screen_off','手机息屏 · 待检测','亮屏后系统自动检查，不代表仍有拼图');
    if(observation.state==='search_ready')return observation.confirmed
      ? value('verified_waiting','验证完成 · 等待接续','已确认验证完成，优先等待执行位置')
      : value('checking','正常页面 · 复核中','已检测到正常页面，正在进行第二次确认');
    if(observation.state==='unknown')return value('checking','验证检测中',observation.reason==='device_busy'?'手机当前忙碌，稍后自动检查':'暂未取得可靠页面状态，系统继续检测');
  }
  const result = sameChannel?.queryId ? session.results?.find(r => r.resultId === sameChannel.queryId) : session.results?.find(r => r.status !== 'queued');
  const human = session.startupHumanVerification?.status === 'needs_human_verification' ? session.startupHumanVerification : result;
  if (session.status === 'needs_human_verification' || human?.status === 'needs_human_verification') {
    const detectionAt=Date.parse(human?.updatedAt || human?.createdAt || '');
    if(sameChannel?.phase==='human'&&!(freshObservation&&observation.state==='present')&&!(Number.isFinite(detectionAt)&&Date.now()-detectionAt>=0&&Date.now()-detectionAt<=30000))
      return value('checking','验证检测中','历史人工状态待复核，请等待当前页面检测');
    const puzzle = human?.limitReason === 'jigsaw_verification';
    return value('human_required', puzzle ? '等待人工拼图' : '等待人工验证', '请到实时控制完成验证，完成后系统自动接续', true);
  }
  if (session.requiresAccountSwitch || sameChannel?.phase === 'switching') return value('switching', '触限处理中', '系统切换账号或等待冷却，暂不需要人工');
  if (sameChannel?.phase === 'recovery' && sameChannel.aiVision?.status === 'reading') return value('recovering', 'AI识别中', '正在核对原查询截图，其他手机继续处理');
  if (sameChannel?.phase === 'recovery' && sameChannel.pageCompatibilityRequired) return value('recovering', '页面待兼容', '原查询已保留，需要补充页面识别规则；其他手机继续处理');
  if (sameChannel?.phase === 'recovery' || human?.status === 'needs_recovery') return value('recovering', '查名异常恢复中', '系统正在恢复或转交原查询');
  if (sameChannel?.phase === 'idle' || session.status === 'ready') return value('idle', '查名待命', '等待分配号码；空闲到期后重新探测');
  return value('preparing', '查名准备中', '正在检查当前任务状态');
}
