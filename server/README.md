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
