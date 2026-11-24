export const replyRoute = "/api/v1/user/automation/local-wecom-reply";
export const replyLabels = {
  queued: "等待手机空闲", preparing: "正在准备发送", send_claimed: "正在核对发送结果",
  client_confirmed: "已在企微确认发出，聊天记录正在同步。",
  failed_before_send: "发送前已停止，未点击发送。",
  acceptance_unknown: "暂未确认是否受理。可以查询结果，或用原请求重试。",
  unknown: "发送结果待核对，请在手机上确认。此会话暂停发送，避免重复。",
};
const unresolved = new Set(["queued", "preparing", "send_claimed", "unknown", "acceptance_unknown"]);
const errors = {
  chat_reply_existing_draft: "手机上已有草稿，请先核对。",
  chat_reply_binding_changed: "企微账号绑定已变化，请重新选择会话。",
  chat_reply_expired: "等待手机超时，本条未发送。",
  chat_reply_previous_unresolved: "上一条消息尚未确认，请先核对结果。",
  chat_reply_send_unconfirmed: "尚未取得发送成功的证据。",
  chat_reply_native_no_root: "手机页面暂未就绪。",
  chat_reply_transport_error: "手机连接暂时异常。",
  chat_reply_conversation_unavailable: "会话已变化或暂时不可用，请重新选择。",
  chat_non_conversation_entry: "已识别为应用入口，停止同步和发送。",
  chat_reply_activity_unsupported: "当前页面不是支持发送消息的聊天页。",
  chat_reply_recipient_unconfirmed: "尚未确认聊天对象或输入区，未发送。",
};
export function validReply(text) {
  return Boolean(text && Array.from(text).length <= 100 && !/[\p{C}\p{Zl}\p{Zp}]/u.test(text));
}

export class ReplyRequests {
  constructor({ fetcher = (...args) => globalThis.fetch(...args), storage = globalThis.sessionStorage, changed = () => {} } = {}) {
    Object.assign(this, { fetcher, storage, changed });
    this.jobs = new Map(); this.inflight = new Set(); this.context = undefined;
  }
  key(viewer) { return "wecom-chat-pending-v2:" + viewer; }
  setContext(context) {
    this.context = context;
    if (context?.viewerId && !this.jobs.has(context.viewerId)) {
      let saved = [];
      try { saved = JSON.parse(this.storage.getItem(this.key(context.viewerId)) || "[]"); } catch {}
      const jobs = new Map();
      if (Array.isArray(saved)) for (const job of saved) {
        if (job && /^[a-f0-9]{32}$/.test(job.id) && /^[a-f0-9]{24}$/.test(job.conversation)
            && validReply(job.text) && unresolved.has(job.status)) jobs.set(job.conversation, job);
      }
      this.jobs.set(context.viewerId, jobs);
    }
  }
  current() { return this.jobs.get(this.context?.viewerId)?.get(this.context?.selected); }
  persist(viewer) {
    try {
      const rows = [...this.jobs.get(viewer).values()].filter(job => unresolved.has(job.status));
      this.storage.setItem(this.key(viewer), JSON.stringify(rows));
      return true;
    } catch { return false; }
  }
  async request(ctx, job, submit) {
    const response = await this.fetcher(replyRoute + (submit ? "" : "?message_id=" + job.id), {
      method: submit ? "POST" : "GET", cache: "no-store", signal: AbortSignal.timeout(8000),
      headers: { Authorization: "Bearer " + ctx.token, "Content-Type": "application/json" },
      ...(submit ? { body: JSON.stringify({ conversation_id: job.conversation, client_message_id: job.id, text: job.text }) } : {}),
    });
    return { response, data: await response.json() };
  }
  async transact(ctx, job, submit) {
    const key = ctx.viewerId + ":" + job.id;
    if (this.inflight.has(key)) return;
    this.inflight.add(key);
    try {
      const { response, data } = await this.request(ctx, job, submit);
      if (response.ok && data.conversation_id === job.conversation && data.message_id === job.id) {
        job.status = replyLabels[data.status] ? data.status : "acceptance_unknown";
        job.error = data.error || "";
        job.note = "";
      } else if (submit && [400, 401, 403, 404, 409, 415].includes(response.status)) {
        job.status = "failed_before_send"; job.error = data.error || "提交未受理";
      } else {
        job.note = response.status === 404
          ? job.status === "acceptance_unknown"
            ? "后台暂未查到这条请求。请点“重试原请求”继续提交，仍使用同一个请求号。"
            : "暂未查到原任务，保留原发送状态，请核对结果。"
          : "正在继续核对原任务。";
      }
    } catch { job.note = "连接中断，已保留原请求号，正在查询结果。"; }
    finally { this.inflight.delete(key); this.persist(ctx.viewerId); this.changed(); }
  }
  async submit(text) {
    const ctx = this.context;
    if (!ctx || !ctx.enabled || !validReply(text) || unresolved.has(this.current()?.status)) return;
    const job = { id: crypto.randomUUID().replaceAll("-", ""), conversation: ctx.selected, text,
      created: Date.now(), status: "acceptance_unknown", error: "" };
    this.jobs.get(ctx.viewerId).set(ctx.selected, job);
    if (!this.persist(ctx.viewerId)) {
      job.status = "failed_before_send"; job.error = "浏览器无法保存原请求号，请允许会话存储后再发送。";
      this.changed(); return;
    }
    this.changed();
    await this.transact(ctx, job, true);
  }
  async check() {
    const ctx = this.context, job = this.current();
    if (ctx && job && unresolved.has(job.status)) await this.transact(ctx, job, false);
  }
  async retryOriginal() {
    const ctx = this.context, job = this.current();
    if (ctx && job?.status === "acceptance_unknown") await this.transact(ctx, job, true);
  }
}

export function createLocalReply({ changed = () => {}, confirmed = () => {} } = {}) {
  const $ = id => document.getElementById(id);
  const form = $("localChatReply"), input = $("localChatReplyText"), button = $("localChatReplySend");
  const status = $("localChatReplyStatus"), count = $("localChatReplyCount"), retry = $("localChatReplyRetry");
  const drafts = new Map(), notified = new Set();
  let context;
  const controller = new ReplyRequests({ changed: draw });
  function draw() {
    const job = controller.current(), locked = unresolved.has(job?.status);
    input.disabled = !context?.enabled || locked;
    const text = input.value.trim(), size = Array.from(text).length;
    count.textContent = `${size}/100`;
    count.classList.toggle("wc-error", size > 100);
    button.disabled = input.disabled || !validReply(text);
    button.textContent = ["unknown", "acceptance_unknown"].includes(job?.status) ? "待确认" : locked ? "发送中" : "发送";
    retry.hidden = job?.status !== "acceptance_unknown";
    $("localChatReplyCheck").hidden = !unresolved.has(job?.status);
    status.textContent = !context ? "请选择一个会话。" : !context.enabled
      ? context.reason || "该会话仅支持查看。"
      : job ? (replyLabels[job.status] || "") + (job.error ? " " + (errors[job.error] || "请核对任务结果。") : "")
        + (job.note && unresolved.has(job.status) ? " " + job.note : "") : "Enter 发送 · 仅支持单行文字";
    status.dataset.state = job?.status || "";
    status.title = job?.error || "";
    if (job?.status === "client_confirmed" && !notified.has(job.id)) {
      notified.add(job.id);
      if (input.value.trim() === job.text) {
        input.value = ""; drafts.delete(context.viewerId + ":" + context.selected);
        count.textContent = "0/100"; button.disabled = true;
      }
      confirmed(job.conversation);
    }
    changed(job);
  }
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (!button.disabled) void controller.submit(input.value.trim());
  });
  input.addEventListener("input", () => { if (context) drafts.set(context.viewerId + ":" + context.selected, input.value); draw(); });
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      if (!event.shiftKey && !button.disabled) form.requestSubmit();
    }
  });
  retry.addEventListener("click", () => { void controller.retryOriginal(); });
  $("localChatReplyCheck").addEventListener("click", () => { void controller.check(); });
  setInterval(() => { void controller.check(); }, 1500);
  return {
    render(next) {
      if (context?.selected !== next?.selected || context?.viewerId !== next?.viewerId) {
        if (context) drafts.set(context.viewerId + ":" + context.selected, input.value);
        input.value = next ? drafts.get(next.viewerId + ":" + next.selected) || "" : "";
      }
      context = next; controller.setContext(next); draw();
    },
    current: () => controller.current(),
    retryOriginal: () => controller.retryOriginal(),
  };
}
