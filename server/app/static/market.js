// dsh plugin page (#/market), modelled on DeepSeek Harness's plugin market.
// Nothing is built in: the administrator adds index sources (URLs of format 1
// plugin indexes) or looks up an npm package or Git repository directly, picks a
// version, confirms its source, reviews the downloaded package, and only then
// installs it. Also manages installed packages. Uses the helpers in app.js (h,
// icon, api, getJson, setPage, route, errorBox). All text from the API is inserted
// as text, never as HTML, and no remote images are loaded.

const MARKET_RISKY = new Set(["shell", "fs-write", "dynamic-code"]);
const MARKET_CAPS = {
  shell: "执行命令",
  "fs-write": "写文件",
  "fs-read": "读文件",
  network: "联网",
  env: "读环境变量",
  llm: "调用模型",
  "dynamic-code": "动态代码",
};
const marketState = { mode: "", index: "", direct: "", q: "", category: "", label: "", sort: "", page: 1, flash: null };
const PAGE_SIZE = 24;
const L = (text) => (text == null ? "" : typeof text === "string" ? text : text.zh || text.en || Object.values(text)[0] || "");
const INSTALL_STATUS = {
  installed: ["已安装", "ok"],
  "update-available": ["有更新", "warn"],
  "different-version": ["已装其他版本", "plain"],
};

// A message for the next page drawn: [text, "ok" | "bad"]
function takeFlash() {
  const flash = marketState.flash;
  marketState.flash = null;
  return flash ? h("p", { class: `market-flash ${flash[1]}` }, flash[0]) : null;
}

// Market icon for the sidebar link (app.js has already drawn the others)
(() => {
  const link = document.querySelector('.nav a[data-page="market"]');
  if (!link) return;
  const span = document.createElement("span");
  span.className = "ic";
  span.style.display = "inline-flex";
  span.innerHTML = // static markup
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9l1.5-5h13L20 9"/><path d="M4 9h16v2a3 3 0 01-5.3 1.9A3 3 0 0112 14a3 3 0 01-2.7-1.1A3 3 0 014 11z"/><path d="M5 13.5V20h14v-6.5"/></svg>';
  link.prepend(span);
})();

// api() sends no Content-Type; FastAPI needs it for JSON bodies
async function postJson(path, body, method = "POST") {
  const response = await fetch(new URL(path, location.origin), {
    method,
    headers: { Authorization: `Bearer ${state.key}`, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401) throw new ApiError("访问密钥不正确或已失效，请重新登录");
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(typeof data.detail === "string" ? data.detail : `请求失败（${response.status}）`);
  return data;
}

const capBadges = (caps) =>
  caps == null
    ? [h("span", { class: "badge warn" }, "能力未扫描")]
    : caps.map((cap) => h("span", { class: `badge ${MARKET_RISKY.has(cap) ? "warn" : "plain"}` }, MARKET_CAPS[cap] || cap));


// Tabs shared by the plugins page ("plugins") and the install pages ("browse", "installed")
function marketTabs(active) {
  const tab = (id, label, hash) => h("a", { class: `market-tab${active === id ? " active" : ""}`, href: hash }, label);
  return h(
    "div",
    { class: "market-tabs" },
    tab("plugins", "已安装", "#/plugins"),
    tab("browse", "插件市场", "#/market"),
    active === "installed" ? tab("installed", "已装的 dsh 插件", "#/market?tab=installed") : null
  );
}

// The "添加插件" button on the plugin pages
function addPluginMenu() {
  const go = { direct: "#/market?add=direct", market: "#/market", manage: "#/market?tab=installed" };
  const { root, button } = dropdown({
    label: "添加插件",
    title: "添加插件",
    align: "right",
    items: [
      { value: "direct", title: "安装第三方插件", desc: "支持 npm 包和 Git 仓库" },
      { value: "market", title: "从插件市场安装", desc: "添加索引源，搜索后安装" },
      { value: "manage", title: "管理已装的 dsh 插件", desc: "停用、更新、卸载" },
    ],
    onSelect: (value) => (location.hash = go[value]),
  });
  button.classList.add("primary");
  return root;
}

function inactiveNotice(active) {
  return active
    ? null
    : h(
        "p",
        { class: "market-notice" },
        "dsh_market 插件没有加载（.env 的 PLUGINS 里没有它），可以查找和安装，但助手用不上装好的插件。"
      );
}

async function marketPage(params) {
  if (params.get("review")) return reviewPage(params.get("review"));
  if (params.get("tab") === "installed") return installedPage();
  await browsePage();
  if (params.get("add") === "direct") document.querySelector('input[placeholder^="npm 包名"]')?.focus();
}

// ---------------------------------------------------------------------------
// Find: index sources and direct lookups
// ---------------------------------------------------------------------------

const INDEX_EXAMPLE = "https://cdn.jsdelivr.net/npm/dsh-plugin-catalog/index.json";
const DIRECT_EXAMPLES = "例如 dsh-pace-calc、@scope/name、owner/repo（GitHub）、https://gitee.com/owner/repo.git";

function redraw() {
  browsePage().catch((error) => setPage(errorBox(error.message)));
}

async function browsePage(refresh = false) {
  const s = marketState;
  const info = await getJson("/admin/dsh/indexes");
  if (!s.mode && info.indexes.length) {
    const first = info.indexes.find((i) => i.count > 0) || info.indexes[0];
    Object.assign(s, { mode: "index", index: first.id });
  }
  if (s.mode === "index" && !info.indexes.some((i) => i.id === s.index)) Object.assign(s, { mode: "", index: "" });

  // Index sources
  const indexInput = h("input", { type: "url", placeholder: "索引地址（http/https，format 1 的 JSON）" });
  const indexStatus = h("span", { class: "muted" });
  const addIndex = async () => {
    const url = indexInput.value.trim();
    if (!url) return;
    indexStatus.className = "muted";
    indexStatus.textContent = "正在读取并校验索引…";
    try {
      const item = await postJson("/admin/dsh/indexes", { url });
      Object.assign(s, { mode: "index", index: item.id, q: "", category: "", label: "", sort: "", page: 1 });
      redraw();
    } catch (error) {
      indexStatus.className = "error";
      indexStatus.textContent = error.message;
    }
  };
  indexInput.addEventListener("keydown", (event) => event.key === "Enter" && addIndex());
  const indexRows = info.indexes.map((item) => {
    const active = s.mode === "index" && s.index === item.id;
    return h(
      "div",
      { class: `market-index${active ? " active" : ""}` },
      h(
        "button",
        { class: "market-index-main", onclick: () => (Object.assign(s, { mode: "index", index: item.id, q: "", category: "", label: "", sort: "", page: 1 }), redraw()) },
        h("strong", {}, L(item.title) || item.url),
        h("span", { class: "muted" }, item.error ? " 读取失败" : ` ${item.count} 个插件`),
        h("div", { class: "muted market-index-url" }, item.url),
        item.error && h("div", { class: "error market-index-error" }, item.error),
        item.fetched && h("div", { class: "muted market-index-url" }, `上次读取 ${fmtTime(item.fetched)}`)
      ),
      h(
        "div",
        { class: "market-index-actions" },
        h(
          "button",
          {
            title: "重新读取",
            onclick: async (event) => {
              event.target.disabled = true;
              await postJson(`/admin/dsh/indexes/${item.id}/refresh`, {}).catch(() => {});
              redraw();
            },
          },
          icon("refresh")
        ),
        h(
          "button",
          {
            class: "danger",
            title: "删除这个索引源",
            onclick: async () => {
              if (!confirm(`删除索引源 ${item.url}？已安装的插件不受影响。`)) return;
              await api(`/admin/dsh/indexes/${item.id}`, { method: "DELETE" });
              if (active) Object.assign(s, { mode: "", index: "" });
              redraw();
            },
          },
          "删除"
        )
      )
    );
  });

  // Direct install
  const directInput = h("input", { type: "search", placeholder: "npm 包名或 Git 仓库地址", value: s.direct });
  const lookUp = (ref) => {
    if (!ref.trim()) return;
    Object.assign(s, { mode: "direct", direct: ref.trim() });
    redraw();
  };
  directInput.addEventListener("keydown", (event) => event.key === "Enter" && lookUp(directInput.value));

  const head = [
    h(
      "div",
      { class: "page-head" },
      h(
        "div",
        {},
        h("h2", {}, "插件"),
        h("p", {}, "添加插件索引源，或直接填 npm 包名 / Git 仓库地址，选好版本、确认来源、审查代码后再安装。项目里不内置任何插件或索引。")
      ),
      h("span", { class: "spacer" }),
      addPluginMenu()
    ),
    marketTabs("browse"),
    inactiveNotice(info.active),
    h(
      "div",
      { class: "market-columns" },
      h(
        "div",
        { class: "card market-panel" },
        h("div", { class: "section-label" }, "索引源"),
        indexRows.length ? h("div", { class: "market-indexes" }, indexRows) : h("p", { class: "muted" }, "还没有索引源。"),
        h("div", { class: "toolbar market-filters" }, indexInput, h("button", { class: "primary", onclick: addIndex }, icon("plus"), "添加索引源")),
        indexStatus,
        h(
          "p",
          { class: "muted market-hint" },
          "索引是 DSH 插件市场的 format 1 JSON。例如 dsh-market 社区（Awesome DSH Plugin）发布的索引：",
          h("code", {}, INDEX_EXAMPLE),
          "（只是示例，不会自动添加）。"
        )
      ),
      h(
        "div",
        { class: "card market-panel" },
        h("div", { class: "section-label" }, "直接安装"),
        h("div", { class: "toolbar market-filters" }, directInput, h("button", { class: "primary", onclick: () => lookUp(directInput.value) }, icon("search"), "查找")),
        h("p", { class: "muted market-hint" }, DIRECT_EXAMPLES, "。仓库按 DSH 索引生成器的规则读取：默认分支上声明了 dsh.bundle 的包，版本来自 vX.Y.Z / X.Y.Z / 包名@X.Y.Z 标签。"),
        info.recent.length > 0 &&
          h(
            "div",
            { class: "market-sources" },
            h("span", { class: "muted" }, "查过的："),
            info.recent.map((item) =>
              h(
                "span",
                { class: `market-source${s.mode === "direct" && item.input === s.direct ? " active" : ""}` },
                h("button", { class: "market-source-ref", title: item.input, onclick: () => lookUp(item.input) }, item.input, h("span", { class: "muted" }, ` ${item.count}`)),
                h(
                  "button",
                  {
                    class: "market-source-x",
                    title: "从列表里去掉",
                    onclick: async () => {
                      await api(`/admin/dsh/recent?ref=${encodeURIComponent(item.input)}`, { method: "DELETE" });
                      redraw();
                    },
                  },
                  "×"
                )
              )
            )
          )
      )
    ),
  ];

  if (s.mode === "index") return indexResults(head, info, refresh);
  if (s.mode === "direct") return directResults(head, info, refresh);
  setPage(...head);
}

async function indexResults(head, info, refresh) {
  const s = marketState;
  const source = info.indexes.find((i) => i.id === s.index);
  if (source.error && !source.count) {
    setPage(...head, h("div", { class: "error" }, `索引源 ${source.url} 读取失败：${source.error}`));
    return;
  }
  setPage(...head, h("p", { class: "muted" }, "读取中…"));
  let data;
  try {
    data = await getJson(`/admin/dsh/indexes/${s.index}/plugins`, {
      q: s.q, category: s.category, label: s.label, sort: s.sort, page: s.page, size: PAGE_SIZE,
    });
  } catch (error) {
    setPage(...head, errorBox(error.message));
    return;
  }
  const go = (changes) => (Object.assign(s, changes), redraw());
  const search = h("input", { type: "search", placeholder: "搜索名称、作者、关键词、说明（容错拼写），回车", value: s.q });
  search.addEventListener("keydown", (event) => event.key === "Enter" && go({ q: search.value.trim(), page: 1 }));
  const select = (value, options, onchange) => {
    const el = h("select", { onchange: (event) => onchange(event.target.value) }, options.map(([v, label]) => h("option", { value: v }, label)));
    el.value = value;
    return el;
  };
  const meta = data.index;
  const filters = h(
    "div",
    { class: "toolbar market-filters" },
    search,
    select(s.category, [["", "全部分类"], ...Object.entries(meta.categories).map(([id, c]) => [id, L(c.title)])], (v) => go({ category: v, page: 1 })),
    Object.keys(meta.labels).length > 0 &&
      select(s.label, [["", "全部标签"], ...Object.entries(meta.labels).map(([id, c]) => [id, L(c.title)])], (v) => go({ label: v, page: 1 })),
    select(
      s.sort,
      [["", s.q ? "最相关" : "索引顺序"], ["published", "最近发布"], ...Object.entries(meta.sort_keys).map(([id, k]) => [id, L(k.title)])],
      (v) => go({ sort: v, page: 1 })
    )
  );
  const totalPages = Math.max(1, Math.ceil(data.total / PAGE_SIZE));
  setPage(
    ...head,
    h(
      "div",
      { class: "market-summary-line" },
      h("strong", {}, L(meta.title)),
      meta.description && h("span", { class: "muted" }, ` ${L(meta.description)}`),
      source.error && h("div", { class: "error" }, `最近一次刷新失败（显示的是上次成功读取的内容）：${source.error}`)
    ),
    filters,
    h("div", { class: "section-label" }, `找到 ${data.total} 个 · 兼容性按 DSH ${data.compat_version} 判断`),
    pluginCards(data.items, { origin: "index", ref: s.index, meta }),
    totalPages > 1 &&
      h(
        "div",
        { class: "toolbar" },
        h("button", { disabled: s.page <= 1, onclick: () => go({ page: s.page - 1 }) }, "上一页"),
        h("span", { class: "muted" }, `第 ${s.page}/${totalPages} 页`),
        h("button", { disabled: s.page >= totalPages, onclick: () => go({ page: s.page + 1 }) }, "下一页")
      )
  );
}

async function directResults(head, info, refresh) {
  const s = marketState;
  setPage(...head, h("p", { class: "muted" }, refresh ? "正在重新读取…" : `正在读取 ${s.direct}（Git 仓库要拉取默认分支和版本标签，稍等）…`));
  let data;
  try {
    data = await getJson("/admin/dsh/direct", { ref: s.direct, refresh: refresh || "" });
  } catch (error) {
    setPage(...head, errorBox(error.message));
    return;
  }
  setPage(
    ...head,
    h(
      "div",
      { class: "market-summary-line" },
      h("strong", {}, data.where || data.input),
      data.commit && h("code", {}, ` 默认分支 ${data.commit.slice(0, 12)}`),
      h("span", { class: "muted" }, ` 读取于 ${fmtTime(data.fetched)}`),
      (data.notes || []).map((note) => h("div", { class: "muted" }, note)),
      h("button", { onclick: () => browsePage(true).catch((error) => setPage(errorBox(error.message))) }, icon("refresh"), "重新读取")
    ),
    h("div", { class: "section-label" }, `找到 ${data.items.length} 个 dsh 组合包 · 兼容性按 DSH ${data.compat_version} 判断`),
    pluginCards(data.items, { origin: "direct", ref: data.input, meta: null })
  );
}

function sourceText(item, version) {
  const src = version.source;
  if (src.type === "git") return `Git ${src.url} @ ${src.commit.slice(0, 12)}${src.path ? ` /${src.path}` : ""}`;
  return `npm ${item.name}@${version.version}${src.registry ? `（${src.registry}）` : ""}`;
}

function compatBadge(version) {
  if (!version) return h("span", { class: "badge bad" }, "没有兼容版本");
  if (version.compatibility.compatible) return null;
  const unmet = Object.entries(version.compatibility.requirements || {}).map(([k, v]) => `${k} ${v}`).join("，");
  return h("span", { class: "badge warn", title: `要求 ${unmet}，当前按 ${version.compatibility.runtime_version}` }, "不兼容");
}

function pluginCards(items, where) {
  if (!items.length) return h("p", { class: "muted" }, "没有符合条件的插件");
  return h(
    "div",
    { class: "plugin-list" },
    items.map((item) => {
      const versions = item.versions;
      let chosen = versions.find((v) => v.version === item.default_version) || versions[0];
      const versionSelect = h(
        "select",
        { class: "market-version" },
        versions.map((v) =>
          h(
            "option",
            { value: v.version },
            `${v.version}${v.version === item.default_version ? "（推荐）" : ""}${v.compatibility.compatible ? "" : "（不兼容）"}${v.tag ? ` · ${v.tag}` : ""}`
          )
        )
      );
      versionSelect.value = chosen.version;
      const sourceLine = h("span", {}, sourceText(item, chosen));
      const badgeSlot = h("span", {}, compatBadge(chosen));
      versionSelect.addEventListener("change", () => {
        chosen = versions.find((v) => v.version === versionSelect.value);
        sourceLine.textContent = sourceText(item, chosen);
        badgeSlot.replaceChildren(...[compatBadge(chosen)].filter(Boolean));
      });
      const status = INSTALL_STATUS[item.installation.status];
      const category = where.meta && item.category ? L(where.meta.categories[item.category]?.title) || item.category : null;
      const labels = (item.labels || []).map((id) => (where.meta ? L(where.meta.labels[id]?.title) || id : id));
      const link = [item.homepage, item.repository].find((u) => u && /^https:\/\//.test(u));
      return h(
        "div",
        { class: "market-card" },
        item.icon ? h("img", { class: "plugin-icon market-icon", src: item.icon, alt: "" }) : h("div", { class: "plugin-icon" }, icon("puzzle")),
        h(
          "div",
          { class: "plugin-main" },
          h(
            "div",
            { class: "plugin-name" },
            L(item.title) && L(item.title) !== item.name ? `${L(item.title)} ` : "",
            h("code", {}, item.name),
            status && h("span", { class: `badge ${status[1]}` }, `${status[0]} ${item.installation.installed_version || ""}`),
            item.default_version ? null : compatBadge(null)
          ),
          h("div", { class: "plugin-desc" }, L(item.description)),
          h(
            "div",
            { class: "market-meta" },
            item.author && h("span", {}, `作者 ${item.author}`),
            category && h("span", {}, category),
            labels.length > 0 && h("span", {}, labels.join("、")),
            item.path !== undefined && h("span", {}, `目录 ${item.path || "（仓库根）"}`),
            link && h("a", { href: link, target: "_blank", rel: "noopener noreferrer" }, "主页 / 源码")
          ),
          h("div", { class: "market-meta" }, "版本 ", versionSelect, badgeSlot, sourceLine)
        ),
        h("button", { class: "primary", onclick: (event) => confirmSource(item, chosen, where, event.target) }, item.installation.status === "not-installed" ? "安装" : "安装此版本")
      );
    })
  );
}

// Show where the package comes from and download it only after the administrator agrees
function confirmSource(item, version, where, button) {
  const src = version.source;
  const kv = (label, value) => h("tr", {}, h("th", {}, label), h("td", {}, value));
  const rows =
    src.type === "git"
      ? [kv("来源", "Git 仓库"), kv("仓库", h("code", {}, src.url)), kv("提交", h("code", {}, src.commit)), kv("目录", h("code", {}, src.path || "（仓库根）"))]
      : [kv("来源", "npm 包"), kv("包", h("code", {}, `${item.name}@${version.version}`)), kv("仓库地址", h("code", {}, src.registry || "本服务的 npm 源（DSH_NPM_REGISTRY）"))];
  const status = h("div", { class: "muted" });
  const ok = h("button", { class: "primary" }, "下载并审查");
  const dialog = h(
    "dialog",
    { class: "market-dialog" },
    h("h3", {}, `安装 ${item.name} ${version.version}？`),
    h("table", { class: "rows market-kv" }, h("tbody", {}, kv("安装目标", h("code", {}, version.spec)), ...rows)),
    !version.compatibility.compatible &&
      h("div", { class: "market-notice" }, `这个版本声明的 DSH 版本要求不包含 ${version.compatibility.runtime_version}，可能无法正常工作。`),
    h("p", { class: "muted" }, "下一步只下载这个包并展示文件和扫描结果，不会运行其中的代码；看过之后再决定是否安装。"),
    status,
    h("div", { class: "toolbar" }, ok, h("button", { onclick: () => dialog.close() }, "取消"))
  );
  dialog.addEventListener("close", () => dialog.remove());
  ok.addEventListener("click", async () => {
    ok.disabled = true;
    status.className = "muted";
    status.textContent = src.type === "git" ? "正在从仓库读取这个提交…" : "正在下载…";
    try {
      const review = await postJson("/admin/dsh/prepare", { origin: where.origin, ref: where.ref, name: item.name, version: version.version });
      dialog.close();
      location.hash = `#/market?review=${review.token}`;
    } catch (error) {
      ok.disabled = false;
      status.className = "error";
      status.textContent = error.message;
    }
  });
  document.body.append(dialog);
  dialog.showModal();
}

// ---------------------------------------------------------------------------
// Review: what will be installed, before anything runs
// ---------------------------------------------------------------------------

async function reviewPage(token) {
  const r = await getJson(`/admin/dsh/staging/${encodeURIComponent(token)}`);
  const pkg = r.package;
  const viewer = h("pre", { class: "market-file", hidden: true });
  const viewerTitle = h("div", { class: "section-label", hidden: true });
  const showFile = async (path) => {
    viewerTitle.hidden = false;
    viewer.hidden = false;
    viewerTitle.textContent = `文件：${path}`;
    viewer.textContent = "读取中…";
    try {
      const file = await getJson(`/admin/dsh/staging/${encodeURIComponent(token)}/file`, { path });
      viewer.textContent = file.text + (file.truncated ? "\n\n…（文件较大，只显示前 512 KB）" : "");
    } catch (error) {
      viewer.textContent = error.message;
    }
    viewerTitle.scrollIntoView({ behavior: "smooth" });
  };
  const sandbox = h("input", { type: "checkbox", checked: true });
  const installButton = h("button", { class: "primary" }, r.installed ? "确认更新" : "确认安装");
  const status = h("span", { class: "muted" });
  installButton.addEventListener("click", async () => {
    if (!sandbox.checked && !confirm("关闭沙箱后，这个插件能读写本机文件、执行命令。确定吗？")) return;
    installButton.disabled = true;
    status.textContent = "正在安装依赖并加载插件，可能要一两分钟…";
    try {
      const result = await postJson(`/admin/dsh/staging/${encodeURIComponent(token)}/install`, { sandbox: sandbox.checked });
      status.textContent = "";
      marketState.flash =
        result.status === "ok" && !result.error
          ? [`${result.npm} 装好了，新对话里就能用它的工具。`, "ok"]
          : [`${result.npm} 已安装，但有问题：${result.error}`, "bad"];
      location.hash = "#/market?tab=installed";
    } catch (error) {
      installButton.disabled = false;
      status.textContent = error.message;
      status.className = "error";
    }
  });
  const discard = async () => {
    await api(`/admin/dsh/staging/${encodeURIComponent(token)}`, { method: "DELETE" }).catch(() => {});
    location.hash = "#/market";
  };
  const kv = (label, ...value) => h("tr", {}, h("th", {}, label), h("td", {}, ...value));
  const deps = Object.entries(pkg.dependencies || {});
  const scripts = Object.entries(pkg.install_scripts || {});
  const signals = Object.entries(r.scan.signals || {});

  setPage(
    h(
      "div",
      { class: "page-head" },
      h("div", {}, h("h2", {}, `安装前审查：${r.npm}`), h("p", {}, "下载的代码还没有运行。看清来源和内容，再决定是否安装。")),
      h("span", { class: "spacer" }),
      h("button", { onclick: discard }, "放弃")
    ),
    r.warnings.length > 0 && h("div", { class: "market-notice" }, r.warnings.map((w) => h("div", {}, w))),
    h(
      "table",
      { class: "rows market-kv" },
      h(
        "tbody",
        {},
        kv("版本", r.version || "-"),
        kv("下载地址", h("code", {}, r.source_url)),
        kv(
          "完整性",
          r.verified ? h("span", { class: "badge ok" }, "已按 npm 校验") : h("span", { class: "badge warn" }, "无 npm 校验"),
          h("code", {}, `sha256 ${r.sha256}`),
          h("span", { class: "muted" }, ` ${fmtBytes(r.size)}`)
        ),
        kv("说明", L(r.catalog?.description) || pkg.description || "-"),
        kv("许可证", pkg.license || "-"),
        kv("源码", r.catalog?.url && /^https:\/\//.test(r.catalog.url) ? h("a", { href: r.catalog.url, target: "_blank", rel: "noopener noreferrer" }, r.catalog.url) : "-"),
        kv("入口", h("code", {}, pkg.entry)),
        kv("安装目标", r.source?.spec ? h("code", {}, r.source.spec) : "-"),
        kv("列在", r.source?.where || "-"),
        kv(
          "代码里发现",
          signals.length
            ? h("div", {}, signals.map(([label, files]) => h("div", {}, `${label}：`, files.map((f) => h("code", {}, f)))))
            : "没有发现执行命令、联网、写文件等调用"
        ),
        kv(
          "用到的 DSH 接口",
          Object.keys(r.scan.ctx_apis).length ? Object.entries(r.scan.ctx_apis).map(([api]) => h("code", {}, `ctx.${api}`)) : "-"
        ),
        kv("npm 依赖", deps.length ? deps.map(([name, range]) => h("code", {}, `${name}@${range}`)) : "无"),
        kv(
          "安装脚本",
          ...(scripts.length
            ? [...scripts.map(([name, command]) => h("div", {}, h("code", {}, `${name}: ${command}`))), "（不会运行）"]
            : ["无"])
        )
      )
    ),
    h("div", { class: "section-label" }, `文件（${r.scan.files.length}），点文件名查看内容`),
    h(
      "div",
      { class: "market-files" },
      r.scan.files.slice(0, 500).map((file) =>
        h("button", { class: "market-file-link", onclick: () => showFile(file.path) }, file.path, h("span", { class: "muted" }, ` ${fmtBytes(file.size)}`))
      )
    ),
    viewerTitle,
    viewer,
    h(
      "div",
      { class: "card" },
      h("label", { class: "market-check" }, sandbox, " 在沙箱里运行（推荐）"),
      h(
        "p",
        { class: "muted" },
        "沙箱用 Node 权限模型：只能读插件自己的文件，只能写它自己的工作目录，不能执行命令。需要执行命令的插件要关掉沙箱才能用。插件拿不到本服务的密钥和环境变量。"
      ),
      h("div", { class: "toolbar" }, installButton, h("button", { onclick: discard }, "放弃"), status)
    )
  );
}

// ---------------------------------------------------------------------------
// Installed packages
// ---------------------------------------------------------------------------

async function installedPage() {
  const data = await getJson("/admin/dsh/packages");
  const rows = data.packages.map((p) => installedRow(p));
  setPage(
    h(
      "div",
      { class: "page-head" },
      h("div", {}, h("h2", {}, "插件"), h("p", {}, `已装的 dsh 插件放在 ${data.dir}，改动立即生效，不用重启。`)),
      h("span", { class: "spacer" }),
      h("button", { onclick: () => route() }, icon("refresh"), "刷新"),
      addPluginMenu()
    ),
    marketTabs("installed"),
    inactiveNotice(data.active),
    takeFlash(),
    rows.length ? h("div", { class: "plugin-list" }, rows) : h("p", { class: "muted" }, "还没有安装 dsh 插件。到「查找安装」填一个仓库地址。")
  );
}

function installedRow(p) {
  const tools = p.manifest?.tools || [];
  const skills = p.manifest?.skills || [];
  const [label, tone] = p.status !== "ok" ? ["加载失败", "bad"] : p.enabled ? ["已启用", "ok"] : ["已停用", "warn"];
  const enabled = h("input", { type: "checkbox", checked: p.enabled });
  const sandbox = h("input", { type: "checkbox", checked: p.sandbox });
  const confirmCalls = h("input", { type: "checkbox", checked: p.confirm });
  const config = h("textarea", { class: "market-json", rows: 3 });
  config.value = JSON.stringify(p.config || {}, null, 2);
  const env = h("textarea", { class: "market-json", rows: 3 });
  env.value = JSON.stringify(p.env || {}, null, 2);
  const log = h("pre", { class: "market-file", hidden: true });
  const message = h("span", { class: "muted" });
  const id = encodeURIComponent(p.id);

  const act = async (fn, busy) => {
    message.textContent = busy;
    try {
      await fn();
      route();
    } catch (error) {
      message.textContent = error.message;
      message.className = "error";
    }
  };
  const save = () =>
    act(async () => {
      let parsedConfig, parsedEnv;
      try {
        parsedConfig = JSON.parse(config.value || "{}");
        parsedEnv = JSON.parse(env.value || "{}");
      } catch (error) {
        throw new Error(`配置不是合法的 JSON：${error.message}`);
      }
      if (!sandbox.checked && p.sandbox && !confirm("关闭沙箱后，这个插件能读写本机文件、执行命令。确定吗？")) return;
      const result = await postJson(
        `/admin/dsh/packages/${id}`,
        { enabled: enabled.checked, sandbox: sandbox.checked, confirm: confirmCalls.checked, config: parsedConfig, env: parsedEnv },
        "PATCH"
      );
      marketState.flash = result.error ? [`${p.npm}：${result.error}`, "bad"] : [`${p.npm} 的设置已保存`, "ok"];
    }, "保存中…");

  return h(
    "details",
    { class: "plugin" },
    h(
      "summary",
      {},
      h("div", { class: "plugin-icon" }, icon("puzzle")),
      h(
        "div",
        { class: "plugin-main" },
        h("div", { class: "plugin-name" }, p.npm, h("span", { class: `badge ${tone}` }, label), h("span", { class: "badge plain" }, `v${p.version}`)),
        h(
          "div",
          { class: "plugin-desc" },
          [
            tools.length && `${tools.length} 个工具：${tools.map((t) => t.name).join("、")}`,
            skills.length && `${skills.length} 个技能：${skills.map((s) => s.name).join("、")}`,
          ].filter(Boolean).join("，") || p.error || "没有工具"
        )
      ),
      h("span", { class: "chev" }, icon("chevron"))
    ),
    h(
      "div",
      { class: "plugin-detail" },
      p.error && h("pre", { class: "error-detail" }, p.error),
      (p.notes || []).map((note) => h("p", { class: "market-notice" }, note)),
      (p.entries || []).length > 1 && h("p", { class: "muted" }, "组合包，加载的插件行：", p.entries.map((e) => h("code", {}, e.name))),
      p.manifest?.unsupported?.length > 0 &&
        h("p", { class: "muted" }, "调用过本服务没有的 DSH 接口：", p.manifest.unsupported.map((u) => h("code", {}, u))),
      tools.length > 0 &&
        h(
          "table",
          { class: "rows market-tools" },
          h("thead", {}, h("tr", {}, h("th", {}, "工具"), h("th", {}, "说明"))),
          h("tbody", {}, tools.map((t) => h("tr", {}, h("td", {}, h("code", {}, t.name)), h("td", {}, (t.description || "").split("\n")[0]))))
        ),
      h(
        "p",
        { class: "muted" },
        `${p.source?.where ? `找到于 ${p.source.where}，` : ""}下载自 ${p.source_url}，sha256 ${p.sha256.slice(0, 16)}…，安装于 ${fmtTime(p.installed_at)}`
      ),
      h(
        "div",
        { class: "market-settings" },
        h("label", { class: "market-check" }, enabled, " 启用"),
        h("label", { class: "market-check" }, sandbox, " 沙箱运行"),
        h("label", { class: "market-check", title: "确认模式下，每次调用前先问用户" }, confirmCalls, " 调用前确认")
      ),
      h("div", { class: "section-label" }, "插件配置（JSON，作为 config 传给插件）"),
      config,
      h("div", { class: "section-label" }, "环境变量（JSON，比如插件要的 API Key；已保存的值显示为 ******）"),
      env,
      h(
        "div",
        { class: "toolbar" },
        h("button", { class: "primary", onclick: save }, "保存"),
        h("button", { onclick: () => act(() => postJson(`/admin/dsh/packages/${id}/reload`, {}), "重新加载中…") }, "重新加载"),
        h(
          "button",
          {
            onclick: async () => {
              log.hidden = false;
              log.textContent = (await getJson(`/admin/dsh/packages/${id}/log`)).log || "（没有日志）";
            },
          },
          "查看日志"
        ),
        h("span", { class: "spacer" }),
        h(
          "button",
          {
            class: "danger",
            onclick: () =>
              confirm(`卸载 ${p.npm}？它的文件和工作目录会被删除。`) &&
              act(() => api(`/admin/dsh/packages/${id}`, { method: "DELETE" }), "卸载中…"),
          },
          "卸载"
        ),
        message
      ),
      log
    )
  );
}
