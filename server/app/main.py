"""AgentOS entrypoint: one default assistant plus whatever the plugins contribute."""

import logging

from agno.agent import Agent
from agno.db.sqlite import SqliteDb
from agno.os import AgentOS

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

assistant = Agent(
    id="ops-assistant",
    name="Ops Assistant",
    model=create_model(),
    db=db,
    tools=plugins.tools,
    instructions=[
        "You are an operations assistant. Use the available tools to answer.",
        "Never guess resource IDs or results: call a tool or say you cannot.",
        "Reply in the user's language.",
    ],
    add_datetime_to_context=True,
    add_history_to_context=True,
    num_history_runs=5,
    markdown=True,
)

agent_os = AgentOS(
    id="agno-server",
    description=f"Agno server with plugins: {', '.join(plugins.names) or 'none'}",
    agents=[assistant, *plugins.agents],
)
app = agent_os.get_app()
