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
from app.plugins import LoadedPlugins

STARTED_AT = datetime.now(timezone.utc)


def get_admin_router(plugins: LoadedPlugins, api_settings: AgnoAPISettings) -> APIRouter:
    # Same OS_SECURITY_KEY check as the built-in AgentOS routes
    router = APIRouter(
        prefix="/admin", tags=["Admin"], dependencies=[Depends(get_authentication_dependency(api_settings))]
    )

    @router.get("/plugins")
    async def list_plugins() -> List[Dict[str, Any]]:
        return [asdict(info) for info in plugins.infos]

    @router.get("/models")
    async def list_models() -> Dict[str, Any]:
        # Agents whose runs take {"model": ...} as factory_input
        return {"default": settings.model_id, "models": settings.available_models(), "agents": ["ops-assistant"]}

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
