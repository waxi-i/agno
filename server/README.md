# Agno server (Docker Compose + plugins)

Runs AgentOS from the agno source in this repository, stores data in SQLite,
and loads features from `plugins/`.

## Start

```bash
cd server
cp .env.example .env      # fill in MODEL_API_KEY and OS_SECURITY_KEY
docker compose up -d --build
curl localhost:7777/health
```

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

## Database

Sessions, memory and traces are stored in SQLite at `/app/data/agno.db`, on the
`agno-data` volume, so they survive restarts and rebuilds. Back it up with:

```bash
docker compose cp agno:/app/data/agno.db ./agno-backup.db
```

SQLite suits one server process with modest traffic.

## Model

Set `MODEL_PROVIDER` and `MODEL_ID` in `.env`:

| MODEL_PROVIDER | Example MODEL_ID | Notes |
|---|---|---|
| `dashscope` | `qwen-plus` | In mainland China set `MODEL_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `deepseek` | `deepseek-chat` | Clear `MODEL_BASE_URL` |
| `openai` | `gpt-5.6-luna` | Clear `MODEL_BASE_URL` |
| `anthropic` | `claude-sonnet-5-5` | Clear `MODEL_BASE_URL` |
| `openai_like` | any | Any OpenAI-compatible endpoint; set `MODEL_BASE_URL` |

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

Cloud credentials go in `.env` (see `.env.example`), from a RAM / IAM
sub-account with only the permissions the plugin needs.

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
