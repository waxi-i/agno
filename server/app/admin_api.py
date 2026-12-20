"""Read-only endpoints for the admin console: plugin details and server status."""

from dataclasses import asdict
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any, Dict, List

from agno.os.auth import get_authentication_dependency
from agno.os.settings import AgnoAPISettings
from fastapi import APIRouter, Depends

from app.config import settings
from app.dsh.api import add_dsh_routes, merge_plugin_infos
from app.permissions import DEFAULT_MODE, MODES, writing_tool_names
from app.plugins import LoadedPlugins

STARTED_AT = datetime.now(timezone.utc)


def get_admin_router(plugins: LoadedPlugins, api_settings: AgnoAPISettings) -> APIRouter:
    # Same OS_SECURITY_KEY check as the built-in AgentOS routes
    router = APIRouter(
        prefix="/admin", tags=["Admin"], dependencies=[Depends(get_authentication_dependency(api_settings))]
    )

    @router.get("/plugins")
    async def list_plugins() -> List[Dict[str, Any]]:
        # Packages installed from the dsh market are listed one by one
        return merge_plugin_infos([asdict(info) for info in plugins.infos])

    # dsh plugin market: browse, review, install (app/dsh/api.py)
    add_dsh_routes(router)

    @router.get("/models")
    async def list_models() -> Dict[str, Any]:
        # Agents whose runs take {"model": ...} as factory_input
        return {
            "default": settings.model_id,
            "models": settings.available_models(),
            "context_window": settings.model_context_window,
            "agents": ["ops-assistant"],
            "modes": list(MODES),
            "default_mode": DEFAULT_MODE,
            "writing_tools": writing_tool_names(plugins.tools),
        }

    @router.get("/status")
    async def status() -> Dict[str, Any]:
        db_file = Path(settings.sqlite_file)
        return {
            "agno_version": version("agno"),
            "started_at": STARTED_AT.isoformat(),
            # The API key is never returned
            "model": {"base_url": settings.model_base_url, "id": settings.model_id, "ids": settings.available_models()},
            "database": {
                "type": "sqlite",
                "file": str(db_file),
                "size_bytes": db_file.stat().st_size if db_file.exists() else 0,
            },
            "plugins": {
                "loaded": sum(info.status == "loaded" for info in plugins.infos),
                "failed": sum(info.status != "loaded" for info in plugins.infos),
            },
        }

    return router
