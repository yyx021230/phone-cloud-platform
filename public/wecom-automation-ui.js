const ROOT = "/api/v1/user/automation";
const ACTIVE = new Set(["queued", "running", "stalled"]);
export const wecomSlotLabel = slot => slot === "clone" ? "分身" : "主应用";
export const wecomStatusLabel = task => task.result?.sendStatus === "unknown" ? "发送已尝试或状态待核对，请勿重发" : task.result?.status === "blocked" ? "已停止，请核对原因" : task.status === "succeeded" ? (task.result?.status === "ready_before_send" ? "已到发送前，未发送邀请" : "执行已结束，请核对结果") : ({ queued: "等待设备领取", running: "正在执行", stalled: "状态待核对", failed: "已停止", expired: "已超时" })[task.status] || task.status;
export const wecomErrorLabel = task => {
  const info = task.result?.errorInfo;
  return info ? `${info.phaseLabel ? info.phaseLabel + '：' : ''}${info.message}。${info.action}${task.result.code ? '（' + task.result.code + '）' : ''}` : task.result?.code || '';
};
const localRejection = message => Object.assign(new Error(message), { definiteResponse: true });

export function mountWecomBindings({ scope, context, request, onSaved }) {
  const panel = scope.querySelector("#wecomBindingsPanel");
  const form = scope.querySelector("#wecomBindingsForm");
  const status = scope.querySelector("#wecomBindingsStatus");
  const listeners = new AbortController();
  const { deviceNumber, wecomPhone, wecomName } = form.elements;
  const path = "/api/v1/wecom/device-bindings";
  let activeToken = "", configuration, busy = false, generation = 0;
  const buttons = form.querySelectorAll("button");
  const controls = () => buttons.forEach(button => { button.disabled = busy || !configuration; });
  const selected = () => configuration?.bindings.find(row => row.deviceNumber === deviceNumber.value);
  const legacyPaused = () => configuration?.disabledLegacy?.includes(deviceNumber.value);
  function showBinding() {
    const row = selected();
    wecomPhone.value = row?.wecomPhone || ""; wecomName.value = row?.wecomName || "";
    status.textContent = row ? (row.enabled ? "已启用接单" : "已停用接单")
      : legacyPaused() ? "原名单已停用。留空账号信息可恢复原配置。" : "";
  }
  function sync(ctx) {
    const token = ctx.role === "admin" ? ctx.token || "" : "";
    if (activeToken === token) return;
    activeToken = token; generation++; busy = false; configuration = undefined;
    if (panel.open) panel.close();
    form.reset(); status.textContent = ""; controls();
  }
  async function load({ fill = true } = {}) {
    const ctx = context(); sync(ctx);
    if (!activeToken || busy) return;
    const turn = generation;
    busy = true; controls();
    try {
      const data = await request(ctx, path);
      if (turn !== generation) return;
      if (!Array.isArray(data.bindings) || typeof data.revision !== "string") throw new Error("invalid_wecom_bindings");
      configuration = data;
      if (fill) showBinding();
    } catch {
      if (turn === generation) { configuration = undefined; status.textContent = "读取失败，请关闭后重新打开。"; }
    } finally { if (turn === generation) { busy = false; controls(); } }
  }
  deviceNumber.addEventListener("change", showBinding, { signal: listeners.signal });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const ctx = context(); sync(ctx);
    if (!activeToken || busy || !configuration) return;
    const number = deviceNumber.value.trim(), enabled = event.submitter?.value !== "pause";
    if (!/^[1-9][0-9]{0,2}$/.test(number)) { status.textContent = "请输入有效的手机编号。"; return; }
    const input = { revision: configuration.revision, enabled };
    const phone = wecomPhone.value.trim(), name = wecomName.value.trim();
    if (enabled && (!legacyPaused() || phone || name)) {
      input.wecomPhone = phone; input.wecomName = name;
      if (!/^1[3-9][0-9]{9}$/.test(input.wecomPhone) || !input.wecomName) {
        status.textContent = "请输入企微登录手机号和昵称。"; return;
      }
    }
    const turn = generation;
    busy = true; controls();
    try {
      const updated = await request(ctx, path + "/" + number, input, "PUT");
      if (turn !== generation) return;
      configuration = updated;
      status.textContent = enabled ? "已保存，后续派单按当前配置。" : "已停用接单，在途任务继续收尾。";
      void onSaved();
    } catch (error) {
      if (turn !== generation) return;
      if (!error.definiteResponse || error.message === "wecom_configuration_changed") {
        busy = false;
        await load({ fill: false });
        if (turn !== generation) return;
        if (configuration) status.textContent = "已重新读取配置，请核对后再保存。";
      } else status.textContent = ({
        wecom_device_busy: "这台手机还有企微任务，请等任务结束后再更换绑定。",
        wecom_device_mapping_unconfirmed: "设备编号没有唯一匹配，请先核对库存。",
        wecom_device_binding_conflict: "这个手机号或设备已绑定。",
        wecom_legacy_binding_conflict: "此设备的原应用槽位无法用主号配置覆盖。"
      })[error.message] || "保存失败，请核对配置。";
    } finally { if (turn === generation) { busy = false; controls(); } }
  }, { signal: listeners.signal });
  return {
    open(number = "") {
      sync(context());
      if (!activeToken || busy || panel.open) return;
      form.reset();
      deviceNumber.value = number;
      showBinding();
      panel.showModal();
      void load();
    },
    dispose() { listeners.abort(); sync({}); },
  };
}

// One pending submission per physical phone, across both slots. Storage contains
// request identities only, never the customer's phone or authentication token.
export function createWecomPanelModel({ request, storage } = {}) {
  let identity = "", credential = "", generation = 0, pending = {}, devices = [], tasks = [], loaded = false, loading = null;
  const persist = () => { storage?.setItem(`wecomPreviewPending:${identity}`, JSON.stringify(pending)); };
  const session = ctx => {
    const next = ctx?.role === "admin" && ctx.userId && ctx.token ? `${ctx.userId}` : "";
    if (identity === next && credential === (ctx?.token || "")) return;
    identity = next; credential = ctx?.token || ""; generation++; devices = []; tasks = []; loaded = false; loading = null; pending = {};
    if (identity) {
      try {
        const saved = JSON.parse(storage?.getItem(`wecomPreviewPending:${identity}`) || "{}");
        for (const [deviceId, value] of Object.entries(saved)) {
          if (deviceId.startsWith("adb:") && /^[A-Za-z0-9_-]{8,100}$/.test(value?.requestId) && ["main", "clone"].includes(value.appSlot)) pending[deviceId] = { requestId: value.requestId, appSlot: value.appSlot, mode: value.mode === "send" ? "send" : "preview" };
        }
      } catch { /* Invalid storage never grants a device or application slot. */ }
    }
  };
  const snapshot = () => ({ devices, tasks, pending: { ...pending }, loaded });
  const refresh = async ctx => {
    session(ctx); if (!identity) return;
    if (loading) return loading;
    const current = generation;
    const work = (async () => {
      try {
        const [inventory, history] = await Promise.all([request(ctx, "/wecom-preview-devices"), request(ctx, "/wecom-preview-tasks")]);
        if (current !== generation) return;
        if (!Array.isArray(inventory.devices) || !Array.isArray(history.tasks)) throw new Error("invalid_wecom_response");
        devices = inventory.devices; tasks = history.tasks; loaded = true;
        for (const [deviceId, value] of Object.entries(pending)) {
          const task = tasks.find(t => t.requestId === value.requestId && t.deviceId === deviceId && t.appSlot === value.appSlot);
          if (task && !ACTIVE.has(task.status)) delete pending[deviceId];
        }
        persist();
      } catch (error) { if (current === generation) loaded = false; throw error; }
    })();
    loading = work;
    try { await work; } finally { if (loading === work) loading = null; }
  };
  const submit = async (ctx, input) => {
    session(ctx);
    const device = devices.find(d => d.deviceId === input.deviceId);
    if (!identity || !loaded || !device?.available || !device.appSlots?.some(s => s.appSlot === input.appSlot)) throw localRejection("请刷新并选择已配置的空闲应用");
    if (pending[input.deviceId] || tasks.some(t => t.deviceId === input.deviceId && ACTIVE.has(t.status))) throw localRejection("请先核对这台手机的原任务，不能重复提交");
    if (!/^1[3-9]\d{9}$/.test(input.phoneNumber)) throw localRejection("请输入11位客户手机号");
    const current = generation;
    pending[input.deviceId] = { requestId: input.requestId, appSlot: input.appSlot, mode: input.mode === "send" ? "send" : "preview" };
    // If the recovery identity cannot be saved, do not POST.
    try { persist(); } catch { delete pending[input.deviceId]; throw localRejection("无法保存请求编号，本次未提交，请检查浏览器存储"); }
    try {
      const result = await request(ctx, "/wecom-preview-tasks", input);
      if (current !== generation) return;
      tasks = [result.task, ...tasks.filter(t => t.jobId !== result.task.jobId)];
      return result.task;
    } catch (error) {
      if (current !== generation) return;
      if (error.definiteResponse) { delete pending[input.deviceId]; persist(); }
      throw error;
    }
  };
  return { session, snapshot, refresh, submit };
}

export function createWecomAutomationPanel({ context, document: doc = document, fetchImpl = fetch, storage = sessionStorage } = {}) {
  const form = doc.getElementById("userWecomForm");
  if (!form) return { render() {}, refresh: async () => {} };
  const slot = doc.getElementById("userWecomSlot"), phone = doc.getElementById("userWecomPhone");
  const mode = doc.getElementById("userWecomMode");
  const remarkName = doc.getElementById("userWecomRemarkName"), description = doc.getElementById("userWecomDescription");
  const button = doc.getElementById("userWecomSubmit"), hint = doc.getElementById("userWecomHint"), history = doc.getElementById("userWecomTasks");
  const selectedSlots = new Map();
  let message = "", displayedSession = "", displayedDevice = "";
  const request = async (ctx, url, input, method = input ? "POST" : "GET") => {
    const response = await fetchImpl(url, { method, credentials: "same-origin", redirect: "error",
      headers: { Authorization: `Bearer ${ctx.token}`, "Content-Type": "application/json" },
      ...(input ? { body: JSON.stringify(input) } : {}), signal: AbortSignal.timeout(15000) });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(({invalid_wecom_remarkName:"备注名最多20字，不能包含换行或控制字符",invalid_wecom_description:"描述最多120字，不能包含控制字符",wecom_invitation_already_claimed_no_retry:"此账户已尝试邀请这个客户，请核对原任务，不要重复发送"})[data.error] || data.error || "请求失败"), { definiteResponse: response.status < 500 });
    return data;
  };
  const model = createWecomPanelModel({ storage, request: (ctx, route, input) => request(ctx, ROOT + route, input) });
  function text(tag, value) { const node = doc.createElement(tag); node.textContent = value; return node; }
  function render() {
    const ctx = context(); model.session(ctx);
    const manage = doc.getElementById("userWecomManage");
    if (manage) manage.hidden = ctx.role !== "admin";
    const identity = ctx.userId && ctx.token ? ctx.userId : "";
    if (displayedSession !== identity) { displayedSession = identity; message = ""; phone.value = ""; remarkName.value = ""; description.value = ""; selectedSlots.clear(); }
    if (displayedDevice !== ctx.deviceId) { displayedDevice = ctx.deviceId; phone.value = ""; remarkName.value = ""; description.value = ""; message = ""; }
    const state = model.snapshot(), device = state.devices.find(d => d.deviceId === ctx.deviceId);
    const options = device?.appSlots || [];
    const pending = state.pending[ctx.deviceId];
    const activeTask = state.tasks.find(t => t.deviceId === ctx.deviceId && ACTIVE.has(t.status));
    const selected = pending?.appSlot || activeTask?.appSlot || selectedSlots.get(ctx.deviceId) || device?.appSlot;
    slot.replaceChildren();
    for (const target of options) { const option = text("option", wecomSlotLabel(target.appSlot)); option.value = target.appSlot; slot.append(option); }
    if (!options.length) { const option = text("option", state.loaded ? "此手机未配置企微应用" : "请刷新读取企微应用"); option.value = ""; slot.append(option); }
    if (options.some(o => o.appSlot === selected)) slot.value = selected;
    const original = pending && state.tasks.find(t => t.requestId === pending.requestId && t.deviceId === ctx.deviceId);
    const active = Boolean(activeTask);
    button.disabled = ctx.role !== "admin" || !state.loaded || !device?.available || !slot.value || Boolean(pending || active);
    slot.disabled = Boolean(pending || active) || !options.length;
    if (pending || activeTask) mode.value = (pending || activeTask).mode || "preview";
    mode.disabled = Boolean(pending || active) || ctx.role !== "admin";
    button.querySelector("span").textContent = mode.value === "send" ? "填写备注并发送邀请一次" : "运行至发送前";
    phone.disabled = Boolean(pending || active) || ctx.role !== "admin";
    remarkName.disabled = phone.disabled; description.disabled = phone.disabled;
    hint.textContent = ctx.role !== "admin" ? "仅管理员可运行企微任务。" : pending ? (original ? `原任务：${wecomStatusLabel(original)}。同一台手机请等待当前任务结束。` : "提交结果暂未确认，正在查找原请求，请勿重新提交。") : !state.loaded ? (message || "请刷新读取企微应用和任务状态。") : !device ? "这台手机未启用企微接单。" : message || (!device.available ? "手机暂不可用，请检查在线、占用和执行器状态。" : (mode.value === "send" ? "发送模式：按表单更新备注名，保存回读后发送一次；结果不明不会重发。" : "只搜索并核对备注，停在发送邀请前。"));
    history.replaceChildren();
    const tasks = state.tasks.filter(t => t.deviceId === ctx.deviceId);
    for (const task of tasks) {
      const row = doc.createElement("article"); row.className = "scan-task-card";
      row.append(text("strong", `${wecomSlotLabel(task.appSlot)} · ${wecomStatusLabel(task)}`), text("p", wecomErrorLabel(task) || "等待执行"), text("small", `${task.requestId} · ${task.jobId}`)); history.append(row);
    }
    if (!tasks.length) history.append(text("p", "暂无企微任务记录。"));
  }
  async function refresh() { const ctx = context(); if (ctx.role !== "admin") { render(); return; } try { await model.refresh(ctx); } catch { message = "企微状态读取失败，请刷新后再运行。"; } render(); }
  mode.addEventListener("change", render);
  slot.addEventListener("change", () => { selectedSlots.set(context().deviceId, slot.value); });
  form.addEventListener("submit", async event => {
    event.preventDefault(); const ctx = context();
    const input = { deviceId: ctx.deviceId, mode: mode.value, appSlot: slot.value, phoneNumber: phone.value, remarkName: remarkName.value, description: description.value, requestId: crypto.randomUUID() };
    const work = model.submit(ctx, input); render();
    try { const task = await work; if (task) { phone.value = ""; remarkName.value = ""; description.value = ""; message = ""; } }
    catch (error) { message = error.definiteResponse ? error.message : "提交未确认，请刷新查询原请求，不要重复提交。"; }
    render(); await refresh();
  });
  doc.getElementById("userWecomRefresh")?.addEventListener("click", refresh);
  return { render, refresh };
}
