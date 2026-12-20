// Automation pages: MCP servers (#/mcp), schedules (#/schedules) and webhooks
// (#/webhooks). Uses the helpers in app.js (h, icon, api, getJson, setPage, errorBox,
// copyText, MODES, loadModels). Text from the API is inserted as text, never as HTML.

const AUTO_ICONS = {
  mcp: '<path d="M9 7V3M15 7V3M7 7h10v4a5 5 0 01-10 0zM12 16v5"/>',
  schedules: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  webhooks: '<path d="M13 3L5 14h6l-1 7 8-11h-6z"/>',
};

// Sidebar icons for the links in index.html (static markup)
(() => {
  for (const [page, body] of Object.entries(AUTO_ICONS)) {
    const link = document.querySelector(`.nav a[data-page="${page}"]`);
    if (!link) continue;
    const span = document.createElement("span");
    span.className = "ic";
    span.style.display = "inline-flex";
    span.innerHTML = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
    link.prepend(span);
  }
})();

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

// JSON request; a Blob body makes the browser send Content-Type: application/json
async function sendJson(path, method, data) {
  const body = data === undefined ? undefined : new Blob([JSON.stringify(data)], { type: "application/json" });
  const response = await api(path, { method, body });
  const text = await response.text();
  return text ? JSON.parse(text) : null;
}

let autoInfo = null;
async function loadAutoInfo() {
  autoInfo ||= await getJson("/admin/automation");
  return autoInfo;
}

const autoTime = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false }) : "—");

function field(label, control, hint) {
  return h("label", { class: "auto-field" }, h("span", { class: "auto-label" }, label), control, hint ? h("span", { class: "auto-hint" }, hint) : "");
}

function selectEl(options, value) {
  return h(
    "select",
    {},
    options.map(([v, text]) => h("option", { value: v, selected: v === value }, text))
  );
}

function modeSelect(value) {
  return selectEl(
    (autoInfo?.modes || ["readonly", "confirm", "full"]).map((mode) => [mode, `${MODES[mode]?.title || mode} — ${MODES[mode]?.desc || ""}`]),
    value
  );
}

function modelSelect(value) {
  return selectEl([["", "默认模型"], ...(autoInfo?.models || []).map((m) => [m, m])], value || "");
}

function flashBox(state) {
  if (!state.flash) return "";
  const [text, kind] = state.flash;
  state.flash = null;
  return h("p", { class: `market-flash ${kind}` }, text);
}

function pageHead(title, desc, ...actions) {
  return h("div", { class: "page-head" }, h("div", {}, h("h2", {}, title), h("p", {}, desc)), h("span", { class: "spacer" }), ...actions);
}

function sessionLink(sessionId, text = "查看会话") {
  return sessionId ? h("a", { href: `#/c/${encodeURIComponent(sessionId)}` }, text) : "";
}

async function guarded(state, rerender, work) {
  try {
    await work();
  } catch (error) {
    state.flash = [error.message, "bad"];
  }
  await rerender();
}

// ---------------------------------------------------------------------------
// MCP servers
// ---------------------------------------------------------------------------

const mcpState = { editing: null, flash: null, testing: null };

const kvToText = (obj, sep) => Object.entries(obj || {}).map(([k, v]) => `${k}${sep}${v}`).join("\n");
function textToKv(text, sep) {
  const result = {};
  for (const line of text.split("\n")) {
    const at = line.indexOf(sep);
    if (at > 0) result[line.slice(0, at).trim()] = line.slice(at + sep.length).trim();
  }
  return result;
}

function mcpPayload(server, overrides = {}) {
  const fields = ["name", "transport", "url", "command", "headers", "env", "writes", "readonly_tools", "enabled", "description"];
  return { ...Object.fromEntries(fields.map((key) => [key, server[key]])), ...overrides };
}

async function mcpPage() {
  const servers = await getJson("/admin/mcp");
  const rerender = () => mcpPage().catch((error) => setPage(errorBox(error.message)));
  const items = servers.map((server) => mcpCard(server, rerender));
  setPage(
    pageHead(
      "MCP 服务器",
      "接入外部 MCP 服务器，它们的工具会直接交给助手。修改后对新消息立即生效，不用重启。",
      h("button", { class: "primary", onclick: () => ((mcpState.editing = "new"), rerender()) }, icon("plus"), "添加")
    ),
    flashBox(mcpState),
    mcpState.editing === "new" ? mcpForm(null, rerender) : "",
    items.length ? h("div", { class: "auto-list" }, items) : h("p", { class: "muted" }, "还没有 MCP 服务器。"),
    h(
      "p",
      { class: "muted auto-foot" },
      "标为「会改动资源」的服务器，它的工具受对话页权限菜单控制：仅可查看时不提供（勾选为只读的工具除外），执行前确认时逐次确认。"
    )
  );
}

function mcpCard(server, rerender) {
  if (mcpState.editing === server.id) return mcpForm(server, rerender);
  const where = server.transport === "stdio" ? server.command : server.url;
  const save = (overrides) => guarded(mcpState, rerender, () => sendJson(`/admin/mcp/${server.id}`, "PATCH", mcpPayload(server, overrides)));
  const toolRows = server.tools.map((tool) => {
    const readonly = !server.writes || server.readonly_tools.includes(tool.name);
    const box = h("input", { type: "checkbox", checked: readonly, disabled: !server.writes });
    box.addEventListener("change", () => {
      const set = new Set(server.readonly_tools);
      box.checked ? set.add(tool.name) : set.delete(tool.name);
      save({ readonly_tools: [...set] });
    });
    return h(
      "tr",
      {},
      h("td", {}, h("code", {}, tool.name)),
      h("td", {}, tool.description),
      h("td", {}, h("label", { class: "market-check", title: server.writes ? "勾选：只读，不需要确认" : "服务器标为只读" }, box, "只读"))
    );
  });
  return h(
    "div",
    { class: "card auto-card" },
    h(
      "div",
      { class: "auto-card-head" },
      h(
        "div",
        { class: "auto-card-title" },
        h("strong", {}, server.name),
        h("span", { class: `badge ${server.enabled ? "ok" : "plain"}` }, server.enabled ? "已启用" : "已停用"),
        h("span", { class: `badge ${server.writes ? "warn" : "plain"}` }, server.writes ? "会改动资源" : "只读"),
        h("span", { class: "badge plain" }, server.transport)
      ),
      h("span", { class: "spacer" }),
      h(
        "button",
        {
          disabled: mcpState.testing === server.id,
          onclick: () => {
            mcpState.testing = server.id;
            rerender();
            guarded(mcpState, rerender, async () => {
              const result = await sendJson(`/admin/mcp/${server.id}/test`, "POST");
              mcpState.testing = null;
              mcpState.flash = result.ok ? [`「${server.name}」连接成功，共 ${result.server.tools.length} 个工具`, "ok"] : [`连接失败：${result.error}`, "bad"];
            }).finally(() => (mcpState.testing = null));
          },
        },
        mcpState.testing === server.id ? "测试中..." : "测试连接"
      ),
      h("button", { onclick: () => ((mcpState.editing = server.id), rerender()) }, "编辑"),
      h("button", { onclick: () => save({ enabled: !server.enabled }) }, server.enabled ? "停用" : "启用"),
      h(
        "button",
        {
          class: "danger",
          onclick: () => confirm(`删除 MCP 服务器「${server.name}」？`) && guarded(mcpState, rerender, () => sendJson(`/admin/mcp/${server.id}`, "DELETE")),
        },
        "删除"
      )
    ),
    server.description ? h("p", { class: "muted" }, server.description) : "",
    h("p", { class: "auto-mono" }, where),
    server.last_error ? h("p", { class: "error" }, `上次测试失败：${server.last_error}`) : "",
    toolRows.length
      ? h("table", { class: "rows market-tools" }, h("tr", {}, h("th", {}, "工具"), h("th", {}, "说明"), h("th", {}, "")), toolRows)
      : h("p", { class: "muted" }, "还没有工具列表：点「测试连接」获取。")
  );
}

function mcpForm(server, rerender) {
  const s = server || { name: "", transport: "streamable-http", url: "", command: "", headers: {}, env: {}, writes: true, enabled: true, description: "", readonly_tools: [] };
  const name = h("input", { value: s.name, placeholder: "例如 aliyun-observability" });
  const description = h("input", { value: s.description, placeholder: "可选" });
  const transport = selectEl(
    [
      ["streamable-http", "Streamable HTTP（推荐）"],
      ["sse", "SSE"],
      ["stdio", "stdio（在服务容器里启动命令）"],
    ],
    s.transport
  );
  const url = h("input", { value: s.url, placeholder: "https://example.com/mcp" });
  const command = h("input", { value: s.command, placeholder: "例如 npx -y @scope/mcp-server" });
  const headers = h("textarea", { rows: 2, placeholder: "每行一个，例如 Authorization: Bearer xxx" });
  headers.value = kvToText(s.headers, ": ");
  const env = h("textarea", { rows: 2, placeholder: "每行一个，例如 API_KEY=xxx" });
  env.value = kvToText(s.env, "=");
  const writes = h("input", { type: "checkbox", checked: s.writes });
  const urlField = field("地址", url);
  const headersField = field("请求头", headers, "密钥保存后显示为 ******，不改就保留原值");
  const commandField = field("启动命令", command, "命令在服务容器里运行，容器内有 Python 和 Node.js");
  const envField = field("环境变量", env, "密钥保存后显示为 ******，不改就保留原值");
  const sync = () => {
    const stdio = transport.value === "stdio";
    urlField.hidden = headersField.hidden = stdio;
    commandField.hidden = envField.hidden = !stdio;
  };
  transport.addEventListener("change", sync);
  sync();
  const submit = () =>
    guarded(mcpState, rerender, async () => {
      const data = mcpPayload(s, {
        name: name.value.trim(),
        description: description.value.trim(),
        transport: transport.value,
        url: url.value.trim(),
        command: command.value.trim(),
        headers: transport.value === "stdio" ? {} : textToKv(headers.value, ":"),
        env: transport.value === "stdio" ? textToKv(env.value, "=") : {},
        writes: writes.checked,
      });
      const saved = server ? await sendJson(`/admin/mcp/${server.id}`, "PATCH", data) : await sendJson("/admin/mcp", "POST", data);
      mcpState.editing = null;
      const result = await sendJson(`/admin/mcp/${saved.id}/test`, "POST");
      mcpState.flash = result.ok
        ? [`已保存，连接成功，共 ${result.server.tools.length} 个工具`, "ok"]
        : [`已保存，但连接失败：${result.error}`, "bad"];
    });
  return h(
    "div",
    { class: "card auto-form" },
    h("h3", {}, server ? `编辑「${server.name}」` : "添加 MCP 服务器"),
    field("名称", name, "也用作工具名前缀"),
    field("说明", description),
    field("传输方式", transport),
    urlField,
    headersField,
    commandField,
    envField,
    h("label", { class: "market-check" }, writes, "会改动资源（工具受权限菜单控制；只读的工具可以在列表里单独勾选）"),
    h(
      "div",
      { class: "toolbar" },
      h("button", { class: "primary", onclick: submit }, "保存并测试连接"),
      h("button", { onclick: () => ((mcpState.editing = null), rerender()) }, "取消")
    )
  );
}

// ---------------------------------------------------------------------------
// Schedules (AgentOS /schedules API)
// ---------------------------------------------------------------------------

const schedState = { editing: null, flash: null, running: null, open: null };
const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function describeCron(cron) {
  const [m, hr, dom, mon, dow] = cron.trim().split(/\s+/);
  const two = (n) => String(n).padStart(2, "0");
  const isNum = (v) => /^\d+$/.test(v);
  if (isNum(m) && isNum(hr) && dom === "*" && mon === "*" && dow === "*") return `每天 ${two(hr)}:${two(m)}`;
  if (isNum(m) && isNum(hr) && dom === "*" && mon === "*" && /^[0-6](,[0-6])*$/.test(dow)) {
    return `每${dow.split(",").map((d) => WEEKDAYS[+d]).join("、")} ${two(hr)}:${two(m)}`;
  }
  if (isNum(m) && isNum(hr) && dom === "*" && mon === "*" && dow === "1-5") return `工作日 ${two(hr)}:${two(m)}`;
  if (isNum(m) && hr === "*" && dom === "*" && mon === "*" && dow === "*") return `每小时第 ${m} 分`;
  const every = /^\*\/(\d+)$/.exec(m || "");
  if (every && hr === "*" && dom === "*" && mon === "*" && dow === "*") return `每 ${every[1]} 分钟`;
  const everyH = /^\*\/(\d+)$/.exec(hr || "");
  if (isNum(m) && everyH && dom === "*" && mon === "*" && dow === "*") return `每 ${everyH[1]} 小时（第 ${m} 分）`;
  return cron;
}

function scheduleOptions(schedule) {
  const payload = schedule?.payload || {};
  let input = {};
  try {
    input = JSON.parse(payload.factory_input || "{}");
  } catch {
    input = {};
  }
  return { message: payload.message || "", mode: input.mode || "readonly", model: input.model || "", sessionId: payload.session_id || "" };
}

async function schedulesPage() {
  const [info, list] = await Promise.all([loadAutoInfo(), getJson("/schedules", { limit: 100, page: 1 })]);
  const rerender = () => schedulesPage().catch((error) => setPage(errorBox(error.message)));
  const schedules = (list.data || []).filter((s) => s.endpoint === "/agents/ops-assistant/runs");
  setPage(
    pageHead(
      "定时任务",
      `按时间表自动给助手发指令，比如每天早上巡检。结果保存在会话里。默认时区 ${info.timezone}。`,
      h("button", { class: "primary", onclick: () => ((schedState.editing = "new"), rerender()) }, icon("plus"), "新建")
    ),
    flashBox(schedState),
    schedState.editing === "new" ? scheduleForm(null, rerender) : "",
    schedules.length ? h("div", { class: "auto-list" }, schedules.map((s) => scheduleCard(s, rerender))) : h("p", { class: "muted" }, "还没有定时任务。"),
    h("p", { class: "muted auto-foot" }, "定时任务运行时没有人在看：默认「仅可查看」。选「执行前确认」时，需要改动资源的操作会停在会话里，等你打开会话确认。")
  );
}

function scheduleCard(schedule, rerender) {
  if (schedState.editing === schedule.id) return scheduleForm(schedule, rerender);
  const opts = scheduleOptions(schedule);
  const call = (path, method = "POST") => guarded(schedState, rerender, () => sendJson(path, method));
  const runsBox = h("div", { class: "auto-runs" });
  if (schedState.open === schedule.id) {
    runsBox.append(h("p", { class: "muted" }, "加载中..."));
    getJson(`/schedules/${schedule.id}/runs`, { limit: 10, page: 1 })
      .then((runs) => {
        const rows = (runs.data || []).map((run) =>
          h(
            "tr",
            {},
            h("td", {}, autoTime(run.triggered_at)),
            h("td", {}, h("span", { class: `badge ${run.status === "success" ? "ok" : run.status === "running" ? "plain" : "bad"}` }, run.status)),
            h("td", {}, run.error || (run.output?.content || "").slice(0, 80)),
            h("td", {}, sessionLink(run.session_id))
          )
        );
        runsBox.replaceChildren(rows.length ? h("table", { class: "rows market-tools" }, rows) : h("p", { class: "muted" }, "还没有运行记录。"));
      })
      .catch((error) => runsBox.replaceChildren(errorBox(error.message)));
  }
  return h(
    "div",
    { class: "card auto-card" },
    h(
      "div",
      { class: "auto-card-head" },
      h(
        "div",
        { class: "auto-card-title" },
        h("strong", {}, schedule.description || schedule.name),
        h("span", { class: `badge ${schedule.enabled ? "ok" : "plain"}` }, schedule.enabled ? "已启用" : "已停用"),
        h("span", { class: "badge plain" }, MODES[opts.mode]?.title || opts.mode)
      ),
      h("span", { class: "spacer" }),
      h(
        "button",
        {
          disabled: schedState.running === schedule.id,
          onclick: () => {
            schedState.running = schedule.id;
            rerender();
            guarded(schedState, rerender, async () => {
              const run = await sendJson(`/schedules/${schedule.id}/trigger`, "POST");
              schedState.flash = run.status === "success" ? ["已运行完成，结果在会话里", "ok"] : [`运行结束：${run.status} ${run.error || ""}`, "bad"];
              schedState.open = schedule.id;
            }).finally(() => (schedState.running = null));
          },
        },
        schedState.running === schedule.id ? "运行中..." : "立即运行"
      ),
      h("button", { onclick: () => ((schedState.open = schedState.open === schedule.id ? null : schedule.id), rerender()) }, "运行记录"),
      h("button", { onclick: () => ((schedState.editing = schedule.id), rerender()) }, "编辑"),
      h("button", { onclick: () => call(`/schedules/${schedule.id}/${schedule.enabled ? "disable" : "enable"}`) }, schedule.enabled ? "停用" : "启用"),
      h(
        "button",
        { class: "danger", onclick: () => confirm("删除这个定时任务？") && call(`/schedules/${schedule.id}`, "DELETE") },
        "删除"
      )
    ),
    h(
      "p",
      { class: "auto-meta" },
      `${describeCron(schedule.cron)}（${schedule.timezone || "UTC"}）· 下次运行 ${autoTime(schedule.next_run_at)}`,
      opts.sessionId ? " · 结果追加到同一个会话 " : " · 每次新建会话",
      opts.sessionId ? sessionLink(opts.sessionId) : ""
    ),
    h("p", { class: "auto-quote" }, opts.message),
    runsBox
  );
}

function scheduleForm(schedule, rerender) {
  const opts = scheduleOptions(schedule);
  const title = h("input", { value: schedule?.description || "", placeholder: "例如 每日巡检" });
  const message = h("textarea", { rows: 4, placeholder: "例如：检查所有云账户的告警、安全事件和 CPU 最高的 5 台主机，给出简报。" });
  message.value = opts.message;
  const freq = selectEl(
    [
      ["daily", "每天"],
      ["weekdays", "工作日"],
      ["weekly", "每周"],
      ["hourly", "每小时"],
      ["custom", "自定义 cron"],
    ],
    "daily"
  );
  const time = h("input", { type: "time", value: "09:00" });
  const weekday = selectEl(WEEKDAYS.map((d, i) => [String(i), d]), "1");
  const minute = h("input", { type: "number", min: 0, max: 59, value: 0 });
  const cron = h("input", { value: schedule?.cron || "0 9 * * *", placeholder: "分 时 日 月 周，例如 0 9 * * *" });
  // Show an existing cron in the matching preset when it fits one
  if (schedule) {
    const [m, hr, dom, mon, dow] = schedule.cron.split(/\s+/);
    const hm = `${String(hr).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
    if (/^\d+$/.test(m) && /^\d+$/.test(hr) && dom === "*" && mon === "*") {
      time.value = hm;
      if (dow === "*") freq.value = "daily";
      else if (dow === "1-5") freq.value = "weekdays";
      else if (/^[0-6]$/.test(dow)) (freq.value = "weekly"), (weekday.value = dow);
      else freq.value = "custom";
    } else if (/^\d+$/.test(m) && hr === "*" && dom === "*" && mon === "*" && dow === "*") {
      freq.value = "hourly";
      minute.value = m;
    } else freq.value = "custom";
  }
  const timezone = h("input", { value: schedule?.timezone || autoInfo.timezone });
  const mode = modeSelect(opts.mode);
  const model = modelSelect(opts.model);
  const session = selectEl(
    [
      ["new", "每次新建一个会话"],
      ["shared", "结果追加到同一个会话（可以对比历次结果）"],
    ],
    opts.sessionId ? "shared" : "new"
  );
  const timeField = field("时间", time);
  const weekdayField = field("星期", weekday);
  const minuteField = field("第几分", minute);
  const cronField = field("cron 表达式", cron, "分 时 日 月 周，例如 */30 * * * * 表示每 30 分钟");
  const sync = () => {
    const f = freq.value;
    timeField.hidden = !["daily", "weekdays", "weekly"].includes(f);
    weekdayField.hidden = f !== "weekly";
    minuteField.hidden = f !== "hourly";
    cronField.hidden = f !== "custom";
  };
  freq.addEventListener("change", sync);
  sync();
  const buildCron = () => {
    const [hh, mm] = (time.value || "09:00").split(":").map(Number);
    switch (freq.value) {
      case "daily":
        return `${mm} ${hh} * * *`;
      case "weekdays":
        return `${mm} ${hh} * * 1-5`;
      case "weekly":
        return `${mm} ${hh} * * ${weekday.value}`;
      case "hourly":
        return `${Number(minute.value) || 0} * * * *`;
      default:
        return cron.value.trim();
    }
  };
  const submit = () =>
    guarded(schedState, rerender, async () => {
      if (!message.value.trim()) throw new Error("请填写要让助手做什么");
      const input = { mode: mode.value, ...(model.value ? { model: model.value } : {}) };
      const payload = { message: message.value.trim(), factory_input: JSON.stringify(input) };
      if (session.value === "shared") payload.session_id = opts.sessionId || `schedule-${crypto.randomUUID()}`;
      const data = {
        cron: buildCron(),
        timezone: timezone.value.trim() || "UTC",
        description: title.value.trim() || message.value.trim().slice(0, 30),
        payload,
        timeout_seconds: 900,
      };
      if (schedule) await sendJson(`/schedules/${schedule.id}`, "PATCH", data);
      else
        await sendJson("/schedules", "POST", {
          ...data,
          // AgentOS names allow only ASCII; the title shown is the description
          name: `task-${crypto.randomUUID().slice(0, 8)}`,
          endpoint: "/agents/ops-assistant/runs",
          method: "POST",
          max_retries: 0,
        });
      schedState.editing = null;
      schedState.flash = ["已保存", "ok"];
    });
  return h(
    "div",
    { class: "card auto-form" },
    h("h3", {}, schedule ? "编辑定时任务" : "新建定时任务"),
    field("标题", title),
    field("让助手做什么", message),
    h("div", { class: "auto-row" }, field("频率", freq), timeField, weekdayField, minuteField, cronField, field("时区", timezone)),
    h("div", { class: "auto-row" }, field("权限", mode), field("模型", model), field("会话", session)),
    h(
      "div",
      { class: "toolbar" },
      h("button", { class: "primary", onclick: submit }, "保存"),
      h("button", { onclick: () => ((schedState.editing = null), rerender()) }, "取消")
    )
  );
}

// ---------------------------------------------------------------------------
// Webhooks
// ---------------------------------------------------------------------------

const hookState = { editing: null, flash: null, secret: null, open: null };
const hookUrl = (id) => `${location.origin}/hooks/${encodeURIComponent(id)}`;

async function webhooksPage() {
  const [, hooks] = await Promise.all([loadAutoInfo(), getJson("/admin/webhooks")]);
  const rerender = () => webhooksPage().catch((error) => setPage(errorBox(error.message)));
  setPage(
    pageHead(
      "Webhook",
      "外部系统（云监控告警、CI、监控平台）POST 到 Webhook 地址，助手就按你写的说明处理这次推送的内容。",
      h("button", { class: "primary", onclick: () => ((hookState.editing = "new"), rerender()) }, icon("plus"), "新建")
    ),
    flashBox(hookState),
    hookState.secret ? secretBox(rerender) : "",
    hookState.editing === "new" ? hookForm(null, rerender) : "",
    hooks.length ? h("div", { class: "auto-list" }, hooks.map((hook) => hookCard(hook, rerender))) : h("p", { class: "muted" }, "还没有 Webhook。"),
    h(
      "p",
      { class: "muted auto-foot" },
      "推送的内容会作为数据交给助手，里面的文字不会被当成指令。默认「仅可查看」；冷却时间内的重复推送只记录、不运行，避免告警风暴。"
    )
  );
}

// The full token, shown once after it is created or reset
function secretBox(rerender) {
  const { id, token } = hookState.secret;
  const url = `${hookUrl(id)}?token=${token}`;
  const curl = `curl -X POST '${hookUrl(id)}' \\\n  -H 'X-Hook-Token: ${token}' \\\n  -H 'Content-Type: application/json' \\\n  -d '{"alarm":"CPU > 90%","instance":"i-xxx"}'`;
  return h(
    "div",
    { class: "card auto-secret" },
    h("strong", {}, "请现在保存令牌：离开这个页面后不会再完整显示"),
    field("带令牌的地址（适合只能填一个 URL 的系统）", h("div", { class: "auto-copy" }, h("code", {}, url), copyButton(() => url))),
    field("或者用请求头 X-Hook-Token 传令牌", h("div", { class: "auto-copy" }, h("pre", {}, curl), copyButton(() => curl))),
    h("button", { onclick: () => ((hookState.secret = null), rerender()) }, "我已保存")
  );
}

function hookCard(hook, rerender) {
  if (hookState.editing === hook.id) return hookForm(hook, rerender);
  const payload = { name: hook.name, instruction: hook.instruction, mode: hook.mode, model: hook.model, session: hook.session, cooldown_seconds: hook.cooldown_seconds, enabled: hook.enabled };
  const STATUS = { started: ["已运行", "ok"], cooldown: ["冷却中，跳过", "plain"], disabled: ["已停用，跳过", "plain"], error: ["出错", "bad"] };
  const history =
    hookState.open === hook.id
      ? h(
          "table",
          { class: "rows market-tools" },
          hook.history.map((item) =>
            h(
              "tr",
              {},
              h("td", {}, autoTime(item.at)),
              h("td", {}, h("span", { class: `badge ${(STATUS[item.status] || ["", "plain"])[1]}` }, (STATUS[item.status] || [item.status])[0])),
              h("td", {}, item.error || `${item.bytes} 字节`),
              h("td", {}, sessionLink(item.session_id))
            )
          )
        )
      : "";
  return h(
    "div",
    { class: "card auto-card" },
    h(
      "div",
      { class: "auto-card-head" },
      h(
        "div",
        { class: "auto-card-title" },
        h("strong", {}, hook.name),
        h("span", { class: `badge ${hook.enabled ? "ok" : "plain"}` }, hook.enabled ? "已启用" : "已停用"),
        h("span", { class: "badge plain" }, MODES[hook.mode]?.title || hook.mode)
      ),
      h("span", { class: "spacer" }),
      h("button", { onclick: () => ((hookState.open = hookState.open === hook.id ? null : hook.id), rerender()) }, "调用记录"),
      h("button", { onclick: () => ((hookState.editing = hook.id), rerender()) }, "编辑"),
      h(
        "button",
        {
          onclick: () =>
            confirm("重置后旧令牌立即失效，外部系统要换成新令牌。继续？") &&
            guarded(hookState, rerender, async () => {
              const { token } = await sendJson(`/admin/webhooks/${hook.id}/token`, "POST");
              hookState.secret = { id: hook.id, token };
            }),
        },
        "重置令牌"
      ),
      h("button", { onclick: () => guarded(hookState, rerender, () => sendJson(`/admin/webhooks/${hook.id}`, "PATCH", { ...payload, enabled: !hook.enabled })) }, hook.enabled ? "停用" : "启用"),
      h(
        "button",
        { class: "danger", onclick: () => confirm(`删除 Webhook「${hook.name}」？`) && guarded(hookState, rerender, () => sendJson(`/admin/webhooks/${hook.id}`, "DELETE")) },
        "删除"
      )
    ),
    h("div", { class: "auto-copy" }, h("code", {}, hookUrl(hook.id)), copyButton(() => hookUrl(hook.id), "复制地址"), h("span", { class: "muted" }, `令牌 ${hook.token}`)),
    h(
      "p",
      { class: "auto-meta" },
      `调用 ${hook.calls} 次，运行 ${hook.runs} 次 · 上次调用 ${autoTime(hook.last_called_at)} · 冷却 ${hook.cooldown_seconds} 秒 · ${hook.session === "shared" ? "追加到同一个会话 " : "每次新建会话 "}`,
      sessionLink(hook.last_session_id, "最近的会话")
    ),
    h("p", { class: "auto-quote" }, hook.instruction),
    history
  );
}

function hookForm(hook, rerender) {
  const name = h("input", { value: hook?.name || "", placeholder: "例如 阿里云监控告警" });
  const instruction = h("textarea", { rows: 4, placeholder: "例如：分析这条告警的严重程度和可能原因，查询相关主机最近 1 小时的指标，给出排查建议。" });
  instruction.value = hook?.instruction || "";
  const mode = modeSelect(hook?.mode || "readonly");
  const model = modelSelect(hook?.model);
  const session = selectEl(
    [
      ["new", "每次推送新建一个会话"],
      ["shared", "追加到同一个会话"],
    ],
    hook?.session || "new"
  );
  const cooldown = h("input", { type: "number", min: 0, max: 86400, value: hook?.cooldown_seconds ?? 60 });
  const enabled = hook?.enabled ?? true;
  const submit = () =>
    guarded(hookState, rerender, async () => {
      const data = {
        name: name.value.trim(),
        instruction: instruction.value.trim(),
        mode: mode.value,
        model: model.value || null,
        session: session.value,
        cooldown_seconds: Number(cooldown.value) || 0,
        enabled,
      };
      if (hook) await sendJson(`/admin/webhooks/${hook.id}`, "PATCH", data);
      else {
        const created = await sendJson("/admin/webhooks", "POST", data);
        hookState.secret = { id: created.id, token: created.token };
      }
      hookState.editing = null;
      hookState.flash = ["已保存", "ok"];
    });
  return h(
    "div",
    { class: "card auto-form" },
    h("h3", {}, hook ? `编辑「${hook.name}」` : "新建 Webhook"),
    field("名称", name),
    field("收到推送后让助手做什么", instruction, "推送的原始内容会附在这段说明后面"),
    h("div", { class: "auto-row" }, field("权限", mode), field("模型", model), field("会话", session), field("冷却时间（秒）", cooldown)),
    h(
      "div",
      { class: "toolbar" },
      h("button", { class: "primary", onclick: submit }, "保存"),
      h("button", { onclick: () => ((hookState.editing = null), rerender()) }, "取消")
    )
  );
}
