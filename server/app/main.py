"""AgentOS entrypoint: one default assistant plus whatever the plugins contribute."""

import logging
from pathlib import Path
from typing import Optional

from agno.agent import Agent, AgentFactory
from agno.compaction import Compaction
from agno.db.sqlite import SqliteDb
from agno.factory import RequestContext
from agno.os import AgentOS
from agno.os.auth import get_authentication_dependency
from agno.os.routers.agents.router import _resume_stream_generator
from fastapi import APIRouter, Depends, Form
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, field_validator
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app import mcp_servers
from app.admin_api import get_admin_router
from app.automation_api import get_automation_router, receive_hook
from app.config import settings
from app.models import create_model
from app.permissions import DEFAULT_MODE, MODES, tools_for_mode
from app.plugins import PluginContext, load_plugins

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

db = SqliteDb(id="agno-server-db", db_file=settings.sqlite_file)

plugins = load_plugins(
    plugins_dir=settings.plugins_dir,
    enabled=settings.enabled_plugins,
    ctx=PluginContext(db=db, create_model=create_model),
    strict=settings.plugins_strict,
)

INSTRUCTIONS = [
    "You are an operations assistant. Use the available tools to answer.",
    "Never guess resource IDs or results: call a tool or say you cannot.",
    "Reply in the user's language.",
    "For cloud questions without a named account, call list_cloud_accounts first; ask the user if several accounts fit.",
]


class RunOptions(BaseModel):
    """factory_input of a run: the model to answer with (one of MODEL_ID / MODEL_IDS)
    and the permission mode for plugin tools (see app/permissions.py)."""

    model: Optional[str] = None
    mode: str = DEFAULT_MODE

    @field_validator("mode")
    @classmethod
    def known_mode(cls, value: str) -> str:
        if value not in MODES:
            raise ValueError(f"unknown mode '{value}', use one of: {', '.join(MODES)}")
        return value

    @field_validator("model")
    @classmethod
    def known_model(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in settings.available_models():
            raise ValueError(f"unknown model '{value}', use one of: {', '.join(settings.available_models())}")
        return value


# Fail at startup, not on the first message, when the model settings are incomplete
create_model()


def build_assistant(ctx: RequestContext) -> Agent:
    """The assistant for one request, with the model and permission mode the chat page picked."""
    options = ctx.input if isinstance(ctx.input, RunOptions) else RunOptions()
    if options.model is None and ctx.request:
        # Continuing a paused run sends no factory_input, so the default mode (confirm)
        # applies: the run paused because a tool asked for confirmation. The model it
        # was started with comes as a query parameter instead.
        model = ctx.request.query_params.get("model")
        if model in settings.available_models():
            options = options.model_copy(update={"model": model})
    threshold = settings.compaction_threshold()
    return Agent(
        name="Ops Assistant",
        model=create_model(options.model),
        db=db,
        # Plugin tools, then the MCP servers added in the console
        tools=[*tools_for_mode(plugins.tools, options.mode), *mcp_servers.toolkits_for_mode(options.mode)],
        instructions=INSTRUCTIONS,
        add_datetime_to_context=True,
        add_history_to_context=True,
        num_history_runs=5,
        # Past the threshold, older turns are folded into a summary (the stored
        # conversation is kept whole); a request the model rejects as too long is
        # folded and retried either way
        compaction=Compaction(
            model=create_model(options.model),
            compact_at_tokens=threshold or None,
            uncompacted_runs=2,
            on_context_overflow=True,
            search_compacted_messages=True,
        ),
        markdown=True,
    )


# A factory rather than a fixed Agent so each run can pick its model and mode; the id is the
# one sessions are stored under, so earlier conversations stay with it
assistant = AgentFactory(
    id="ops-assistant",
    name="Ops Assistant",
    description="Operations assistant with every plugin's tools",
    db=db,
    factory=build_assistant,
    input_schema=RunOptions,
)

agent_os = AgentOS(
    id="agno-server",
    description=f"Agno server with plugins: {', '.join(plugins.names) or 'none'}",
    agents=[assistant, *plugins.agents],
    # The OS-level database holds schedules and their run history
    db=db,
    # Cron schedules (the /schedules API and the console's 定时任务 page). The
    # scheduler calls the API inside the container, on uvicorn's port.
    scheduler=True,
    scheduler_base_url="http://127.0.0.1:7777",
)
api = agent_os.get_app()
api.include_router(get_admin_router(plugins, agent_os.settings))
api.include_router(get_automation_router(agent_os.settings))

# Reconnect to a run of the assistant: AgentOS's own /resume does not serve factory
# agents, so this one builds the assistant and replays the run's events (live while it
# is still running, from the database once it has finished). Runs started with
# background=true keep going when the page that started them is closed or reloaded.
resume_router = APIRouter(prefix="/admin", dependencies=[Depends(get_authentication_dependency(agent_os.settings))])


@resume_router.post("/runs/{run_id}/resume")
async def resume_run(run_id: str, session_id: str = Form(...), last_event_index: Optional[int] = Form(None)):
    agent = assistant.resolve(RequestContext(session_id=session_id), expected_type=Agent)
    return StreamingResponse(
        _resume_stream_generator(agent, run_id, last_event_index, session_id),
        media_type="text/event-stream",
    )


api.include_router(resume_router)

# Admin console: static pages (no secrets in them) that call the API with the
# access key the user logs in with. They are served beside the AgentOS app rather
# than inside it, because AgentOS requires the key on every path it serves.
console = Starlette(routes=[Mount("/ui", StaticFiles(directory=Path(__file__).parent / "static", html=True))])
# Webhook receiver: each webhook checks its own token, so it is not behind the access key
hooks = Starlette(routes=[Route("/hooks/{hook_id}", receive_hook, methods=["POST", "GET"])])


async def app(scope, receive, send):
    """ASGI entrypoint: /ui to the console, everything else (lifespan included) to AgentOS."""
    if scope["type"] == "http" and (scope["path"] == "/ui" or scope["path"].startswith("/ui/")):

        async def send_revalidated(message):
            # Browsers re-check console files on every load (a 304 when unchanged),
            # so an updated console is picked up without a hard refresh
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"cache-control", b"no-cache")]
            await send(message)

        await console(scope, receive, send_revalidated)
    elif scope["type"] == "http" and scope["path"].startswith("/hooks/"):
        await hooks(scope, receive, send)
    else:
        await api(scope, receive, send)
