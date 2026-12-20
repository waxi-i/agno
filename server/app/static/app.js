// Agno console: a static page served by the agno server itself. It only calls the
// agno HTTP API, with the access key the user logs in with. Text from the API is
// inserted with textContent or through renderMarkdown, which escapes it, so nothing
// from the server is ever run as HTML.

const KEY_STORAGE = "agno-admin-key"; // sessionStorage: survives reloads, cleared when the tab closes
const MODEL_STORAGE = "agno-model"; // localStorage: the model picked last, kept across visits
const MODE_STORAGE = "agno-mode"; // localStorage: the permission mode picked last
const MODES = {
  readonly: { title: "仅可查看", desc: "只调用查询类工具，不做任何改动" },
  confirm: { title: "执行前确认", desc: "会改动的操作，每次执行前由你确认" },
  full: { title: "完全权限", desc: "会改动的操作自动执行，无需确认" },
};
const state = {
  key: sessionStorage.getItem(KEY_STORAGE),
  agents: null, // cached /agents
  models: null, // cached /admin/models: { default, models, agents }
  model: localStorage.getItem(MODEL_STORAGE),
  mode: localStorage.getItem(MODE_STORAGE),
  chat: null, // { agentId, sessionId, messages, busy, controller, runId }
  lastAgent: null,
  history: [], // sessions for the sidebar
};

// ---------------------------------------------------------------------------
// Icons (static SVG, never built from API data)
// ---------------------------------------------------------------------------

const svg = (body, size = 18) =>
  `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
const ICONS = {
  spark: svg('<path d="M12 2.5v19M2.5 12h19M5.3 5.3l13.4 13.4M18.7 5.3L5.3 18.7" stroke-width="2.6"/>', 16),
  sidebar: svg('<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/>'),
  plus: svg('<path d="M12 5v14M5 12h14"/>'),
  list: svg('<path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01"/>', 16),
  puzzle: svg('<rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/>', 16),
  pulse: svg('<path d="M3 12h4l3-7 4 14 3-7h4"/>', 16),
  logout: svg('<path d="M15 4h3a2 2 0 012 2v12a2 2 0 01-2 2h-3M10 17l-5-5 5-5M5 12h11"/>', 16),
  send: svg('<path d="M12 19V5M6 11l6-6 6 6"/>'),
  stop: svg('<rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor" stroke="none"/>'),
  copy: svg('<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 012-2h9"/>', 16),
  shield: svg('<path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/>', 15),
  check: svg('<path d="M5 12l5 5 9-10"/>', 16),
  chevron: svg('<path d="M6 9l6 6 6-6"/>', 14),
  search: svg('<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>'),
  refresh: svg('<path d="M20 11a8 8 0 10-2.3 5.7M20 4v7h-7"/>', 16),
  tool: svg('<path d="M14.7 6.3a4 4 0 00-5.4 5.4L4 17l3 3 5.3-5.3a4 4 0 005.4-5.4l-2.5 2.5-2.4-.6-.6-2.4z"/>', 14),
};

function icon(name) {
  const span = document.createElement("span");
  span.className = "ic";
  span.innerHTML = ICONS[name]; // static markup from ICONS
  span.style.display = "inline-flex";
  return span;
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

class ApiError extends Error {}

async function api(path, { method = "GET", params, body, signal } = {}) {
  const url = new URL(path, location.origin);
  for (const [name, value] of Object.entries(params || {})) {
    if (value !== null && value !== undefined && value !== "") url.searchParams.set(name, value);
  }
  let response;
  try {
    response = await fetch(url, { method, body, signal, headers: { Authorization: `Bearer ${state.key}` } });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(`无法连接 agno 服务：${error.message}`);
  }
  if (response.status === 401) throw new ApiError("访问密钥不正确或已失效，请重新登录");
  if (!response.ok) {
    const text = await response.text();
    throw new ApiError(`请求 ${path} 失败（${response.status}）：${text.slice(0, 300)}`);
  }
  return response;
}

const getJson = async (path, params) => (await api(path, { params })).json();

// Run an agent and yield [event name, event data] as the server streams them
function streamRun(agentId, message, sessionId, signal, options) {
  const form = new FormData();
  form.append("message", message);
  form.append("stream", "true");
  // In the background: the run keeps going if this page is closed or reloaded
  form.append("background", "true");
  if (sessionId) form.append("session_id", sessionId);
  if (options) form.append("factory_input", JSON.stringify(options));
  return streamEvents(`/agents/${encodeURIComponent(agentId)}/runs`, form, signal);
}

// Resume a run paused for tool confirmation. The model goes in the query: a
// continued run takes no factory_input.
function streamContinue(agentId, runId, sessionId, tools, signal, model) {
  const form = new FormData();
  form.append("tools", JSON.stringify(tools));
  form.append("session_id", sessionId);
  form.append("stream", "true");
  form.append("background", "true");
  const query = model ? `?model=${encodeURIComponent(model)}` : "";
  const path = `/agents/${encodeURIComponent(agentId)}/runs/${encodeURIComponent(runId)}/continue${query}`;
  return streamEvents(path, form, signal);
}

// Reconnect to a run still going (or replay a finished one) from its first event.
// The assistant is built per request, which AgentOS's own /resume does not serve,
// so it has its own endpoint on this server.
function streamResume(agentId, runId, sessionId, signal) {
  const form = new FormData();
  form.append("session_id", sessionId);
  const own = (state.models?.agents || []).includes(agentId);
  const path = own
    ? `/admin/runs/${encodeURIComponent(runId)}/resume`
    : `/agents/${encodeURIComponent(agentId)}/runs/${encodeURIComponent(runId)}/resume`;
  return streamEvents(path, form, signal);
}

async function* streamEvents(path, form, signal) {
  const response = await api(path, { method: "POST", body: form, signal });
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let event = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let end;
    while ((end = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, end).replace(/\r$/, "");
      buffer = buffer.slice(end + 1);
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) yield [event, JSON.parse(line.slice(5))];
    }
  }
}

async function loadAgents() {
  if (!state.agents) state.agents = await getJson("/agents");
  return state.agents;
}

async function loadModels() {
  if (!state.models) {
    try {
      state.models = await getJson("/admin/models");
    } catch {
      state.models = { default: null, models: [], agents: [] };
    }
  }
  return state.models;
}

// The permission mode for runs of this agent, or null when it has no modes
function modeFor(agentId) {
  const { modes = [], agents = [], default_mode: fallback } = state.models || {};
  if (!agents.includes(agentId) || !modes.length) return null;
  return modes.includes(state.mode) ? state.mode : fallback || modes[0];
}

// What the chat page sends as factory_input for this agent's runs
function runOptions(agentId) {
  const model = modelFor(agentId);
  const mode = modeFor(agentId);
  return model || mode ? { model: model || undefined, mode: mode || undefined } : null;
}

// Context use of a run: the input and output of its last model request
function contextTokens(metrics) {
  const requests = metrics?.details?.model;
  const last = Array.isArray(requests) && requests.length ? requests[requests.length - 1] : metrics;
  return last ? (last.input_tokens || 0) + (last.output_tokens || 0) : 0;
}

const formatTokens = (n) => (n >= 1000 ? `${(n / 1000).toFixed(n >= 100000 ? 0 : 1)}k` : String(n));

// The model a run of this agent uses, or null when the agent's model is fixed
function modelFor(agentId) {
  const { models = [], agents = [], default: fallback } = state.models || {};
  if (!agents.includes(agentId) || !models.length) return null;
  return models.includes(state.model) ? state.model : fallback || models[0];
}

const agentName = (id) => (state.agents || []).find((agent) => agent.id === id)?.name || id || "";

// ---------------------------------------------------------------------------
// DOM helpers
// ---------------------------------------------------------------------------

// h("div", { class: "x", onclick: fn }, "text", child) - strings become text nodes
function h(tag, attrs = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else if (name === "class") element.className = value;
    else element.setAttribute(name, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return element;
}

const errorBox = (message) => h("p", { class: "error" }, message);
const pageEl = () => document.getElementById("page");

// An admin page: padded, centered content
function setPage(...children) {
  const page = pageEl();
  page.className = "page padded";
  page.replaceChildren(h("div", { class: "inner" }, children.flat().filter(Boolean)));
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // The Clipboard API needs HTTPS (or localhost); fall back for plain-HTTP servers
    const area = h("textarea", { style: "position:fixed;opacity:0" });
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
}

function copyButton(getText, title = "复制") {
  const button = h("button", { class: "icon-btn", title, type: "button" }, icon("copy"));
  button.addEventListener("click", async () => {
    await copyText(getText());
    button.replaceChildren(icon("check"));
    setTimeout(() => button.replaceChildren(icon("copy")), 1500);
  });
  return button;
}

function markdown(text) {
  const element = h("div", { class: "markdown" });
  element.innerHTML = window.renderMarkdown(text); // escaped by renderMarkdown
  // Code blocks get a header with their language and a copy button
  element.querySelectorAll("pre").forEach((pre) => {
    const block = h("div", { class: "code" });
    pre.replaceWith(block);
    block.append(
      h("div", { class: "code-head" }, h("span", {}, pre.dataset.lang || "code"), copyButton(() => pre.textContent)),
      pre
    );
  });
  return element;
}

function fmtTime(value) {
  if (value === null || value === undefined || value === "") return "";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  return date.toLocaleString("zh-CN", { hour12: false });
}

function fmtBytes(size) {
  const units = ["B", "KB", "MB", "GB"];
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${unit ? size.toFixed(1) : size} ${units[unit]}`;
}

// ---------------------------------------------------------------------------
// Sidebar: conversation history
// ---------------------------------------------------------------------------

// A conversation started in the background is named from its raw input until the run ends
function cleanTitle(name) {
  if (typeof name === "string" && name.startsWith("{")) {
    try {
      const parsed = JSON.parse(name);
      if (typeof parsed.input_content === "string") return parsed.input_content;
    } catch {
      /* not JSON: use it as is */
    }
  }
  return name;
}

function historyGroup(value) {
  const date = new Date(value);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const days = Math.floor((today - date) / 86400000) + 1;
  if (date >= today) return "今天";
  if (days <= 1) return "昨天";
  if (days <= 7) return "7 天内";
  if (days <= 30) return "30 天内";
  return "更早";
}

async function refreshHistory() {
  try {
    const result = await getJson("/sessions", { type: "agent", limit: 60, sort_by: "updated_at", sort_order: "desc" });
    state.history = result.data || [];
  } catch {
    state.history = [];
  }
  renderHistory();
}

function renderHistory() {
  const container = document.getElementById("history");
  const activeId = location.hash.startsWith("#/c/") ? decodeURIComponent(location.hash.slice(4)) : null;
  const searchBox = document.getElementById("history-search");
  const query = searchBox.hidden ? "" : searchBox.value.trim().toLowerCase();
  const sessions = state.history.filter((session) => !query || (cleanTitle(session.session_name) || "").toLowerCase().includes(query));
  if (!sessions.length) {
    container.replaceChildren(h("div", { class: "empty" }, query ? "没有匹配的对话" : "还没有对话"));
    return;
  }
  const items = [];
  let group = null;
  for (const session of sessions) {
    const label = historyGroup(session.updated_at || session.created_at);
    if (label !== group) {
      group = label;
      items.push(h("div", { class: "group" }, label));
    }
    items.push(
      h(
        "a",
        {
          href: `#/c/${encodeURIComponent(session.session_id)}`,
          class: session.session_id === activeId ? "active" : null,
          title: cleanTitle(session.session_name) || "",
        },
        cleanTitle(session.session_name) || "未命名对话"
      )
    );
  }
  container.replaceChildren(...items);
}

// ---------------------------------------------------------------------------
// Messages
// ---------------------------------------------------------------------------

function userEl(message) {
  return h("div", { class: "msg-user" }, h("div", { class: "bubble" }, message.content));
}

// A paused run's tool calls, each with run / skip buttons
function confirmEl(message) {
  const decide = (confirmed) => {
    const chat = state.chat;
    if (!chat || chat.busy || !chat.messages.includes(message)) return;
    continueRun(chat, message, confirmed);
  };
  return h(
    "div",
    { class: "confirm-card" },
    h("div", { class: "confirm-title" }, icon("shield"), "以下操作会改动资源，需要你确认后才会执行"),
    message.pending.map((tool) =>
      h(
        "div",
        { class: "confirm-tool" },
        h("div", { class: "confirm-name" }, tool.tool_name),
        h("pre", {}, JSON.stringify(tool.tool_args || {}, null, 2))
      )
    ),
    h(
      "div",
      { class: "confirm-actions" },
      h("button", { type: "button", class: "primary", onclick: () => decide(true) }, "执行"),
      h("button", { type: "button", onclick: () => decide(false) }, "拒绝")
    )
  );
}

function toolEl(tool) {
  const rejected = tool.confirmed === false;
  const note = rejected ? "（已拒绝）" : tool.tool_call_error ? "（失败）" : "";
  return h(
    "details",
    { class: `tool${tool.tool_call_error || rejected ? " failed" : ""}` },
    h("summary", {}, icon("tool"), `${tool.tool_name}${note}`),
    h("div", { class: "label" }, "参数"),
    h("pre", {}, JSON.stringify(tool.tool_args || {}, null, 2)),
    h("div", { class: "label" }, "结果"),
    h("pre", {}, tool.result === undefined || tool.result === null ? "" : String(tool.result))
  );
}

function aiEl(message) {
  const body = h("div", { class: "body" });
  if (message.reasoning) {
    let title = "思考过程";
    if (message.reasoningSeconds !== undefined) title = `已思考（用时 ${message.reasoningSeconds} 秒）`;
    else if (message.live) title = "思考中...";
    const thinking = h(
      "details",
      { class: "thinking", open: message.thinkingOpen !== false },
      h("summary", {}, title, h("span", { class: "chev" }, icon("chevron"))),
      markdown(message.reasoning)
    );
    thinking.addEventListener("toggle", () => (message.thinkingOpen = thinking.open));
    body.append(thinking);
  }
  if (message.tools?.length) body.append(h("div", { class: "tools" }, message.tools.map(toolEl)));
  for (const note of message.notes || []) body.append(h("div", { class: "run-note" }, note));
  if (message.pending) body.append(confirmEl(message));
  if (message.live && message.status) body.append(h("div", { class: "status" }, message.status));
  if (message.error) body.append(errorBox(message.error));
  if (message.content) body.append(markdown(message.content));
  if (message.stopped) body.append(h("div", { class: "status" }, "已停止生成"));
  if (!message.live && message.content) {
    body.append(h("div", { class: "actions" }, copyButton(() => message.content, "复制回答")));
  }
  return h("div", { class: "msg-ai" }, h("div", { class: "avatar" }, icon("spark")), body);
}

function messageEl(message) {
  message.el = message.role === "user" ? userEl(message) : aiEl(message);
  return message.el;
}

// agno streams this sentence when a run pauses for confirmation; it is not part of the answer
const PAUSE_TEXT = /I have tools to execute, but I need confirmation\.?\s*/g; // reset lastIndex before test()
// Only touches text that contains the sentence: other text keeps its line breaks as streamed
const stripPauseText = (text) => {
  text = text || "";
  PAUSE_TEXT.lastIndex = 0;
  return PAUSE_TEXT.test(text) ? text.replace(PAUSE_TEXT, "").trimEnd() : text;
};

// Add or update a tool call shown under a reply
function upsertTool(tools, tool) {
  const index = tool.tool_call_id ? tools.findIndex((t) => t.tool_call_id === tool.tool_call_id) : -1;
  if (index >= 0) tools[index] = { ...tools[index], ...tool };
  else tools.push(tool);
}

// Tool calls of a paused run still waiting for the user's decision
function pendingTools(tools) {
  const waiting = (tools || []).filter((tool) => tool.requires_confirmation && tool.confirmed == null);
  return waiting.length ? waiting : null;
}

function runToMessages(run) {
  let content = run.content;
  if (content !== null && content !== undefined && typeof content !== "string") {
    content = "```json\n" + JSON.stringify(content, null, 2) + "\n```";
  }
  const pending = run.status === "PAUSED" ? pendingTools(run.tools) : null;
  const tools = (run.tools || []).filter((tool) => !pending?.includes(tool));
  if (typeof content === "string") content = stripPauseText(content);
  return [
    { role: "user", content: run.run_input || "" },
    {
      role: "assistant",
      content: run.status === "ERROR" ? "" : content || "",
      error: run.status === "ERROR" ? content || "运行失败" : null,
      tools,
      reasoning: run.reasoning_content || "",
      stopped: run.status === "CANCELLED",
      runId: run.run_id,
      // Still going on the server (started before this page was loaded): reconnect to it
      resume: run.status === "RUNNING" || run.status === "PENDING",
      pending,
      contextTokens: contextTokens(run.metrics),
    },
  ];
}

// ---------------------------------------------------------------------------
// Chat page
// ---------------------------------------------------------------------------

function newChat(agentId) {
  return { agentId, sessionId: null, messages: [], busy: false, controller: null, runId: null, contextTokens: 0 };
}

async function chatPage(sessionId) {
  const [agents] = await Promise.all([loadAgents(), loadModels()]);
  if (!agents.length) return setPage(errorBox("agno 服务里没有可用的 Agent"));
  const defaultAgent = agents.some((agent) => agent.id === state.lastAgent) ? state.lastAgent : agents[0].id;

  if (sessionId) {
    if (!state.chat || state.chat.sessionId !== sessionId) {
      const [session, runs] = await Promise.all([
        getJson(`/sessions/${encodeURIComponent(sessionId)}`, { type: "agent" }),
        getJson(`/sessions/${encodeURIComponent(sessionId)}/runs`, { type: "agent" }),
      ]);
      // Child runs (members of a team) belong to their parent, not to the conversation
      const messages = runs.filter((run) => !run.parent_run_id).flatMap(runToMessages);
      state.chat = { ...newChat(session.agent_id), sessionId, messages };
      state.chat.contextTokens = [...messages].reverse().find((m) => m.contextTokens)?.contextTokens || 0;
      const running = messages.find((m) => m.resume);
      if (running) {
        renderChat(state.chat);
        resumeReply(state.chat, running); // not awaited: the page is drawn, the stream fills it
        return;
      }
    }
  } else if (!state.chat || state.chat.sessionId) {
    state.chat = newChat(defaultAgent);
  }
  renderChat(state.chat);
}

function greeting() {
  const hour = new Date().getHours();
  const part = hour < 5 ? "夜深了" : hour < 11 ? "早上好" : hour < 13 ? "中午好" : hour < 18 ? "下午好" : "晚上好";
  return `${part}，管理员`;
}

function renderChat(chat) {
  const page = pageEl();
  page.className = "page";

  const list = h("div", { class: "messages" }, chat.messages.map(messageEl));
  const scroller = h("div", { class: "chat-scroll" }, h("div", { class: "column" }, list));
  const nearBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120;
  const scrollDown = (force) => {
    if (force || nearBottom()) scroller.scrollTop = scroller.scrollHeight;
  };

  const input = h("textarea", { rows: 1, placeholder: `给 ${agentName(chat.agentId)} 发送消息` });
  const agentMenu = (state.agents || []).length > 1 ? agentPicker(chat) : null;
  const modeMenu = modePicker(chat);
  const modelMenu = modelPicker(chat);
  let meter = contextMeter(chat);
  const send = h("button", { class: "send", type: "submit" });
  const form = h(
    "form",
    { class: "composer" },
    input,
    h("div", { class: "composer-row" }, agentMenu?.root || "", h("span", { class: "spacer" }), send)
  );
  const footer = h(
    "div",
    { class: "composer-footer" },
    modeMenu?.root || "",
    h("span", { class: "spacer" }),
    modelMenu?.root || "",
    meter || ""
  );
  const composer = h("div", { class: "composer-wrap" }, h("div", { class: "column" }, form, footer));
  const hero = h(
    "div",
    { class: "column hero" },
    h("h1", {}, h("span", { class: "greet-mark" }, icon("spark")), greeting()),
    h("p", {}, `${agentName(chat.agentId)} 可以调用已加载的插件，帮你查询和处理运维任务`)
  );

  const root = h("div", { class: "chat" });
  const layout = () => {
    const empty = !chat.messages.length;
    root.classList.toggle("empty", empty);
    root.replaceChildren(...(empty ? [hero, composer] : [scroller, composer]));
  };

  const syncComposer = () => {
    send.replaceChildren(icon(chat.busy ? "stop" : "send"));
    send.title = chat.busy ? "停止生成" : "发送";
    send.disabled = !chat.busy && !input.value.trim();
    for (const menu of [agentMenu, modeMenu, modelMenu]) if (menu) menu.button.disabled = chat.busy;
  };
  const autosize = () => {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 220)}px`;
  };

  input.addEventListener("input", () => {
    autosize();
    syncComposer();
  });
  input.addEventListener("keydown", (event) => {
    // isComposing: Enter that confirms a Chinese IME candidate must not send
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!chat.busy) form.requestSubmit();
    }
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (chat.busy) return stopRun(chat);
    const prompt = input.value.trim();
    if (!prompt) return;
    input.value = "";
    autosize();
    sendMessage(chat, prompt);
  });

  // The view a running reply draws into: replaced each time the chat is shown again
  const refreshFooter = () => {
    const next = contextMeter(chat);
    if (meter && next) meter.replaceWith(next);
    meter = next;
  };
  chat.view = { list, layout, scrollDown, syncComposer, refreshFooter };
  layout();
  syncComposer();
  page.replaceChildren(root);
  scrollDown(true);
  input.focus();
}

// A button with a menu that opens upward. items: [{ value, title, desc?, tag? }]
function dropdown({ label, title, items, current, onSelect, align = "left", heading }) {
  const menu = h("div", { class: `pop-menu ${align}`, hidden: true });
  if (heading) menu.append(h("div", { class: "pop-title" }, heading));
  for (const item of items) {
    menu.append(
      h(
        "button",
        {
          type: "button",
          class: `pop-item${item.value === current ? " active" : ""}`,
          onclick: () => {
            menu.hidden = true;
            if (item.value !== current) onSelect(item.value);
          },
        },
        h(
          "span",
          { class: "pop-text" },
          h("span", { class: "pop-name" }, item.title, item.tag ? h("span", { class: "pop-tag" }, item.tag) : ""),
          item.desc ? h("span", { class: "pop-desc" }, item.desc) : ""
        ),
        h("span", { class: "pop-check" }, item.value === current ? icon("check") : "")
      )
    );
  }
  const button = h(
    "button",
    {
      type: "button",
      class: "pop-button",
      title,
      onclick: (event) => {
        event.stopPropagation();
        for (const other of document.querySelectorAll(".pop-menu")) if (other !== menu) other.hidden = true;
        menu.hidden = !menu.hidden;
      },
    },
    label,
    icon("chevron")
  );
  return { root: h("div", { class: "pop" }, menu, button), button };
}

function agentPicker(chat) {
  return dropdown({
    label: agentName(chat.agentId),
    title: "选择智能体",
    heading: "智能体",
    current: chat.agentId,
    items: state.agents.map((agent) => ({ value: agent.id, title: agent.name || agent.id, desc: agent.description })),
    onSelect: (agentId) => {
      state.lastAgent = agentId;
      if (chat.messages.length) {
        // Another agent means another conversation
        state.chat = newChat(agentId);
        if (location.hash === "#/chat") route();
        else location.hash = "#/chat";
      } else {
        chat.agentId = agentId;
        renderChat(chat);
      }
    },
  });
}

function modePicker(chat) {
  const current = modeFor(chat.agentId);
  if (!current) return null;
  const writing = state.models.writing_tools || [];
  return dropdown({
    label: h("span", { class: `mode-label mode-${current}` }, icon("shield"), MODES[current]?.title || current),
    title: writing.length ? `会改动资源的工具：${writing.join("、")}` : "当前插件没有会改动资源的工具",
    heading: "权限",
    current,
    items: state.models.modes.map((mode) => ({ value: mode, title: MODES[mode]?.title || mode, desc: MODES[mode]?.desc })),
    onSelect: (mode) => {
      state.mode = mode;
      localStorage.setItem(MODE_STORAGE, mode);
      renderChat(chat);
    },
  });
}

function modelPicker(chat) {
  const current = modelFor(chat.agentId);
  if (!current) return null;
  const { models, default: fallback } = state.models;
  return dropdown({
    label: current,
    title: "选择模型",
    heading: "模型",
    align: "right",
    current,
    items: models.map((id) => ({ value: id, title: id, tag: id === fallback ? "默认" : "" })),
    onSelect: (model) => {
      state.model = model;
      localStorage.setItem(MODEL_STORAGE, model);
      renderChat(chat);
    },
  });
}

// Ring showing how much of the context window the conversation's last request used
function contextMeter(chat) {
  const windowSize = state.models?.context_window;
  if (!windowSize || !modelFor(chat.agentId)) return null;
  const used = chat.contextTokens || 0;
  const percent = Math.min(100, Math.round((used / windowSize) * 100));
  const r = 6;
  const length = 2 * Math.PI * r;
  const ring = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  ring.setAttribute("width", "16");
  ring.setAttribute("height", "16");
  ring.setAttribute("viewBox", "0 0 16 16");
  ring.innerHTML = `<circle cx="8" cy="8" r="${r}" fill="none" stroke="currentColor" stroke-opacity="0.25" stroke-width="2"/><circle cx="8" cy="8" r="${r}" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-dasharray="${(length * percent) / 100} ${length}" transform="rotate(-90 8 8)"/>`;
  return h(
    "span",
    {
      class: `context-meter${percent >= 80 ? " high" : ""}`,
      title: `上下文已用 ${formatTokens(used)} / ${formatTokens(windowSize)} tokens`,
    },
    ring,
    `${percent}%`
  );
}

// Show a run that is still going on the server: replay its events and follow it live
async function resumeReply(chat, reply) {
  Object.assign(reply, { content: "", tools: [], reasoning: "", live: true, resume: false, status: "后台仍在生成..." });
  await runReply(chat, reply, (signal) => streamResume(chat.agentId, reply.runId, chat.sessionId, signal));
}

function stopRun(chat) {
  chat.controller?.abort();
  if (chat.runId) {
    const path = `/agents/${encodeURIComponent(chat.agentId)}/runs/${encodeURIComponent(chat.runId)}/cancel`;
    api(path, { method: "POST" }).catch(() => {});
  }
}

async function sendMessage(chat, prompt) {
  const userMessage = { role: "user", content: prompt };
  const reply = { role: "assistant", content: "", tools: [], reasoning: "", live: true, status: "思考中..." };
  chat.messages.push(userMessage, reply);
  chat.view.layout();
  chat.view.list.append(messageEl(userMessage));
  const options = runOptions(chat.agentId);
  await runReply(chat, reply, (signal) => streamRun(chat.agentId, prompt, chat.sessionId, signal, options));
}

// Run or skip the tool calls a paused reply is waiting on, and stream the rest of it
async function continueRun(chat, reply, confirmed) {
  const tools = reply.pending.map((tool) => ({ ...tool, confirmed }));
  const decided = reply.pending;
  reply.pending = null;
  reply.live = true;
  reply.status = confirmed ? `正在执行 ${decided.map((tool) => tool.tool_name).join("、")}...` : "思考中...";
  if (!confirmed) for (const tool of decided) upsertTool(reply.tools, { ...tool, confirmed: false });
  if (reply.content) reply.content += "\n\n";
  const model = modelFor(chat.agentId);
  await runReply(chat, reply, (signal) => streamContinue(chat.agentId, reply.runId, chat.sessionId, tools, signal, model));
}

async function runReply(chat, reply, start) {
  const view = () => chat.view;
  chat.busy = true;
  chat.controller = new AbortController();
  chat.runId = reply.runId || null;
  state.lastAgent = chat.agentId;

  if (!reply.el?.isConnected) view().list.append(messageEl(reply));
  view().syncComposer();
  view().scrollDown(true);

  // Redraw the reply at most once per frame. It redraws whichever element is on
  // screen for it now, so leaving the page and coming back keeps the stream visible.
  let frame = 0;
  const draw = () => {
    frame = 0;
    if (!reply.el?.isConnected) return;
    const next = aiEl(reply);
    reply.el.replaceWith(next);
    reply.el = next;
    view().scrollDown();
  };
  const redraw = () => {
    if (!frame) frame = requestAnimationFrame(draw);
  };
  redraw();
  let thinkStart = 0;
  const endThinking = () => {
    if (thinkStart && reply.reasoningSeconds === undefined) {
      reply.reasoningSeconds = Math.max(1, Math.round((Date.now() - thinkStart) / 1000));
    }
  };

  try {
    for await (const [name, data] of start(chat.controller.signal)) {
      if (name === "RunStarted") {
        chat.runId = reply.runId = data.run_id;
        if (!chat.sessionId) {
          chat.sessionId = data.session_id;
          if (state.chat === chat) history.replaceState(null, "", `#/c/${encodeURIComponent(chat.sessionId)}`);
        }
      } else if (name === "RunContent") {
        if (data.reasoning_content) {
          thinkStart ||= Date.now();
          reply.reasoning += data.reasoning_content;
        }
        if (typeof data.content === "string" && data.content) {
          endThinking();
          reply.content = stripPauseText(reply.content + data.content);
          reply.status = "";
        }
        redraw();
      } else if (name === "ToolCallStarted") {
        endThinking();
        reply.status = `正在调用工具 ${(data.tool || {}).tool_name || ""}...`;
        redraw();
      } else if (name === "ToolCallCompleted" && data.tool) {
        upsertTool(reply.tools, data.tool);
        reply.status = "思考中...";
        redraw();
      } else if (name === "RunPaused") {
        reply.pending = pendingTools(data.tools);
        // The placeholder text agno streams while pausing is not part of the answer
        reply.content = stripPauseText(reply.content);
      } else if (name === "RunCompleted") {
        if (!reply.content && data.content !== null && data.content !== undefined) {
          reply.content = typeof data.content === "string" ? data.content : JSON.stringify(data.content);
        }
        if (data.metrics) chat.contextTokens = contextTokens(data.metrics) || chat.contextTokens;
      } else if (name === "ModelRequestCompleted") {
        const used = (data.input_tokens || 0) + (data.output_tokens || 0);
        if (used) chat.contextTokens = used;
      } else if (name === "CompactionStarted") {
        reply.status = "正在压缩上下文...";
        redraw();
      } else if (name === "CompactionCompleted") {
        const before = formatTokens(data.tokens_before || 0);
        const after = formatTokens(data.tokens_after || 0);
        reply.notes = [...(reply.notes || []), `已压缩上下文：较早的 ${data.messages_compacted || 0} 条消息折叠为摘要（${before} → ${after} tokens）`];
        reply.status = "思考中...";
        redraw();
      } else if (name === "error" && data.error) {
        reply.error = data.error;
      } else if (name === "RunError") {
        reply.error = data.content || "运行失败";
      } else if (name === "RunCancelled") {
        reply.stopped = true;
      }
    }
  } catch (error) {
    if (error.name === "AbortError") reply.stopped = true;
    else reply.error = error.message;
  }

  endThinking();
  reply.live = false;
  chat.busy = false;
  chat.controller = null;
  cancelAnimationFrame(frame);
  draw();
  // Re-render the composer so the context meter shows the new total
  if (view().list.isConnected && state.chat === chat) view().refreshFooter?.();
  if (view().list.isConnected) view().syncComposer();
  refreshHistory();
}

// ---------------------------------------------------------------------------
// Admin pages
// ---------------------------------------------------------------------------

async function sessionsPage(params) {
  const agents = await loadAgents();
  const agentId = params.get("agent") || "";
  const page = Math.max(1, Number(params.get("page")) || 1);
  const go = (agent, number) => (location.hash = `#/sessions?agent=${encodeURIComponent(agent)}&page=${number}`);

  const result = await getJson("/sessions", {
    type: "agent",
    component_id: agentId,
    page,
    limit: 20,
    sort_by: "updated_at",
    sort_order: "desc",
  });
  const sessions = result.data || [];
  const meta = result.meta || {};
  const totalPages = meta.total_pages || 1;

  const filter = h(
    "select",
    { onchange: () => go(filter.value, 1) },
    h("option", { value: "" }, "全部 Agent"),
    agents.map((agent) => h("option", { value: agent.id, selected: agent.id === agentId }, agent.name || agent.id))
  );
  const table = sessions.length
    ? h(
        "table",
        { class: "rows" },
        h("thead", {}, h("tr", {}, ["会话", "Agent", "更新时间", "Token"].map((title) => h("th", {}, title)))),
        h(
          "tbody",
          {},
          sessions.map((session) =>
            h(
              "tr",
              { class: "clickable", onclick: () => (location.hash = `#/c/${encodeURIComponent(session.session_id)}`) },
              h("td", {}, cleanTitle(session.session_name) || session.session_id),
              h("td", {}, agentName(session.agent_id)),
              h("td", {}, fmtTime(session.updated_at)),
              h("td", {}, (session.metrics || {}).total_tokens ?? "")
            )
          )
        )
      )
    : h("p", { class: "muted" }, "没有会话");

  setPage(
    h("div", { class: "toolbar" }, h("h2", {}, "会话记录"), h("span", { class: "spacer" }), filter),
    h("p", { class: "muted" }, "点击一行在对话页打开"),
    table,
    h(
      "div",
      { class: "pager" },
      h("button", { disabled: page <= 1, onclick: () => go(agentId, page - 1) }, "上一页"),
      h("span", { class: "muted" }, `共 ${meta.total_count ?? sessions.length} 个会话，第 ${page}/${totalPages} 页`),
      h("button", { disabled: page >= totalPages, onclick: () => go(agentId, page + 1) }, "下一页")
    )
  );
}

async function pluginsPage() {
  const plugins = await getJson("/admin/plugins");
  const labels = { loaded: ["已加载", "ok"], failed: ["加载失败", "bad"], missing: ["未找到", "warn"], disabled: ["已停用", "warn"] };
  const describe = (plugin) => {
    if (plugin.status === "failed") return "加载失败，展开查看错误";
    if (plugin.status === "missing") return "PLUGINS 里启用了，但 plugins/ 下没有这个目录";
    const parts = [];
    if (plugin.tools.length) parts.push(`${plugin.tools.length} 个工具：${plugin.tools.map((tool) => tool.name).join("、")}`);
    if (plugin.agents.length) parts.push(`${plugin.agents.length} 个 Agent`);
    return parts.join("，") || "没有提供工具";
  };
  const rows = plugins.map((plugin) => {
    const [label, tone] = labels[plugin.status] || [plugin.status, "warn"];
    return h(
      "details",
      { class: "plugin" },
      h(
        "summary",
        {},
        h("div", { class: "plugin-icon" }, icon(plugin.agents.length && !plugin.tools.length ? "spark" : "puzzle")),
        h(
          "div",
          { class: "plugin-main" },
          h("div", { class: "plugin-name" }, plugin.name, h("span", { class: `badge ${tone}` }, label)),
          h("div", { class: "plugin-desc" }, describe(plugin))
        ),
        h("span", { class: "chev" }, icon("chevron"))
      ),
      h(
        "div",
        { class: "plugin-detail" },
        plugin.tools.length > 0 &&
          h(
            "table",
            { class: "rows" },
            h("thead", {}, h("tr", {}, h("th", {}, "工具"), h("th", {}, "说明"))),
            h(
              "tbody",
              {},
              plugin.tools.map((tool) =>
                h(
                  "tr",
                  {},
                  h("td", {}, h("code", {}, tool.name), tool.writes ? h("span", { class: "badge warn" }, "会改动") : ""),
                  h("td", {}, tool.description)
                )
              )
            )
          ),
        plugin.agents.length > 0 && h("p", {}, "提供的 Agent：", plugin.agents.map((agent) => h("code", {}, agent))),
        plugin.error && h("pre", { class: "error-detail" }, plugin.error)
      )
    );
  });
  setPage(
    h(
      "div",
      { class: "page-head" },
      h("div", {}, h("h2", {}, "插件"), h("p", {}, "插件放在 server/plugins/ 下，服务启动时加载")),
      h("span", { class: "spacer" }),
      h("button", { onclick: () => route() }, icon("refresh"), "刷新"),
      addPluginMenu() // market.js
    ),
    marketTabs("plugins"), // market.js
    h("div", { class: "section-label" }, `已安装（${plugins.length}）`),
    plugins.length
      ? h("div", { class: "plugin-list" }, rows)
      : h("p", { class: "muted" }, "还没有插件。在 server/plugins/ 下新建一个目录（可以复制 hello），然后重启 agno 服务。"),
    h("p", { class: "muted" }, "新增或修改插件后执行 docker compose restart agno，再点刷新。")
  );
}

async function statusPage() {
  const [health, status, agents] = await Promise.all([getJson("/health"), getJson("/admin/status"), loadAgents()]);
  const metric = (label, value) =>
    h("div", { class: "metric" }, h("div", { class: "muted" }, label), h("div", { class: "value" }, value));
  setPage(
    h("h2", {}, "系统状态"),
    h(
      "div",
      { class: "metrics" },
      metric("服务状态", health.status === "ok" ? "正常" : String(health.status)),
      metric("agno 版本", status.agno_version),
      metric("已加载插件", status.plugins.loaded),
      metric("加载失败的插件", status.plugins.failed)
    ),
    h(
      "section",
      { class: "card" },
      h("h3", {}, "运行信息"),
      h("p", {}, "启动时间：", fmtTime(status.started_at)),
      h("p", {}, "模型接口：", h("code", {}, status.model.base_url || "")),
      h("p", {}, "模型：", h("code", {}, (status.model.ids || [status.model.id]).filter(Boolean).join("、") || "")),
      h(
        "p",
        {},
        `数据库：${status.database.type}，`,
        h("code", {}, status.database.file),
        `，${fmtBytes(status.database.size_bytes)}`
      )
    ),
    h(
      "section",
      { class: "card" },
      h("h3", {}, "Agent"),
      h(
        "table",
        { class: "rows" },
        h("thead", {}, h("tr", {}, h("th", {}, "ID"), h("th", {}, "名称"))),
        h(
          "tbody",
          {},
          agents.map((agent) => h("tr", {}, h("td", {}, h("code", {}, agent.id)), h("td", {}, agent.name || "")))
        )
      )
    )
  );
}

// ---------------------------------------------------------------------------
// Routing, sidebar and login
// ---------------------------------------------------------------------------

const shell = () => document.getElementById("shell");
const isNarrow = () => window.matchMedia("(max-width: 768px)").matches;

async function route() {
  const [path, query] = (location.hash.slice(1) || "/chat").split("?");
  const parts = path.split("/").filter(Boolean);
  const params = new URLSearchParams(query || "");
  document.querySelectorAll(".nav a").forEach((link) => link.classList.toggle("active", link.dataset.page === (parts[0] === "market" ? "plugins" : parts[0])));
  document.getElementById("user-menu").hidden = true;
  renderHistory();
  if (isNarrow()) shell().classList.remove("open");

  try {
    if (parts[0] === "c" && parts[1]) await chatPage(decodeURIComponent(parts[1]));
    else if (parts[0] === "sessions") await sessionsPage(params);
    else if (parts[0] === "plugins") await pluginsPage();
    else if (parts[0] === "market") await marketPage(params); // market.js
    else if (parts[0] === "schedules") await schedulesPage(); // automation.js
    else if (parts[0] === "webhooks") await webhooksPage(); // automation.js
    else if (parts[0] === "mcp") await mcpPage(); // automation.js
    else if (parts[0] === "status") await statusPage();
    else await chatPage(null);
  } catch (error) {
    if (error instanceof ApiError && /访问密钥/.test(error.message)) return logout(error.message);
    setPage(errorBox(error.message));
  }
}

function startNewChat() {
  state.chat = null;
  if (location.hash === "#/chat") route();
  else location.hash = "#/chat";
}

function toggleSidebar(open) {
  if (isNarrow()) shell().classList.toggle("open", open);
  else shell().classList.toggle("collapsed", !open);
}

function showLogin(message) {
  shell().hidden = true;
  document.getElementById("login").hidden = false;
  const errorEl = document.getElementById("login-error");
  errorEl.textContent = message || "";
  errorEl.hidden = !message;
  document.getElementById("login-key").focus();
}

function logout(message) {
  state.chat?.controller?.abort();
  Object.assign(state, { key: null, agents: null, models: null, chat: null, history: [] });
  sessionStorage.removeItem(KEY_STORAGE);
  showLogin(message);
}

function showConsole() {
  document.getElementById("login").hidden = true;
  shell().hidden = false;
  refreshHistory();
  route();
}

document.querySelectorAll("[data-icon]").forEach((element) => element.prepend(icon(element.dataset.icon)));

document.getElementById("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = document.getElementById("login-key");
  state.key = input.value.trim();
  try {
    await getJson("/config"); // requires a valid key
  } catch (error) {
    return showLogin(/访问密钥/.test(error.message) ? "访问密钥不正确" : error.message);
  }
  sessionStorage.setItem(KEY_STORAGE, state.key);
  input.value = "";
  showConsole();
});

document.getElementById("logout").addEventListener("click", () => logout());
document.getElementById("new-chat").addEventListener("click", startNewChat);
document.getElementById("topbar-new").addEventListener("click", startNewChat);
document.getElementById("search-toggle").addEventListener("click", () => {
  const box = document.getElementById("history-search");
  box.hidden = !box.hidden;
  box.value = "";
  renderHistory();
  if (!box.hidden) box.focus();
});
document.getElementById("history-search").addEventListener("input", renderHistory);
document.getElementById("user-button").addEventListener("click", (event) => {
  event.stopPropagation();
  const menu = document.getElementById("user-menu");
  menu.hidden = !menu.hidden;
});
document.addEventListener("click", (event) => {
  const menu = document.getElementById("user-menu");
  if (!menu.hidden && !menu.contains(event.target)) menu.hidden = true;
  for (const models of document.querySelectorAll(".pop-menu:not([hidden])")) {
    if (!models.contains(event.target)) models.hidden = true;
  }
});
document.getElementById("collapse").addEventListener("click", () => toggleSidebar(false));
document.getElementById("expand").addEventListener("click", () => toggleSidebar(true));
document.getElementById("backdrop").addEventListener("click", () => toggleSidebar(false));
window.addEventListener("hashchange", () => state.key && route());

if (state.key) showConsole();
else showLogin();
