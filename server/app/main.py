"""AgentOS entrypoint: one default assistant plus whatever the plugins contribute."""

import logging
from pathlib import Path
from typing import Optional

from agno.agent import Agent, AgentFactory
from agno.db.sqlite import SqliteDb
from agno.factory import RequestContext
from agno.os import AgentOS
from pydantic import BaseModel, field_validator
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from app.admin_api import get_admin_router
from app.config import settings
from app.models import create_model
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


class ModelChoice(BaseModel):
    """factory_input of a run: the model to answer with, one of MODEL_ID / MODEL_IDS."""

    model: Optional[str] = None

    @field_validator("model")
    @classmethod
    def known_model(cls, value: Optional[str]) -> Optional[str]:
        if value and value not in settings.available_models():
            raise ValueError(f"unknown model '{value}', use one of: {', '.join(settings.available_models())}")
        return value


# Fail at startup, not on the first message, when the model settings are incomplete
create_model()


def build_assistant(ctx: RequestContext) -> Agent:
    """The assistant for one request, answering with the model the chat page picked."""
    choice = ctx.input if isinstance(ctx.input, ModelChoice) else ModelChoice()
    return Agent(
        name="Ops Assistant",
        model=create_model(choice.model),
        db=db,
        tools=plugins.tools,
        instructions=INSTRUCTIONS,
        add_datetime_to_context=True,
        add_history_to_context=True,
        num_history_runs=5,
        markdown=True,
    )


# A factory rather than a fixed Agent so each run can pick its model; the id is the
# one sessions are stored under, so earlier conversations stay with it
assistant = AgentFactory(
    id="ops-assistant",
    name="Ops Assistant",
    description="Operations assistant with every plugin's tools",
    db=db,
    factory=build_assistant,
    input_schema=ModelChoice,
)

agent_os = AgentOS(
    id="agno-server",
    description=f"Agno server with plugins: {', '.join(plugins.names) or 'none'}",
    agents=[assistant, *plugins.agents],
)
api = agent_os.get_app()
api.include_router(get_admin_router(plugins, agent_os.settings))

# Admin console: static pages (no secrets in them) that call the API with the
# access key the user logs in with. They are served beside the AgentOS app rather
# than inside it, because AgentOS requires the key on every path it serves.
console = Starlette(routes=[Mount("/ui", StaticFiles(directory=Path(__file__).parent / "static", html=True))])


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
    else:
        await api(scope, receive, send)
