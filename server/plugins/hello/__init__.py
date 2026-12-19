"""Example plugin: copy this folder to start a new one."""

from datetime import datetime, timezone

from agno.agent import Agent


def get_server_time() -> str:
    """Return the current UTC time of the server, in ISO 8601 format."""
    return datetime.now(timezone.utc).isoformat()


def get_tools() -> list:
    return [get_server_time]


def get_agents(ctx) -> list:
    return [
        Agent(
            id="hello-agent",
            name="Hello Agent",
            model=ctx.create_model(),
            db=ctx.db,
            tools=[get_server_time],
            instructions="You are a demo agent from the hello plugin. Answer briefly.",
        )
    ]
