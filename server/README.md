# Agno server (Docker Compose + plugins)

Runs AgentOS from the agno source in this repository, stores data in SQLite,
and loads features from `plugins/`.

## Start

```bash
cd server
cp .env.example .env      # fill in the MODEL_* values and OS_SECURITY_KEY
docker compose up -d --build
curl localhost:7777/health
```

- Admin console: http://localhost:7777/ui/
- API docs: http://localhost:7777/docs
- UI: open https://os.agno.com and add the endpoint `http://localhost:7777`
- Logs: `docker compose logs -f agno`
- Stop: `docker compose down` (add `-v` to also delete the database)

Try it:

```bash
curl -X POST localhost:7777/agents/ops-assistant/runs \
  -H "Authorization: Bearer $OS_SECURITY_KEY" \
  -F message="What time is it?" -F stream=false
```

## Admin console

http://localhost:7777/ui/ (on a server: `http://<server-ip>:7777/ui/`). Log in
with `OS_SECURITY_KEY` from `.env`.

| Page | What it does |
|---|---|
| 对话 | Chat with any agent: past conversations in the sidebar, streamed replies with the model's reasoning and the tools it called, stop and copy buttons |
| 会话记录 | All stored sessions, filtered by agent and paged; click one to open it in the chat |
| 插件管理 | Loaded plugins, their tools and agents, and the error for a plugin that failed |
| 系统状态 | Health, agno version, model URL and name (never the key), database size, agents |

The console is plain HTML, CSS and JavaScript in `app/static/` (no npm, no build
step, no CDN). The agno server serves it at `/ui/`; the pages hold no secrets and
call the same API as any other client, so every data request needs the key.
Edit the files, then `docker compose up -d --build`.

The key is kept in the browser tab's sessionStorage: it survives a reload and is
cleared when the tab closes or you log out.

## Database

Sessions, memory and traces are stored in SQLite at `/app/data/agno.db`, on the
`agno-data` volume, so they survive restarts and rebuilds. Back it up with:

```bash
docker compose cp agno:/app/data/agno.db ./agno-backup.db
```

SQLite suits one server process with modest traffic.

## Model

Any OpenAI-compatible API works. Set three values in `.env` (MODEL_IDS is optional; the chat page shows a model menu when it lists more models):

```bash
MODEL_BASE_URL=https://api.z.ai/api/paas/v4   # the URL /chat/completions is added to
MODEL_API_KEY=...
MODEL_ID=glm-5.3-flash
MODEL_IDS=glm-5.4,glm-5.3-flash               # optional: models the chat page can pick from
```

`.env.example` lists the base URLs of common providers. The server will not
start until all three are set.

## Plugins

A plugin is a folder in `plugins/` with an `__init__.py` (or a single `.py`
file). It can define either or both:

```python
def get_tools() -> list:
    """Tools added to the default "Ops Assistant" agent."""
    return [my_function]

def get_agents(ctx) -> list:
    """Agents of its own. ctx.db is the shared database, ctx.create_model() the configured model."""
    return [Agent(id="my-agent", model=ctx.create_model(), db=ctx.db, tools=[my_function])]
```

A tool is a plain function with type hints and a docstring: the model reads the
docstring to decide when to call it. For a tool that changes something, wrap it
so a person must approve each call:

```python
from agno.tools import tool

@tool(requires_confirmation=True)
def stop_instance(instance_id: str) -> str:
    """Stop a cloud instance."""
```

Workflow:

1. Copy `plugins/hello` to `plugins/<name>` and edit it.
2. Python packages it needs go in `requirements.txt`, then `docker compose up -d --build`.
3. Code changes only: `docker compose restart agno` (plugins are mounted from the host).
4. Check `docker compose logs agno` for `Loaded plugin '<name>'`.

`PLUGINS=a,b` in `.env` loads only those plugins. A plugin that fails to import
is logged and skipped; set `PLUGINS_STRICT=true` to make it stop the server.

Folders starting with `_` are not loaded as plugins; `plugins/_cloud` is shared
code for the cloud plugins.

### Tools that change things

Mark a tool that changes something (restarts a service, edits a resource) with
`requires_confirmation`; every other tool is treated as read-only:

```python
from agno.tools import tool

@tool(requires_confirmation=True)
def restart_service(name: str) -> str:
    """Restart a service on the server by name."""
    ...
```

In a Toolkit, list such functions in `requires_confirmation_tools`. The chat page's
permission menu (below the message box) then decides what a run may do:

| Mode | Read-only tools | Tools that change things |
|------|-----------------|--------------------------|
| 仅可查看 (readonly) | yes | not offered to the model |
| 执行前确认 (confirm, default) | yes | the run pauses; the page asks you to run or reject each call |
| 完全权限 (full) | yes | run without asking |

The plugins page tags these tools 会改动. Next to the mode, the page shows the model
menu and how much of the context window (`MODEL_CONTEXT_WINDOW`) the conversation uses.

## dsh plugins

The console's 安装 dsh 插件 page installs DeepSeek Harness (DSH) plugins and gives
their tools to the Ops Assistant. It works like DSH's own plugin market, and
nothing is built in or preinstalled: no plugin and no index. You add index
sources, or look up an npm package or Git repository directly.

A dsh plugin is an npm package for DSH's Node.js runtime, not a Python plugin: its
entry exports `apply(ctx, config)` and calls `ctx.tools.register({ name,
description, parameters, execute })` for each model tool, or
`ctx.skills.registerProvider(...)` for a skill (a `SKILL.md`). What DSH installs
is a bundle: a package whose `package.json` declares `dsh.bundle.patch`, a
`cordis.patch.yml` listing its plugin rows (`name`, `config`).

### Index sources

An index source is the URL of a plugin index in DSH's format 1: a JSON file
listing bundles, each with versions whose source is an npm package
(`{"type": "npm", "registry"?}`, installed as `name@version`) or a Git commit
(`{"type": "git", "url", "commit", "path"?}`, installed as
`git+<url>.git#<commit>&path:/<path>`). The format is described in DSH's
`docs/user/guide/plugin-market` guide.

- The URL must be `http(s)`, without a user name, password or `#` fragment. It is
  fetched as DSH fetches it: a 2xx answer, no redirects, at most 128 MiB.
- An index that does not follow the format is refused as a whole, and the source
  shows where (for example `$.plugins[3].versions[0].source.commit`). Each source
  keeps its last error; a failed refresh keeps the last valid copy.
- Search covers the name, title, author, keywords, description and the category
  and label titles in every language, tolerates typos (terms of four or more
  characters), matches prefixes and splits Chinese and Japanese text into
  character pairs, as DSH does. Results can be filtered by the index's categories
  and labels and sorted by best match (with a search term), index order,
  latest release or the index's own sort keys.

For example, the dsh-market community (Awesome DSH Plugin) publishes its list as
a format 1 index at `https://cdn.jsdelivr.net/npm/dsh-plugin-catalog/index.json`
(also `https://awesome-dsh-plugin.com/index.json`). It is not added for you. Its
older `plugins.json` is not format 1 and is refused.

### Direct install

Enter an npm package name or a Git repository URL (`https://...`; GitHub also as
`owner/repo`). They are read the way DSH's reference index generator
(`apps/plugin-market-generator`) reads them:

- npm: every version that declares `dsh.bundle` and is neither deprecated nor
  private.
- Git: on the default branch, the bundles that are not `"private": true`. If the
  root `package.json` is a bundle, only it. Otherwise the bundles matched by the
  `workspaces` / `pnpm-workspace.yaml` globs, or else every bundle up to three
  folders deep, skipping `node_modules`, `test`, `tests`, `fixtures`, `example`
  and `examples`. Versions come from the `vX.Y.Z`, `X.Y.Z` and `<name>@X.Y.Z`
  tags (the package at the tagged commit must have that name and version; the
  newest 40 tags are read) and the default branch's own version. The repository
  is read through a bare clone: no checkout, hooks or submodules.

Lookups are cached for ten minutes and listed under 查过的.

### Versions and compatibility

Each version is checked as DSH checks it, against `DSH_COMPAT_VERSION` (default
`0.3.0-rc.4`, the DSH version this server's stand-ins follow): `engines.dsh` if
the version declares it, else every `@deepseek-ai/dsh` and `@deepseek-ai/dsh-*`
peer dependency (`workspace:` and `*` accept any version), with prereleases
included. The recommended version is the highest compatible one without a
prerelease tag, or the highest compatible prerelease when there is none. Another
version, incompatible ones included, can be picked from the list.

### Install

1. 安装 opens a dialog with the version's source: the npm package and registry,
   or the Git repository, commit and folder. Nothing is downloaded before you
   confirm it.
2. 下载并审查 downloads the package (from npm, checking npm's integrity hash; or
   the commit's folder from Git) and unpacks it. **Nothing in it runs yet.** A
   Git version whose entry file is missing (unbuilt source) is taken from the npm
   release of the same version, else a `.tgz` asset of its GitHub release: build
   scripts are never run here.
3. The review page shows the install target, where it was listed, the download
   URL and SHA-256, license, entry file, npm dependencies, install scripts, what
   a scan of the code found (commands, network, file writes, environment), the
   plugin rows of a bundle, and every file, which you can open and read.
4. 确认安装 moves it to `packages/`, installs its npm dependencies with
   `--ignore-scripts` (install scripts never run), and loads it once to read its
   tools. The tools reach the next message without a restart.

已安装 enables or disables a package, edits its `config` (passed to `apply`) and
environment variables (for API keys a plugin reads; values are never shown
again), shows its log, reloads or uninstalls it. The 插件 page lists each package
as `dsh:<npm name>`.

### What works

Each installed package runs in its own Node process started by
`app/dsh/runner.mjs`, which gives the plugin a stand-in `ctx`:

- Tools: each registered tool becomes an Agno tool with the same name,
  description and JSON Schema parameters; the plugin's rendered output is the result.
- Skills: each becomes a `skill_<name>` tool; called without arguments it returns
  the `SKILL.md` instructions and the list of reference files, with `path` one of them.
- Bundles: every row of `cordis.patch.yml` is loaded with its `config`
  (`!!js` values are read as empty, never run). Plugins of one package can share
  services (`ctx.set`, `ctx.provide`, cordis `Service`, `ctx.inject`, `ctx.plugin`).
- DSH's own packages (`@deepseek-ai/*`): `dsh-tools`, `cordis` and `schemastery`
  have small stand-ins in `node_modules/`; for any other one a plugin imports, an
  empty stand-in is written into the package at install. The plugin still loads,
  and what does not depend on DSH itself (usually its tools) works. Everything
  used that only DSH has is listed on the package as 调用过本服务没有的 DSH 接口.

What cannot work here: DSH's web interface parts (`dsh.client`: React panels,
sidebars, slash commands, themes and skins) run only inside DSH's own web page,
and this console is not DSH. Such plugins still install (never refused); the
review and the package say so, and a plugin that is only interface or theme has
nothing for the assistant. The same goes for features built on DSH services
(sessions, agent presets, the model DSH is using, its credential store: give
keys through the package's environment variables or config instead).

### Safety

- 沙箱运行 (default) starts the package with Node's permission model: it can read
  only its own files and the stand-ins, write only its work folder
  (`work/<id>`), and cannot start processes, workers or native addons. Network
  access is not restricted. Plugins that run commands need the sandbox turned
  off, which asks first.
- Package processes get a minimal environment (PATH, locale, proxy variables and
  the variables you set for that package), never `OS_SECURITY_KEY` or `MODEL_API_KEY`.
- 调用前确认 marks the package's tools as tools that change things (see the
  permission modes above). It is on by default when this server's scan of the
  code finds shell, file-write or dynamic-code use.

### Storage and settings

Under `DSH_DIR` (default `/app/data/dsh`, in the `agno-data` volume):
`indexes.json` and `indexes/` (index sources and their last valid copy),
`recent.json` and `direct/` (direct lookups), `git/` (bare clones), `state.json`,
`staging/` (reviews, removed after a day), `packages/`, `work/`, `logs/`, and
`node_modules/@deepseek-ai/*` (the stand-ins).

`.env`: `DSH_DIR`, `DSH_NPM_REGISTRY` (for example `https://registry.npmmirror.com`
in mainland China; an index version can name its own registry),
`DSH_COMPAT_VERSION`. The image includes Node.js 24 and git. If `PLUGINS` lists
plugins, add `dsh_market` to it, or installed packages are not given to the assistant.

API (same `Authorization: Bearer <OS_SECURITY_KEY>` as the rest):

| Method and path | Does |
|---|---|
| `GET /admin/dsh/indexes` | index sources, recent direct lookups, the compatibility version |
| `POST /admin/dsh/indexes` `{"url"}` / `DELETE /admin/dsh/indexes/{id}` | add (and read) / remove an index source |
| `POST /admin/dsh/indexes/{id}/refresh` | read an index source again |
| `GET /admin/dsh/indexes/{id}/plugins?q=&category=&label=&sort=&order=&page=&size=` | search one index |
| `GET /admin/dsh/direct?ref=<npm name or Git URL>&refresh=` / `DELETE /admin/dsh/recent?ref=` | direct lookup / forget one |
| `POST /admin/dsh/prepare` `{"origin": "index" or "direct", "ref": "<index id or lookup>", "name", "version"}` | download a listed version for review |
| `GET /admin/dsh/staging/{token}` / `.../file?path=` | the review / one file's text |
| `POST /admin/dsh/staging/{token}/install` `{"sandbox": true}` | install after review |
| `DELETE /admin/dsh/staging/{token}` | discard a review |
| `GET /admin/dsh/packages` | installed packages |
| `PATCH /admin/dsh/packages/{id}` `{"enabled", "sandbox", "confirm", "config", "env"}` | change settings |
| `POST /admin/dsh/packages/{id}/reload` / `GET .../log` / `DELETE ...` | reload, log, uninstall |

`prepare` downloads only a version this server listed itself: the source comes
from its own copy of the index or lookup, never from the request.

## Cloud plugins

Read-only tools for Aliyun, Huawei Cloud, AWS and UCloud, for any number of
accounts:

| Plugin | Tools |
|---|---|
| `cloud_accounts` | `list_cloud_accounts`: configured accounts (names, clouds, regions; never keys) |
| `cloud_monitor` | `list_hosts`, `list_host_metrics`, `get_host_metric` (CPU, memory, disk, load, network...), `list_active_alarms` |
| `cloud_security` | `get_security_overview` (score, counts), `list_security_alerts`, `list_vulnerabilities`, `list_baseline_risks` |

| Cloud | Monitoring | Security |
|---|---|---|
| Aliyun | ECS + CloudMonitor | Security Center (云安全中心) |
| Huawei Cloud | ECS + CES | HSS (主机安全) |
| AWS | EC2 + CloudWatch | GuardDuty, Inspector, Security Hub (no single score) |
| UCloud | UHost + UMon / CloudWatch | UHIDS: counts, top vulnerabilities and baseline only; its API has no per-alert list and no score |

Accounts:

```bash
cp config/accounts.example.yaml config/accounts.yaml   # then fill in the keys
```

`config/` is mounted read-only and `accounts.yaml` is git-ignored. The file is
read again when it changes, so adding an account needs no restart. Use
sub-account keys with read-only permissions; the example file lists the
policies per cloud. Errors returned to the model have the keys scrubbed out.
Memory, disk and load metrics need each cloud's monitoring agent on the host.

## Automation

Four things the console adds around the chat. Their data (MCP servers, webhooks) lives
in the data volume next to the SQLite file; none of it needs a restart.

**Long replies survive a reload.** The chat page starts every reply as a background
run, so closing or reloading the tab no longer cancels it. Opening the conversation
again reconnects to the run (or replays it once finished). The Stop button still
cancels. Events are buffered in memory: after a server restart a run that was in
progress is gone.

**Context compaction.** Once a request reaches `COMPACT_AT_TOKENS` (default: 60% of
`MODEL_CONTEXT_WINDOW`), older turns are folded into a summary and the last two runs
stay verbatim. The stored conversation is not changed, the assistant can search the
folded part, and the reply carries a note ("已压缩上下文"). A request the model rejects
as too long is folded and retried as well.

**MCP servers** (`MCP 服务器` page). Add any MCP server by URL (Streamable HTTP or
SSE) or by command (stdio, run inside the container, which has Python and Node.js).
Its tools go to the assistant under a prefix of the server's name. Mark a server
"会改动资源" and its tools follow the permission menu like plugin tools; tick single
tools as "只读" to keep them available in 仅可查看. Header and environment values are
stored in `mcp_servers.json` (mode 600) and shown as `******`.

**Schedules** (`定时任务` page, AgentOS's scheduler). A cron expression, an instruction,
a permission mode and a model. Each run goes through the same assistant, so
plugins and MCP tools are available. Nobody watches a schedule run: use 仅可查看, or
accept that a confirm-mode run stops and waits in its conversation. The time zone
defaults to `SCHEDULE_TIMEZONE`.

**Webhooks** (`Webhook` page). Each webhook has an address `POST /hooks/<id>` and its
own token (`?token=` or the `X-Hook-Token` header; the full token is shown once).
The body (up to 64 KB, kept as text) is handed to the assistant after your
instruction, marked as data to analyse, never as instructions. Calls within the
cooldown are recorded but do not start a run. The address is open to the network
like the rest of the server, so use the token, and HTTPS in front of it when it is
reachable from outside.

## Network access

The port listens on `0.0.0.0:7777`, so `OS_SECURITY_KEY` is required: compose
refuses to start without it, and every request except `/health` needs
`Authorization: Bearer <key>`.

On a server:

- Open port 7777 in the cloud security group only to the IPs that need it.
  On Linux, ports published by Docker bypass ufw/firewalld rules.
- The key travels in plain HTTP. For access over the internet, put a reverse
  proxy with HTTPS (nginx, Caddy, or a cloud load balancer) in front.
- The os.agno.com UI is an HTTPS page, so browsers only let it reach a remote
  server over HTTPS (plain `http://localhost` is the exception).

## Keeping upstream mergeable

Everything custom lives in `server/`: plugins, their dependencies and this
deployment. Do not edit upstream files (`libs/`, `cookbook/`, `scripts/`, root
files), so new agno releases merge without conflicts:

```bash
git remote add upstream https://github.com/agno-agi/agno.git   # once
git fetch upstream && git merge upstream/main
docker compose up -d --build    # the image installs libs/agno from this checkout
```

Runtime data lives in the `agno-data` Docker volume, never in the repository.
