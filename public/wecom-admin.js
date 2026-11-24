import { mountWecomBindings, wecomSlotLabel } from "./wecom-automation-ui.js?v=20261124-wecom-legacy-retirement";

const taskStates = {
  queued: "排队中", running: "执行中", sent: "邀请已发送", already_contact: "已是好友",
  previewed: "预览完成", needs_review: "待核对", failed: "失败", expired: "超时", cancelled: "已取消",
};
const reasons = {
  device_number_conflict: "编号重复，请核对库存", wecom_not_configured: "未纳入企微白名单",
  device_not_listed: "设备未上架", adb_offline: "手机离线", agent_offline: "Windows Agent 离线",
  wecom_worker_exit_unconfirmed: "上一任务正在核对退出状态", wecom_poco_unavailable: "Poco 读取组件未就绪",
  wecom_runtime_binding_agent_required: "执行器待更新", wecom_cleanup_pending: "设备正在收尾",
  device_busy: "有其他任务占用",
};
const phases = {
  configuration: "读取任务配置", adb_identity: "核对 ADB 身份", device_preflight: "检查设备与应用",
  screen_prepare: "准备屏幕", poco_launch: "启动 Poco", poco_health: "检查 Poco 就绪", wecom_launch: "启动企微",
  rpc_setup: "连接读取组件", startup_guards: "检查启动页面", foreground_wait: "等待企微进入前台",
  selector_observe: "核对应用选择", selector_click: "选择企微应用", home_navigation: "进入企微首页",
  recipient_search: "搜索和核验客户", remark_edit: "填写客户备注", remark_save: "保存并核验备注",
  send_claim: "登记单次发送", invitation_send: "发送并核验邀请", cleanup: "任务收尾", complete: "任务完成",
};
const mark = { begin: "开始", end: "结束", error: "异常" };
const escape = value => String(value ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);
const clock = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dateTime = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", hourCycle: "h23", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
const timestamp = value => value && Number.isFinite(Date.parse(value)) ? dateTime.format(Date.parse(value)) : "—";
const taskTone = state => ["sent", "previewed", "already_contact"].includes(state) ? "good"
  : ["needs_review", "queued", "running"].includes(state) ? "hold" : state === "cancelled" ? "plain" : "bad";
const badge = (text, tone = "plain") => `<span class="wa-badge wa-${tone}">${escape(text)}</span>`;
const emptyRow = (size, text) => `<tr><td colspan="${size}" class="wa-empty">${escape(text)}</td></tr>`;

export function mountWecomAdmin(host, { context, fetchImpl = fetch } = {}) {
  const $ = id => host.querySelector("#" + id);
  const life = new AbortController();
  const listen = (el, event, fn) => el.addEventListener(event, fn, { signal: life.signal });
  const taskPath = "/api/v1/admin/wecom/tasks";
  const screen = $("wecomAdminDetail"), detailBody = $("wecomAdminDetailBody");
  const deviceRows = $("wecomAdminDeviceRows"), taskRows = $("wecomAdminTaskRows");
  const taskForm = $("wecomAdminTaskFilter");
  const notice = $("wecomAdminNotice");
  let view = "devices", inventory = null, registry = null;
  let history = [""], filters = new URLSearchParams(), nextCursor = null;
  let pending = null, taskRequest = 0, detailRequest = 0;

  async function request(ctx, url, input, method = "GET") {
    if (ctx.role !== "admin" || !ctx.token) throw Object.assign(new Error("仅管理员可访问"), { definiteResponse: true });
    const response = await fetchImpl(url, {
      method, credentials: "same-origin", redirect: "error", cache: "no-store",
      headers: { Authorization: "Bearer " + ctx.token, ...(input ? { "Content-Type": "application/json" } : {}) },
      ...(input ? { body: JSON.stringify(input) } : {}),
      signal: AbortSignal.any([life.signal, AbortSignal.timeout(10000)]),
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || "读取失败"), { definiteResponse: response.status < 500 });
    return data;
  }
  const binder = mountWecomBindings({ scope: host, context, request, onSaved: async () => {
    if (pending) await pending;
    await refresh();
  } });

  function showNotice(message = "") {
    notice.hidden = !message;
    notice.textContent = message;
  }

  function renderDevices() {
    if (!inventory || !registry) return;
    const bindings = new Map(registry.bindings.map(row => [row.deviceNumber, row]));
    const phones = inventory.devices.filter(row => row.deviceNumber);
    const seen = new Set(phones.map(row => row.deviceNumber));
    for (const { deviceNumber } of registry.bindings) {
      if (!seen.has(deviceNumber)) phones.push({ deviceNumber, online: false, available: false, appSlots: [], unavailableReason: "adb_offline" });
    }
    const rows = phones.map(phone => {
      const binding = bindings.get(phone.deviceNumber);
      const legacyPaused = registry.disabledLegacy?.includes(phone.deviceNumber);
      const registered = !legacyPaused && Boolean(binding || phone.wecomAllowed || phone.unavailableReason === "device_number_conflict");
      const available = !legacyPaused && phone.available === true && binding?.enabled !== false;
      return { phone, binding, legacyPaused, registered, available };
    });
    const enabled = new Set(rows.filter(row => row.registered && row.binding?.enabled !== false).map(row => row.phone.deviceNumber));
    const available = rows.filter(row => row.available).length;
    const blocked = enabled.size - available;
    const cap = inventory.capacity;
    $("wecomAdminMetrics").innerHTML = [
      ["启用设备", enabled.size, "台", "plain"], ["可接单", available, "台", "good"],
      ["执行中", cap.active, "/ " + cap.limit, "hold"], ["暂不可用", blocked, "台", "plain"],
    ].map(([label, value, unit, tone]) => `<div class="wa-metric wa-${tone}"><span>${label}</span><strong>${escape(value)}<small>${escape(unit)}</small></strong></div>`).join("");
    $("wecomAdminUpdated").textContent = "更新于 " + clock.format(new Date());
    const search = $("wecomDeviceSearch").value.trim().toLowerCase(), filter = $("wecomDeviceFilter").value;
    const visible = rows.filter(row => (filter === "all" || row.registered) &&
      (filter !== "available" || row.available) && (filter !== "busy" || row.phone.busy) &&
      (filter !== "blocked" || !row.available) && (!search || [row.phone.deviceNumber, row.binding?.wecomName, row.binding?.wecomPhone]
        .some(value => String(value || "").toLowerCase().includes(search))));
    visible.sort((a, b) => Number(a.phone.deviceNumber) - Number(b.phone.deviceNumber));
    deviceRows.innerHTML = visible.map(({ phone, binding, legacyPaused, registered, available }) => {
      const stopped = legacyPaused || binding?.enabled === false;
      const state = stopped ? badge("已停用") : available ? badge("可接单", "good") : phone.busy ? badge("占用中", "hold")
        : !phone.online ? badge("离线", "bad") : badge(registered ? "暂不可用" : "未绑定");
      const bindingName = stopped ? "已停用" : binding ? "已启用" : registered ? "原名单" : "未登记";
      const slots = phone.appSlots || [];
      const account = binding ? `<strong>${escape(binding.wecomName)}</strong><small>${escape(binding.wecomPhone)} · 主号</small>`
        : slots.length ? escape(slots.map(slot => wecomSlotLabel(slot.appSlot)).join(" / ")) : "—";
      const info = escape(phone.busyReason || (stopped ? "暂停新派单" : reasons[phone.unavailableReason] || phone.unavailableReason || "—"));
      const editable = phone.unavailableReason !== "device_number_conflict" && (binding || !slots.some(slot => slot.appSlot === "clone"));
      return `<tr><td><strong class="wa-number">${escape(phone.deviceNumber)}</strong>${phone.model ? `<small>${escape(phone.model)}</small>` : ""}</td>
        <td>${account}</td><td>${escape(bindingName)}</td><td>${state}</td><td>${info}</td><td>
        ${editable ? `<button type="button" class="wa-link" data-bind-device="${escape(phone.deviceNumber)}">${registered ? "配置" : "添加"}</button>` : "—"}</td></tr>`;
    }).join("") || emptyRow(6, "没有符合条件的设备");
    $("wecomAdminDeviceCount").textContent = `显示 ${visible.length} 台 · 企微设备 ${rows.filter(row => row.registered).length} 台`;
  }

  async function loadTasks() {
    const sequence = ++taskRequest;
    const params = new URLSearchParams(filters);
    const cursor = history.at(-1);
    if (cursor) params.set("after", cursor);
    const previous = $("wecomAdminPrevious"), next = $("wecomAdminNext");
    previous.disabled = true; next.disabled = true;
    try {
      const data = await request(context(), taskPath + "?" + params);
      if (sequence !== taskRequest || life.signal.aborted) return;
      nextCursor = data.nextCursor;
      taskRows.innerHTML = data.tasks.map(task => `<tr>
        <td>${timestamp(task.createdAt)}</td>
        <td><strong>${escape(task.leadId || task.jobId)}</strong><small>${task.leadId ? "CPS 线索" : "任务 ID"}</small></td>
        <td>${escape(task.deviceNumber || "—")}<small>${wecomSlotLabel(task.appSlot)}</small></td>
        <td>${escape(task.customerPhone || "—")}</td>
        <td>${badge(taskStates[task.state] || "待核对", taskTone(task.state))}</td>
        <td><button type="button" class="wa-link" data-wecom-task-id="${escape(task.jobId)}">详情</button></td></tr>`).join("") ||
        emptyRow(6, "没有符合条件的任务");
      $("wecomAdminTaskPage").textContent = `第 ${history.length} 页 · ${data.tasks.length} 条`;
      showNotice();
    } catch (error) {
      if (sequence !== taskRequest || life.signal.aborted) return;
      nextCursor = null;
      taskRows.innerHTML = emptyRow(6, "任务记录暂时无法读取");
      showNotice(error.message === "wecom_admin_cursor_expired" ? "历史记录已更新，请重新查询。" : "任务读取失败，请刷新重试。");
    } finally {
      if (sequence === taskRequest && !life.signal.aborted) {
        previous.disabled = history.length < 2;
        next.disabled = !nextCursor;
      }
    }
  }

  function refresh() {
    if (pending || life.signal.aborted) return pending;
    pending = (async () => {
      const ctx = context();
      try {
        [inventory, registry] = await Promise.all([
          request(ctx, "/api/v1/wecom/devices"), request(ctx, "/api/v1/wecom/device-bindings"),
        ]);
        if (life.signal.aborted) return;
        renderDevices();
        if (view === "tasks") await loadTasks();
        else showNotice();
      } catch {
        if (!life.signal.aborted) showNotice("设备状态读取失败，请刷新重试。");
      } finally { pending = null; }
    })();
    return pending;
  }

  async function openTask(jobId) {
    if (!/^[A-Za-z0-9_-]{1,100}$/.test(jobId)) return;
    const sequence = ++detailRequest;
    detailBody.textContent = "正在读取任务详情…";
    if (!screen.open) screen.showModal();
    try {
      const task = await request(context(), taskPath + "/" + jobId);
      if (!screen.open || life.signal.aborted || sequence !== detailRequest) return;
      const frames = (task.execution?.events || []).map(event => `<li><span>${escape(phases[event.phase] || event.phase)} · ${escape(mark[event.state] || event.state)}</span><time>${(event.elapsedMs / 1000).toFixed(2)} 秒</time></li>`).join("");
      const url = task.screenshot?.url || "";
      const image = /^\/api\/v1\/evidence\/[A-Za-z0-9_-]+\?/.test(url)
        ? `<figure><img src="${escape(url)}" alt="原企微任务的脱敏失败截图"><figcaption>${timestamp(task.screenshot.capturedAt)}</figcaption></figure>` : "";
      detailBody.innerHTML = `<dl class="wa-task-meta"><div><dt>任务 ID</dt><dd>${escape(task.jobId)}</dd></div>
        ${task.leadId ? `<div><dt>CPS 线索</dt><dd>${escape(task.leadId)}</dd></div>` : ""}
        <div><dt>执行设备</dt><dd>${escape(task.deviceNumber || "—")} · ${wecomSlotLabel(task.appSlot)}</dd></div>
        <div><dt>客户手机号</dt><dd>${escape(task.customerPhone || "—")}</dd></div>
        <div><dt>结果</dt><dd>${badge(taskStates[task.state] || "待核对", taskTone(task.state))}</dd></div>
        <div><dt>完成时间</dt><dd>${timestamp(task.completedAt)}</dd></div></dl>
        ${task.errorInfo && !["sent", "previewed", "already_contact"].includes(task.state) ? `<section class="wa-detail-block"><h3>异常原因</h3><p>${escape(task.errorInfo.phaseLabel || "")} ${escape(task.errorInfo.message || "")}</p><p>${escape(task.errorInfo.action || "")}</p>${task.code ? `<code>${escape(task.code)}</code>` : ""}</section>` : ""}
        <section class="wa-detail-block"><h3>执行过程</h3>${frames ? `<ol class="wa-timeline">${frames}</ol>` : "<p>暂无阶段日志。</p>"}</section>
        <section class="wa-detail-block"><h3>失败现场</h3>${task.failureSummary ? `<pre>${escape(task.failureSummary)}</pre>` : ""}${image || "<p>本任务没有保留截图。</p>"}</section>`;
      const picture = detailBody.querySelector("img");
      if (picture) listen(picture, "error", () => { picture.closest("figure").textContent = "截图暂时无法读取，请关闭后重新打开详情。"; });
    } catch {
      if (screen.open && !life.signal.aborted && sequence === detailRequest) detailBody.textContent = "任务详情读取失败，请关闭后重试。";
    }
  }

  function selectView(next) {
    view = next;
    for (const button of host.querySelectorAll("[data-wecom-view]")) button.setAttribute("aria-pressed", String(button.dataset.wecomView === next));
    for (const panel of host.querySelectorAll("[data-wecom-panel]")) panel.hidden = panel.dataset.wecomPanel !== next;
    showNotice();
    if (next === "tasks") void loadTasks();
  }
  listen(host, "click", event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.wecomView) selectView(button.dataset.wecomView);
    if (button.dataset.bindDevice) binder.open(button.dataset.bindDevice);
    if (button.dataset.wecomTaskId) void openTask(button.dataset.wecomTaskId);
    if (button.hasAttribute("data-wecom-close")) button.closest("dialog").close();
  });
  listen($("wecomAdminAdd"), "click", () => binder.open());
  listen($("wecomAdminRefresh"), "click", () => void refresh());
  listen($("wecomDeviceSearch"), "input", renderDevices);
  listen($("wecomDeviceFilter"), "change", renderDevices);
  listen(screen, "close", () => { detailRequest++; detailBody.replaceChildren(); });
  listen(taskForm, "submit", event => {
    event.preventDefault();
    filters = new URLSearchParams([...new FormData(taskForm)].filter(([, value]) => value.trim())
      .map(([name, value]) => [name, value.trim()]));
    history = [""];
    void loadTasks();
  });
  listen($("wecomAdminPrevious"), "click", () => { if (history.length > 1) { history.pop(); void loadTasks(); } });
  listen($("wecomAdminNext"), "click", () => { if (nextCursor) { history.push(nextCursor); void loadTasks(); } });

  deviceRows.innerHTML = emptyRow(6, "正在读取设备…");
  taskRows.innerHTML = emptyRow(6, "正在读取任务…");
  selectView("devices");
  void refresh();
  const timer = setInterval(() => {
    const rowFocused = host.ownerDocument.activeElement?.matches("[data-bind-device],[data-wecom-task-id]");
    if (!host.ownerDocument.hidden && !host.querySelector("dialog[open]") && history.length === 1 && !rowFocused) void refresh();
  }, 15000);
  return () => {
    life.abort(); clearInterval(timer); binder.dispose();
    if (screen.open) screen.close();
    detailBody.replaceChildren();
    deviceRows.replaceChildren(); taskRows.replaceChildren(); $("wecomAdminMetrics").replaceChildren();
    $("wecomAdminUpdated").textContent = ""; $("wecomAdminDeviceCount").textContent = ""; $("wecomAdminTaskPage").textContent = "";
    taskForm.reset(); $("wecomDeviceSearch").value = ""; $("wecomDeviceFilter").value = "registered";
    showNotice();
  };
}
