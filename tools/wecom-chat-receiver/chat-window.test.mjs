import test from "node:test";
import assert from "node:assert/strict";
import { ReplyRequests, validReply } from "./local-reply-ui.js";
import { createLocalWecomChat, messageText } from "./chat-window.js";

const a = "a".repeat(24), b = "b".repeat(24);
const context = { viewerId: "admin-one", selected: a, token: "test-only-token", enabled: true };
function storage() { const values = new Map(); return { getItem: k => values.get(k), setItem: (k,v) => values.set(k,v), values }; }
const response = (status, data) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
const tick = () => new Promise(resolve => setImmediate(resolve));

test("timeout, late 404 and retry retain the same original request and text", async () => {
  const calls = [], store = storage();
  const controller = new ReplyRequests({ storage: store, fetcher: async (url, options) => {
    calls.push({ url, options });
    if (options.method === "POST") throw new TypeError("network lost");
    return response(404, { error: "chat_reply_not_found" });
  } });
  controller.setContext(context); await controller.submit("中文回复");
  const original = controller.current().id;
  controller.current().created = 0;
  await controller.check(); await controller.submit("different text"); await controller.retryOriginal();
  const posts = calls.filter(c => c.options.method === "POST").map(c => JSON.parse(c.options.body));
  assert.equal(posts.length, 2); assert.deepEqual(posts[0], posts[1]);
  assert.equal(controller.current().id, original);
  assert.equal(controller.current().status, "acceptance_unknown");
  assert.ok(![...store.values.values()].join("").includes(context.token));
});

test("late send response cannot replace a different selected conversation", async () => {
  let resolve;
  const controller = new ReplyRequests({ storage: storage(), fetcher: (_url, options) => new Promise(done => {
    const payload = JSON.parse(options.body);
    resolve = () => done(response(202, { message_id: payload.client_message_id, conversation_id: a, status: "queued" }));
  }) });
  controller.setContext(context);
  const sending = controller.submit("only conversation A");
  controller.setContext({ ...context, selected: b });
  resolve(); await sending;
  assert.equal(controller.current(), undefined);
  controller.setContext(context); assert.equal(controller.current().status, "queued");
});

test("refresh restores pending job while another viewer cannot see it", async () => {
  const store = storage(), fetcher = async () => { throw new TypeError("offline"); };
  const first = new ReplyRequests({ storage: store, fetcher });
  first.setContext(context); await first.submit("持久任务");
  const second = new ReplyRequests({ storage: store, fetcher });
  second.setContext(context); assert.equal(second.current().id, first.current().id);
  second.setContext({ ...context, viewerId: "admin-two" }); assert.equal(second.current(), undefined);
});

test("unknown click result cannot be retried and does not block a different conversation", async () => {
  let posts = 0;
  const controller = new ReplyRequests({ storage: storage(), fetcher: async (_url, options) => {
    posts++; const data = JSON.parse(options.body);
    return response(202, { message_id: data.client_message_id, conversation_id: data.conversation_id, status: "unknown" });
  } });
  controller.setContext(context); await controller.submit("one"); await controller.retryOriginal(); await controller.submit("two");
  assert.equal(posts, 1);
  controller.fetcher = async () => response(404, { error: "chat_reply_not_found" });
  await controller.check();
  assert.equal(controller.current().status, "unknown");
  assert.ok(!controller.current().note.includes("重试"));
  controller.fetcher = async (_url, options) => {
    posts++; const data = JSON.parse(options.body);
    return response(202, { message_id: data.client_message_id, conversation_id: data.conversation_id, status: "unknown" });
  };
  controller.setContext({ ...context, selected: b }); await controller.submit("other"); assert.equal(posts, 2);
});

test("Unicode length and unsupported newlines are validated without truncation", () => {
  assert.ok(validReply("🙂".repeat(100)));
  assert.ok(!validReply("🙂".repeat(101)));
  assert.ok(!validReply("first\nsecond")); assert.ok(!validReply("first\u2028second"));
  assert.equal(messageText({ msg_type: "attachment", display_texts: ["卡片标题", "摘要"] }), "卡片标题\n摘要");
});

test("cannot send if the original request ID cannot be persisted", async () => {
  let calls = 0;
  const controller = new ReplyRequests({ storage: { getItem: () => null, setItem: () => { throw new Error("storage disabled"); } },
    fetcher: async () => { calls++; } });
  controller.setContext(context); await controller.submit("test");
  assert.equal(calls, 0); assert.equal(controller.current().status, "failed_before_send");
});

test("default browser transport keeps the global receiver for submission and result polling", async t => {
  const saved = globalThis.fetch, calls = [];
  t.after(() => { globalThis.fetch = saved; });
  globalThis.fetch = async function (_url, options) {
    if (this !== globalThis) throw new TypeError("Illegal invocation");
    calls.push(options.method);
    const job = controller.current();
    return response(options.method === "POST" ? 202 : 200, {
      message_id: job.id, conversation_id: job.conversation,
      status: options.method === "POST" ? "queued" : "client_confirmed",
    });
  };
  const controller = new ReplyRequests({ storage: storage() });
  controller.setContext(context); await controller.submit("123");
  assert.equal(controller.current().status, "queued");
  await controller.check();
  assert.equal(controller.current().status, "client_confirmed");
  assert.deepEqual(calls, ["POST", "GET"]);
});

test("a missing original request explains the wait and only explicit retry resubmits the same request", async () => {
  const posts = [];
  const controller = new ReplyRequests({ storage: storage(), fetcher: async (_url, options) => {
    if (options.method === "GET") return response(404, { error: "chat_reply_not_found" });
    const body = JSON.parse(options.body); posts.push(body);
    if (posts.length === 1) throw new TypeError("network failure before receipt");
    return response(202, { message_id: body.client_message_id, conversation_id: body.conversation_id, status: "queued" });
  } });
  controller.setContext(context); await controller.submit("123");
  await controller.check(); await controller.check();
  assert.equal(posts.length, 1);
  assert.equal(controller.current().status, "acceptance_unknown");
  assert.match(controller.current().note, /后台暂未查到/);
  await controller.retryOriginal();
  assert.deepEqual(posts[0], posts[1]);
  assert.equal(controller.current().status, "queued");
  assert.equal(controller.current().note, "");
});

test("chat DOM renders two directions, safe text and a working submit bound to selected conversation",
  { skip: !process.env.WECOM_TEST_DOM_MODULE }, async t => {
    const { parseHTML } = await import(process.env.WECOM_TEST_DOM_MODULE);
    const { document, window } = parseHTML('<html><body><section id="localWecomChat"></section></body></html>');
    const globals = { document: globalThis.document, sessionStorage: globalThis.sessionStorage, fetch: globalThis.fetch, setInterval: globalThis.setInterval };
    t.after(() => Object.assign(globalThis, globals));
    globalThis.document = document; globalThis.sessionStorage = storage(); globalThis.setInterval = () => 0;
    const posted = [];
    const roster = [{ id: a, name: "客户甲", ready: true }, { id: b, name: "客户乙", ready: true }];
    globalThis.fetch = async (url, options) => {
      if (url.includes("local-wecom-reply")) {
        const data = JSON.parse(options.body); posted.push(data);
        return response(202, { message_id: data.client_message_id, conversation_id: data.conversation_id, status: "queued" });
      }
      const selected = new URL(url, "http://local.test").searchParams.get("conversation") || a;
      return response(200, { selected, conversations: roster, replyEnabled: true, deviceNumber: "201",
        bootstrap: { inventoryComplete: true, ready: 2, total: 2 }, callbacks: [],
        initial: [{ event_id: "event1", occurrence: 1, direction: "inbound", content: '<img src=x onerror="bad()">', msg_type: "text" },
          { event_id: "event2", occurrence: 2, direction: "outbound", content: "原回复", msg_type: "text" }] });
    };
    const panel = createLocalWecomChat(() => ({ active: true, allowed: true, deviceId: "adb:test", token: context.token, viewerId: context.viewerId }));
    panel.render(); await tick(); await tick();
    assert.equal(document.querySelectorAll(".wc-theirs").length, 1);
    assert.equal(document.querySelectorAll(".wc-mine").length, 1);
    assert.equal(document.querySelectorAll(".wc-bubble img").length, 0);
    assert.equal(document.querySelector(".wc-theirs .wc-bubble").textContent, '<img src=x onerror="bad()">');
    const input = document.getElementById("localChatReplyText");
    input.value = "你好"; input.dispatchEvent(new window.Event("input"));
    const composing = new window.Event("keydown", { cancelable: true });
    Object.defineProperties(composing, { key: { value: "Enter" }, isComposing: { value: true } });
    input.dispatchEvent(composing); await tick(); assert.equal(posted.length, 0);
    document.getElementById("localChatReply").dispatchEvent(new window.Event("submit", { cancelable: true }));
    await tick(); await tick();
    assert.equal(posted.length, 1); assert.equal(posted[0].conversation_id, a); assert.equal(posted[0].text, "你好");
    document.querySelector('[data-conversation-id="'+b+'"]').dispatchEvent(new window.Event("click", { bubbles: true }));
    await tick(); await tick();
    assert.equal(document.getElementById("localChatHistoryHeading").textContent, "客户乙");
    assert.equal(input.disabled, false);
  });

test("scrolling to the top loads older pages once, preserves the reading anchor and never submits a reply",
  { skip: !process.env.WECOM_TEST_DOM_MODULE }, async t => {
    const { parseHTML } = await import(process.env.WECOM_TEST_DOM_MODULE);
    const { document, window } = parseHTML('<html><body><section id="localWecomChat"></section></body></html>');
    const globals = { document: globalThis.document, sessionStorage: globalThis.sessionStorage, fetch: globalThis.fetch, setInterval: globalThis.setInterval };
    t.after(() => Object.assign(globalThis, globals));
    globalThis.document = document; globalThis.sessionStorage = storage();
    const polls = [], requests = [];
    globalThis.setInterval = callback => { polls.push(callback); return 0; };
    let releaseOlder;
    globalThis.fetch = async (url, options) => {
      requests.push({ url, method: options.method });
      assert.equal(options.method, "GET");
      const before = new URL(url, "http://local.test").searchParams.get("before_occurrence");
      if (before) await new Promise(resolve => { releaseOlder = resolve; });
      return response(200, { selected: a, conversations: [{ id: a, name: "61110201", ready: true }],
        replyEnabled: true, deviceNumber: "201", bootstrap: { inventoryComplete: true, ready: 1, total: 1 },
        initial: Array.from({ length: 30 }, (_, i) => ({ event_id: "e" + (i + (before ? 1 : 31)),
          occurrence: i + (before ? 1 : 31), direction: "inbound", msg_type: "text", content: "same text" })) });
    };
    const panel = createLocalWecomChat(() => ({ active: true, allowed: true, deviceId: "adb:test", token: context.token, viewerId: context.viewerId }));
    const scroller = document.getElementById("localChatScroller");
    Object.defineProperties(scroller, {
      scrollHeight: { get: () => document.querySelectorAll(".wc-message").length * 50 + (document.getElementById("localChatOlder").hidden ? 0 : 30) },
      clientHeight: { value: 300 },
    });
    panel.render(); await tick(); await tick();
    assert.equal(document.querySelectorAll(".wc-message").length, 30);
    scroller.scrollTop = 0;
    scroller.dispatchEvent(new window.Event("scroll"));
    scroller.dispatchEvent(new window.Event("scroll"));
    assert.equal(requests.length, 2);
    assert.equal(new URL(requests[1].url, "http://local.test").searchParams.get("before_occurrence"), "31");
    assert.equal(document.getElementById("localChatReply").hidden, false);
    assert.equal(document.getElementById("localChatReplyText").disabled, false);
    releaseOlder(); await tick(); await tick();
    assert.equal(document.querySelectorAll(".wc-message").length, 60);
    assert.equal(new Set([...document.querySelectorAll(".wc-message")].map(el => el.dataset.eventId)).size, 60);
    assert.equal(scroller.scrollTop, 1470);
    assert.equal(document.getElementById("localChatOlder").hidden, true);
    assert.match(document.getElementById("localChatHistoryCount").textContent, /60/);
    for (const poll of polls) poll(); await tick(); await tick();
    assert.equal(document.querySelectorAll(".wc-message").length, 60);
    assert.equal(scroller.scrollTop, 1470);
    assert.ok(requests.every(request => request.method === "GET"));
  });

test("expanded chat retains the draft and Escape or leaving the panel closes it without sending",
  { skip: !process.env.WECOM_TEST_DOM_MODULE }, async t => {
    const { parseHTML } = await import(process.env.WECOM_TEST_DOM_MODULE);
    const { document, window } = parseHTML('<html><body><section id="localWecomChat"></section></body></html>');
    const globals = { document: globalThis.document, sessionStorage: globalThis.sessionStorage, fetch: globalThis.fetch, setInterval: globalThis.setInterval, innerHeight: globalThis.innerHeight };
    t.after(() => Object.assign(globalThis, globals));
    globalThis.document = document; globalThis.sessionStorage = storage(); globalThis.setInterval = () => 0;
    globalThis.innerHeight = 800;
    const root = document.getElementById("localWecomChat");
    root.getBoundingClientRect = () => ({ top: 720 });
    let scrolledTo;
    root.scrollIntoView = options => { scrolledTo = options.block; };
    globalThis.fetch = async (_url, options) => {
      assert.equal(options.method, "GET");
      return response(200, { selected: a, conversations: [{ id: a, name: "61110201", ready: true }],
        replyEnabled: true, deviceNumber: "201", initial: [], bootstrap: { inventoryComplete: true, ready: 1, total: 1 } });
    };
    let active = true;
    const panel = createLocalWecomChat(() => ({ active, allowed: true, deviceId: "adb:test", token: context.token, viewerId: context.viewerId }));
    panel.render(); await tick(); await tick();
    assert.ok(parseInt(root.style.getPropertyValue("--wc-window-height")) >= 600, "device details above chat must not squeeze it into a small remaining space");
    assert.equal(scrolledTo, "start");
    const input = document.getElementById("localChatReplyText");
    assert.equal(input.parentElement, document.getElementById("localChatReplySend").parentElement);
    input.value = "未发送的草稿"; input.dispatchEvent(new window.Event("input"));
    const toggle = document.getElementById("localChatExpand");
    toggle.click(); assert.equal(root.classList.contains("wc-expanded"), true); assert.equal(toggle.getAttribute("aria-expanded"), "true");
    const escape = new window.Event("keydown", { cancelable: true });
    Object.defineProperty(escape, "key", { value: "Escape" }); root.dispatchEvent(escape);
    assert.equal(root.classList.contains("wc-expanded"), false); assert.equal(input.value, "未发送的草稿");
    toggle.click(); active = false; panel.render();
    assert.equal(root.classList.contains("wc-expanded"), false); assert.equal(toggle.getAttribute("aria-expanded"), "false");
  });

test("pending message exposes an original-request retry without automatically sending again",
  { skip: !process.env.WECOM_TEST_DOM_MODULE }, async t => {
    const { parseHTML } = await import(process.env.WECOM_TEST_DOM_MODULE);
    const { document, window } = parseHTML('<html><body><section id="localWecomChat"></section></body></html>');
    const globals = { document: globalThis.document, sessionStorage: globalThis.sessionStorage, fetch: globalThis.fetch, setInterval: globalThis.setInterval };
    t.after(() => Object.assign(globalThis, globals));
    globalThis.document = document; globalThis.sessionStorage = storage(); globalThis.setInterval = () => 0;
    const posts = [];
    globalThis.fetch = async (url, options) => {
      if (url.includes("local-wecom-reply")) {
        const body = JSON.parse(options.body); posts.push(body);
        if (posts.length === 1) throw new TypeError("network lost");
        return response(202, { message_id: body.client_message_id, conversation_id: a, status: "queued" });
      }
      return response(200, { selected: a, conversations: [{ id: a, name: "61110203", ready: true }],
        replyEnabled: true, deviceNumber: "203", initial: [], bootstrap: { inventoryComplete: true, ready: 1, total: 1 } });
    };
    const panel = createLocalWecomChat(() => ({ active: true, allowed: true, deviceId: "adb:test203", token: context.token, viewerId: context.viewerId }));
    panel.render(); await tick(); await tick();
    const input = document.getElementById("localChatReplyText"); input.value = "123"; input.dispatchEvent(new window.Event("input"));
    document.getElementById("localChatReply").dispatchEvent(new window.Event("submit", { cancelable: true }));
    await tick(); await tick();
    const pending = document.getElementById("localChatPending");
    assert.equal(posts.length, 1); assert.equal(pending.hidden, false);
    assert.match(pending.textContent, /原请求号/);
    const retry = pending.querySelector("button"); assert.equal(retry.textContent, "重试原请求");
    retry.click(); await tick(); await tick();
    assert.equal(posts.length, 2); assert.deepEqual(posts[0], posts[1]);
    assert.equal(pending.querySelector("button"), null);
    assert.match(pending.textContent, /等待手机空闲/);
  });
