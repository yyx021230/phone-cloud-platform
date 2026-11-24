import { createLocalReply, replyLabels } from "./local-reply-ui.js?v=chat-window-20261111.6";

const path = "/api/v1/user/automation/local-wecom-chat";
const template = `
  <header class="wc-topbar"><div><span class="wc-eyebrow">企业微信</span><h2>消息中台</h2></div>
    <div class="wc-window-actions"><span id="localChatDeviceLabel" class="wc-device">请选择手机</span>
      <button id="localChatExpand" type="button" class="wc-secondary" aria-expanded="false">展开聊天</button></div></header>
  <div class="wc-workspace">
    <aside class="wc-directory" aria-label="近期会话">
      <div class="wc-directory-head"><strong>聊天 <span id="localChatCount"></span></strong><span class="wc-live" id="localChatConnection">连接中</span></div>
      <label class="wc-search"><span aria-hidden="true">⌕</span><input id="localChatSearch" type="search" placeholder="搜索名称或备注 ID" aria-label="搜索会话" autocomplete="off"></label>
      <p id="localChatBootstrap" class="wc-bootstrap" role="status"></p>
      <div id="localChatConversation" class="wc-roster"></div>
    </aside>
    <section class="wc-conversation" aria-labelledby="localChatHistoryHeading">
      <header class="wc-chat-head"><div><h3 id="localChatHistoryHeading">选择一个聊天</h3><p id="localChatSubtitle">消息自动同步到这里</p></div>
        <button id="localChatSync" class="wc-secondary" type="button" disabled title="后台核对该会话的新消息">刷新记录</button></header>
      <div class="wc-notice" id="localChatStatus" role="status" aria-live="polite"></div>
      <div id="localChatScroller" class="wc-scroller" tabindex="0" aria-label="聊天历史，可上下滚动"><button id="localChatOlder" type="button" class="wc-older" hidden>上翻自动加载更早消息，也可点击加载</button>
        <div id="localChatMessages" class="wc-messages" role="log" aria-label="聊天记录"></div>
        <div id="localChatPending" class="wc-pending" hidden></div>
      </div>
      <button id="localChatNewMessages" class="wc-new-messages" type="button" hidden>有新消息 ↓</button>
      <form id="localChatReply" class="wc-composer">
        <label class="wc-sr-only" for="localChatReplyText">发送消息</label>
        <div class="wc-compose-entry"><textarea id="localChatReplyText" rows="1" maxlength="200" placeholder="输入消息…" autocomplete="off" disabled></textarea>
          <button id="localChatReplySend" class="wc-send" type="submit" disabled>发送 <span aria-hidden="true">↗</span></button></div>
        <div class="wc-compose-tools"><p id="localChatReplyStatus" role="status" aria-live="polite">请选择一个会话。</p>
          <div><span id="localChatHistoryCount"></span><button id="localChatReplyCheck" type="button" class="wc-text-button">查询结果</button>
            <button id="localChatReplyRetry" type="button" class="wc-text-button" hidden>重试原请求</button>
            <span id="localChatReplyCount">0/100</span></div></div>
      </form>
    </section>
  </div>`;

export function messageText(row) {
  if (row.content) return row.content;
  if (row.msg_type === "voice") return `语音 ${row.duration_seconds || ""}″${row.transcript ? "\n" + row.transcript : "（未获取音频）"}`;
  if (row.display_texts?.length) return row.display_texts.join("\n");
  return row.msg_type === "mini_program" ? "小程序卡片" : row.msg_type === "attachment" ? "附件（未获取原文件）" : "系统记录";
}
function timeLabel(at) {
  if (!Number.isFinite(at)) return "";
  const date = new Date(at * 1000);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
}
function node(tag, className, text) {
  const element = document.createElement(tag); element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

export function createLocalWecomChat(context) {
  const root = document.getElementById("localWecomChat");
  root.innerHTML = template; root.classList.add("wc-chat-window");
  const $ = id => document.getElementById(id);
  const rosterNode = $("localChatConversation"), messages = $("localChatMessages"), scroller = $("localChatScroller");
  let session, viewerId, deviceId, active = false, selected = "", roster = [], ready = false;
  let generation = 0, loading = false, abort, hasOlder = false, refreshPending = false, forceBottom = true;
  let rosterSignature = "", messageSignature = "", lastSuccess = 0;
  let lastReplyContext;
  const records = new Map();
  const reply = createLocalReply({ changed: showPending, confirmed: () => { void load(); } });

  function fitViewport() {
    if (root.classList.contains("wc-expanded")) return;
    const viewHeight = globalThis.visualViewport?.height || globalThis.innerHeight || 900;
    // The surrounding device details may be long. Scroll to the chat instead of
    // shrinking its message area to whatever space remains below those details.
    const height = Math.max(420, Math.min(960, viewHeight - 40));
    root.style.setProperty("--wc-window-height", height + "px");
  }
  function expand(value) {
    root.classList.toggle("wc-expanded", value);
    $("localChatExpand").textContent = value ? "收起聊天" : "展开聊天";
    $("localChatExpand").setAttribute("aria-expanded", String(value));
    if (value) root.setAttribute("aria-label", "展开的企微聊天窗口");
    else { root.removeAttribute("aria-label"); fitViewport(); }
  }

  function showPending(job) {
    const pending = $("localChatPending");
    pending.hidden = !job || !["acceptance_unknown", "queued", "preparing", "send_claimed", "unknown"].includes(job.status);
    if (!pending.hidden) {
      pending.replaceChildren(node("small", "", replyLabels[job.status]), node("p", "", job.text));
      if (job.status === "acceptance_unknown") {
        pending.append(node("p", "wc-pending-note", job.note || "尚未取得受理回执。查询结果不会再次提交消息。"));
        const retry = node("button", "wc-secondary", "重试原请求"); retry.type = "button";
        retry.addEventListener("click", () => { void reply.retryOriginal(); });
        pending.append(retry);
      }
    }
  }
  function bottom() { scroller.scrollTop = scroller.scrollHeight; $("localChatNewMessages").hidden = true; }
  function showMessages(view) {
    const rows = [...records.values()].sort((a, b) => a.occurrence - b.occurrence);
    const signature = rows.map(row => row.event_id).join("|");
    if (signature === messageSignature && messages.childElementCount) return;
    const previousHeight = view?.height ?? scroller.scrollHeight, previousTop = view?.top ?? scroller.scrollTop;
    const nearBottom = previousHeight - previousTop - scroller.clientHeight < 100;
    const addingOlder = rows[0]?.occurrence < Number(messages.firstElementChild?.dataset.occurrence || Infinity);
    messageSignature = signature;
    const elements = rows.map(row => {
      const system = row.direction === "system", mine = row.direction === "outbound";
      const article = node("article", "wc-message " + (system ? "wc-system" : mine ? "wc-mine" : "wc-theirs"));
      article.dataset.occurrence = row.occurrence; article.dataset.eventId = row.event_id;
      if (!system) article.append(node("span", "wc-avatar", mine ? "我" : Array.from(roster.find(r => r.id === selected)?.name || "聊").slice(0, 1).join("")));
      const body = node("div", "wc-message-body");
      body.append(node("div", "wc-bubble" + (row.msg_type !== "text" ? " wc-media" : ""), messageText(row)));
      const meta = node("small", "wc-message-meta", `${row.history_mode === "backfill" ? "历史记录 · " : ""}记录于 ${timeLabel(row.observed_at)}`);
      meta.title = "时间为平台采集时间，消息顺序按发生序号排列";
      body.append(meta); article.append(body); return article;
    });
    messages.replaceChildren(...(elements.length ? elements : [node("div", "wc-empty", selected ? "还没有可展示的消息" : "从左侧选择一个聊天\n查看消息，或直接回复客户")]));
    if (forceBottom || nearBottom && !addingOlder) { bottom(); forceBottom = false; }
    else if (addingOlder && previousHeight) scroller.scrollTop = previousTop + scroller.scrollHeight - previousHeight;
    else $("localChatNewMessages").hidden = false;
  }
  function showRoster() {
    const search = $("localChatSearch").value.trim().toLocaleLowerCase();
    const signature = JSON.stringify([roster, selected, search]);
    if (signature === rosterSignature) return;
    rosterSignature = signature;
    const rows = roster.filter(row => row.name.toLocaleLowerCase().includes(search));
    rosterNode.replaceChildren(...rows.map(row => {
      const button = node("button", "wc-contact"); button.type = "button";
      button.dataset.conversationId = row.id; button.setAttribute("aria-pressed", String(row.id === selected));
      button.append(node("span", "wc-avatar", Array.from(row.name).slice(0, 1).join("")));
      const text = node("span", "wc-contact-text"), heading = node("span", "wc-contact-heading");
      heading.append(node("strong", "", row.name), node("time", "", timeLabel(row.last?.observed_at)));
      text.append(heading, node("small", "", !row.ready ? row.error ? "同步待核对" : "正在同步历史…" : row.last ? messageText(row.last).replaceAll("\n", " ") : "暂无消息"));
      button.append(text); return button;
    }));
    if (!rows.length) rosterNode.append(node("div", "wc-empty", search ? "没有匹配的会话" : "正在加载近期会话…"));
    $("localChatCount").textContent = roster.length ? String(roster.length) : "";
  }
  function controls(data) {
    const row = roster.find(item => item.id === selected);
    ready = Boolean(row?.ready);
    $("localChatHistoryHeading").textContent = row?.name || "选择一个聊天";
    $("localChatSubtitle").textContent = row ? (data.replyEnabled ? "聊天会话 · 消息自动同步" : "会话记录 · 自动同步") : "消息自动同步到这里";
    $("localChatSync").disabled = !active || !ready || refreshPending;
    $("localChatSync").textContent = refreshPending ? "后台刷新中…" : "刷新记录";
    $("localChatOlder").hidden = !hasOlder;
    $("localChatHistoryCount").textContent = records.size ? `已显示 ${records.size} 条记录${hasOlder ? " · 上翻加载历史" : ""}` : "";
    lastReplyContext = selected && session && viewerId ? { token: session, viewerId, selected,
      enabled: Boolean(data.replyEnabled && ready),
      reason: !ready ? "该会话正在同步历史，就绪后可回复。" : data.replyReason || "会话尚未就绪，或当前无法发送。" } : undefined;
    reply.render(lastReplyContext);
  }
  async function api(method = "GET", before) {
    const params = new URLSearchParams({ device: deviceId });
    if (selected) params.set("conversation", selected);
    if (before) params.set("before_occurrence", before);
    const response = await fetch(path + "?" + params, { method, cache: "no-store",
      signal: AbortSignal.any([abort.signal, AbortSignal.timeout(14000)]),
      headers: { Authorization: "Bearer " + session, "Content-Type": "application/json" },
      ...(method === "POST" ? { body: "{}" } : {}),
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || "连接暂不可用"), { status: response.status });
    return data;
  }
  async function load(before) {
    if (!active || !session || loading) return;
    const version = generation; loading = true; abort = new AbortController();
    try {
      const data = await api("GET", before);
      if (version !== generation || !active) return;
      const view = { height: scroller.scrollHeight, top: scroller.scrollTop };
      if (selected !== data.selected) { selected = data.selected || ""; records.clear(); messageSignature = ""; forceBottom = true; }
      roster = data.conversations || [];
      for (const row of data.initial || []) records.set(row.event_id, row);
      const earliest = Math.min(...[...records.values()].map(row => row.occurrence));
      hasOlder = Number.isFinite(earliest) && earliest > 1;
      refreshPending = data.refresh?.status === "pending";
      $("localChatDeviceLabel").textContent = data.deviceNumber + " 号手机";
      $("localChatBootstrap").textContent = data.bootstrap?.inventoryComplete
        ? `已同步 ${data.bootstrap.ready}/${data.bootstrap.total} 个会话` : "正在核对近期会话…";
      $("localChatConnection").textContent = "自动接收"; $("localChatConnection").dataset.online = "true";
      lastSuccess = Date.now();
      $("localChatStatus").textContent = data.refresh?.status === "failed" ? "刷新未完成：" + data.refresh.error
        : refreshPending ? "已有记录已返回，正在后台核对手机。" : "";
      showRoster(); controls(data); showMessages(view);
    } catch (error) {
      if (version !== generation || !active || error.name === "AbortError") return;
      $("localChatConnection").textContent = "连接待恢复"; $("localChatConnection").dataset.online = "false";
      if ([401, 403].includes(error.status)) {
        roster = []; selected = ""; records.clear(); rosterSignature = ""; messageSignature = "";
        lastReplyContext = undefined; showRoster(); showMessages();
      }
      $("localChatStatus").textContent = error.message + (lastSuccess ? "，保留已有记录，稍后自动重连。" : "");
      reply.render(lastReplyContext && ![401, 403].includes(error.status)
        ? { ...lastReplyContext, enabled: false, reason: "连接暂时中断，草稿已保留，正在重连。" } : undefined);
    } finally { if (version === generation) { loading = false; $("localChatOlder").disabled = false; } }
  }
  function reset() {
    generation++; abort?.abort(); loading = false;
    selected = ""; roster = []; rosterSignature = ""; messageSignature = ""; ready = false;
    records.clear(); hasOlder = false; refreshPending = false; forceBottom = true; lastSuccess = 0;
    lastReplyContext = undefined;
    reply.render(undefined); showRoster(); showMessages();
    $("localChatHistoryHeading").textContent = "选择一个聊天";
    $("localChatSubtitle").textContent = "消息自动同步到这里";
    $("localChatDeviceLabel").textContent = "正在加载所选手机";
    $("localChatSync").disabled = true; $("localChatOlder").hidden = true;
    $("localChatHistoryCount").textContent = "";
  }
  rosterNode.addEventListener("click", event => {
    const item = event.target.closest("button[data-conversation-id]");
    if (!item || item.dataset.conversationId === selected) return;
    generation++; abort?.abort(); loading = false; selected = item.dataset.conversationId;
    records.clear(); messageSignature = ""; hasOlder = false; forceBottom = true; refreshPending = false;
    lastReplyContext = undefined; ready = false;
    $("localChatHistoryHeading").textContent = roster.find(row => row.id === selected)?.name || "选择一个聊天";
    $("localChatSubtitle").textContent = "正在读取会话…";
    $("localChatSync").disabled = true; $("localChatOlder").hidden = true;
    $("localChatHistoryCount").textContent = "";
    reply.render(undefined); showRoster(); showMessages(); $("localChatStatus").textContent = "正在读取会话…";
    void load();
  });
  $("localChatSearch").addEventListener("input", showRoster);
  $("localChatExpand").addEventListener("click", () => expand(!root.classList.contains("wc-expanded")));
  root.addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.isComposing && root.classList.contains("wc-expanded")) {
      event.preventDefault(); expand(false); $("localChatExpand").focus();
    }
  });
  globalThis.addEventListener?.("resize", fitViewport);
  $("localChatNewMessages").addEventListener("click", bottom);
  function loadOlder() {
    const earliest = Math.min(...[...records.values()].map(row => row.occurrence));
    if (hasOlder && !loading) { $("localChatOlder").disabled = true; void load(earliest); }
  }
  $("localChatOlder").addEventListener("click", loadOlder);
  scroller.addEventListener("scroll", () => {
    if (active && scroller.scrollTop <= 48) loadOlder();
    if (scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60) $("localChatNewMessages").hidden = true;
  });
  $("localChatSync").addEventListener("click", async () => {
    if (!active || !session || !selected || refreshPending || !ready) return;
    const version = generation; abort = new AbortController(); refreshPending = true;
    $("localChatSync").disabled = true; $("localChatStatus").textContent = "正在后台核对新消息…";
    try { await api("POST"); } catch (error) { if (version === generation) $("localChatStatus").textContent = error.message; }
    finally { if (version === generation) { refreshPending = false; void load(); } }
  });
  setInterval(() => { void load(); }, 1500);
  return {
    render() {
      const current = context(), next = current.allowed ? current.token : undefined;
      const switched = session !== next || deviceId !== current.deviceId || viewerId !== current.viewerId;
      const becameActive = current.active && !active;
      if (!current.active && active) { generation++; abort?.abort(); loading = false; }
      if (switched) reset();
      session = next; deviceId = current.deviceId; viewerId = current.viewerId; active = current.active;
      if (!active) { abort?.abort(); reply.render(undefined); loading = false; expand(false); return; }
      if (!session || !deviceId) { $("localChatStatus").textContent = "请先登录并选择一台企微手机。"; reply.render(undefined); return; }
      if (switched || becameActive) {
        fitViewport();
        const schedule = globalThis.requestAnimationFrame || queueMicrotask;
        schedule(() => { root.scrollIntoView?.({ block: "start" }); fitViewport(); });
        void load();
      }
    },
  };
}
