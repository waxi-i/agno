"""Admin endpoints for MCP servers and webhooks, plus the public webhook receiver.

The admin routes use the same OS_SECURITY_KEY check as the AgentOS routes. The
receiver (``/hooks/<id>``) sits outside that check: each webhook has its own token,
sent as ``?token=`` or the ``X-Hook-Token`` header.
"""

from typing import Any, Dict, List, Optional

from agno.os.auth import get_authentication_dependency
from agno.os.settings import AgnoAPISettings
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from app import mcp_servers, webhooks
from app.config import settings
from app.permissions import MODES


class McpServerIn(BaseModel):
    name: str
    transport: str = "streamable-http"
    url: str = ""
    command: str = ""
    headers: Dict[str, str] = Field(default_factory=dict)
    env: Dict[str, str] = Field(default_factory=dict)
    writes: bool = True
    readonly_tools: List[str] = Field(default_factory=list)
    enabled: bool = True
    description: str = ""


class WebhookIn(BaseModel):
    name: str
    instruction: str
    mode: str = "readonly"
    model: Optional[str] = None
    session: str = "new"
    cooldown_seconds: int = Field(60, ge=0, le=86400)
    enabled: bool = True


def _check_hook(data: WebhookIn) -> None:
    if not data.name.strip() or not data.instruction.strip():
        raise HTTPException(400, "请填写名称和处理说明")
    if data.mode not in MODES:
        raise HTTPException(400, f"权限只能是 {', '.join(MODES)}")
    if data.model and data.model not in settings.available_models():
        raise HTTPException(400, "模型不在 MODEL_ID / MODEL_IDS 中")
    if data.session not in ("new", "shared"):
        raise HTTPException(400, "会话方式只能是 new 或 shared")


def get_automation_router(api_settings: AgnoAPISettings) -> APIRouter:
    router = APIRouter(
        prefix="/admin", tags=["Admin"], dependencies=[Depends(get_authentication_dependency(api_settings))]
    )

    @router.get("/automation")
    async def automation_info() -> Dict[str, Any]:
        """Defaults the schedule and webhook pages need."""
        return {
            "timezone": settings.schedule_timezone,
            "models": settings.available_models(),
            "modes": list(MODES),
            "compact_at_tokens": settings.compaction_threshold(),
        }

    # ---- MCP servers -------------------------------------------------------

    @router.get("/mcp")
    async def list_mcp() -> List[Dict[str, Any]]:
        return [server.public() for server in mcp_servers.load_servers()]

    @router.post("/mcp")
    async def add_mcp(data: McpServerIn) -> Dict[str, Any]:
        server = mcp_servers.McpServer(id=mcp_servers.new_id(data.name), **data.model_dump())
        server.headers = mcp_servers.merge_secrets(server.headers, {})
        server.env = mcp_servers.merge_secrets(server.env, {})
        try:
            mcp_servers.validate(server)
        except ValueError as error:
            raise HTTPException(400, str(error))
        mcp_servers.update_servers(lambda servers: servers.append(server))
        return server.public()

    @router.patch("/mcp/{server_id}")
    async def edit_mcp(server_id: str, data: McpServerIn) -> Dict[str, Any]:
        def change(servers):
            for index, old in enumerate(servers):
                if old.id == server_id:
                    fields = data.model_dump()
                    fields["headers"] = mcp_servers.merge_secrets(data.headers, old.headers)
                    fields["env"] = mcp_servers.merge_secrets(data.env, old.env)
                    new = mcp_servers.McpServer(id=old.id, tools=old.tools, last_error=old.last_error, **fields)
                    mcp_servers.validate(new)
                    servers[index] = new
                    return new
            raise HTTPException(404, "找不到这个 MCP 服务器")

        try:
            return mcp_servers.update_servers(change).public()
        except ValueError as error:
            raise HTTPException(400, str(error))

    @router.delete("/mcp/{server_id}")
    async def delete_mcp(server_id: str) -> Dict[str, str]:
        mcp_servers.update_servers(
            lambda servers: servers.__setitem__(slice(None), [s for s in servers if s.id != server_id])
        )
        return {"status": "deleted"}

    @router.post("/mcp/{server_id}/test")
    async def test_mcp(server_id: str) -> Dict[str, Any]:
        server = next((s for s in mcp_servers.load_servers() if s.id == server_id), None)
        if server is None:
            raise HTTPException(404, "找不到这个 MCP 服务器")
        try:
            tools, error = await mcp_servers.probe(server), None
        except BaseException as exc:  # connection errors arrive as exception groups too
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            tools, error = None, (str(exc) or type(exc).__name__)[:500]

        def change(servers):
            for item in servers:
                if item.id == server_id:
                    item.last_error = error
                    if tools is not None:
                        item.tools = tools
                    return item

        updated = mcp_servers.update_servers(change)
        return {"ok": error is None, "error": error, "server": updated.public()}

    # ---- Webhooks ----------------------------------------------------------

    @router.get("/webhooks")
    async def list_hooks() -> List[Dict[str, Any]]:
        return [hook.public() for hook in webhooks.load_hooks()]

    @router.post("/webhooks")
    async def add_hook(data: WebhookIn) -> Dict[str, Any]:
        _check_hook(data)
        hook = webhooks.Webhook(id=webhooks.new_id(data.name), token=webhooks.new_token(), **data.model_dump())
        webhooks.update_hooks(lambda hooks: hooks.append(hook))
        # The full token is returned this once
        return {**hook.public(), "token": hook.token}

    @router.patch("/webhooks/{hook_id}")
    async def edit_hook(hook_id: str, data: WebhookIn) -> Dict[str, Any]:
        _check_hook(data)

        def change(hooks):
            for hook in hooks:
                if hook.id == hook_id:
                    for key, value in data.model_dump().items():
                        setattr(hook, key, value)
                    return hook
            raise HTTPException(404, "找不到这个 Webhook")

        return webhooks.update_hooks(change).public()

    @router.post("/webhooks/{hook_id}/token")
    async def reset_token(hook_id: str) -> Dict[str, str]:
        token = webhooks.new_token()

        def change(hooks):
            for hook in hooks:
                if hook.id == hook_id:
                    hook.token = token
                    return hook
            raise HTTPException(404, "找不到这个 Webhook")

        webhooks.update_hooks(change)
        return {"token": token}

    @router.delete("/webhooks/{hook_id}")
    async def delete_hook(hook_id: str) -> Dict[str, str]:
        webhooks.update_hooks(lambda hooks: hooks.__setitem__(slice(None), [h for h in hooks if h.id != hook_id]))
        return {"status": "deleted"}

    return router


async def receive_hook(request: Request) -> JSONResponse:
    """POST /hooks/<id>: the public receiver."""
    if request.method != "POST":
        return JSONResponse({"detail": "Use POST"}, status_code=405)
    hook_id = request.path_params["hook_id"]
    token = request.headers.get("x-hook-token") or request.query_params.get("token")
    if int(request.headers.get("content-length") or 0) > 1024 * 1024:
        return JSONResponse({"detail": "Body too large"}, status_code=413)
    body = await request.body()
    result = await webhooks.handle_call(hook_id, token, body, request.headers.get("content-type", ""))
    return JSONResponse(result["body"], status_code=result["status"])
