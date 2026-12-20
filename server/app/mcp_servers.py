"""External MCP servers, added and removed in the admin console.

The list is kept in ``<data dir>/mcp_servers.json`` (next to the SQLite file), so
it survives rebuilds and needs no restart: every run reads it again. Each run gets
fresh ``MCPTools``; Agno connects them when the run starts and closes them after.

A server is marked either read-only or as changing things ("writes"). Tools of a
server that writes are treated like plugin tools that change something: left out
in readonly mode, confirmed one by one in confirm mode, run directly in full mode.
"""

import json
import logging
import re
import secrets
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from agno.tools.mcp import MCPTools

from app.config import settings

logger = logging.getLogger("server.mcp")

TRANSPORTS = ("streamable-http", "sse", "stdio")
MASK = "******"
_lock = threading.Lock()


@dataclass
class McpServer:
    id: str
    name: str
    transport: str = "streamable-http"
    url: str = ""
    command: str = ""  # stdio: the full command line, e.g. "npx -y @scope/server"
    headers: Dict[str, str] = field(default_factory=dict)  # secret values, never returned
    env: Dict[str, str] = field(default_factory=dict)  # stdio only, secret values, never returned
    writes: bool = True
    # For a server that writes: names of its tools (as the server names them) that only read,
    # so they are offered in readonly mode and run without confirmation
    readonly_tools: List[str] = field(default_factory=list)
    enabled: bool = True
    description: str = ""
    tools: List[Dict[str, str]] = field(default_factory=list)  # from the last successful test
    last_error: Optional[str] = None

    def public(self) -> Dict[str, Any]:
        data = asdict(self)
        data["headers"] = {key: MASK for key in self.headers}
        data["env"] = {key: MASK for key in self.env}
        return data


def _file() -> Path:
    return Path(settings.sqlite_file).parent / "mcp_servers.json"


def load_servers() -> List[McpServer]:
    path = _file()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [McpServer(**item) for item in raw]
    except Exception:
        logger.exception("Could not read %s; no MCP servers loaded", path)
        return []


def save_servers(servers: List[McpServer]) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([asdict(s) for s in servers], ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def new_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24] or "mcp"
    return f"{slug}-{secrets.token_hex(3)}"


def validate(server: McpServer) -> None:
    if not server.name.strip():
        raise ValueError("请填写名称")
    if server.transport not in TRANSPORTS:
        raise ValueError(f"传输方式只能是 {', '.join(TRANSPORTS)}")
    if server.transport == "stdio":
        if not server.command.strip():
            raise ValueError("stdio 方式需要填写启动命令")
    elif not re.match(r"^https?://", server.url.strip()):
        raise ValueError("地址必须以 http:// 或 https:// 开头")


def merge_secrets(new: Dict[str, str], old: Dict[str, str]) -> Dict[str, str]:
    """A value left as the mask keeps the stored secret; anything else replaces it."""
    return {key: (old.get(key, "") if value == MASK else value) for key, value in new.items() if key.strip()}


def update_servers(change) -> List[McpServer]:
    """Read, change and write the list under one lock."""
    with _lock:
        servers = load_servers()
        result = change(servers)
        save_servers(servers)
        return result if result is not None else servers


class ConfirmingMCPTools(MCPTools):
    """MCPTools whose tools ask for confirmation before they run, except the listed read-only ones."""

    def __init__(self, *args: Any, readonly_names: Optional[List[str]] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        prefix = (self.tool_name_prefix + "_") if self.tool_name_prefix else ""
        self._readonly_functions = {prefix + name for name in (readonly_names or [])}

    async def build_tools(self) -> None:
        await super().build_tools()
        for name, function in self.functions.items():
            function.requires_confirmation = name not in self._readonly_functions


def _prefix(server: McpServer) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", server.name)[:20].strip("_") or "mcp"


def make_toolkit(server: McpServer, confirm: bool = False, only: Optional[List[str]] = None) -> MCPTools:
    """confirm: tools other than the server's read-only ones need confirmation.
    only: offer just these tools (by the server's own names)."""
    common: Dict[str, Any] = {"timeout_seconds": 30, "tool_name_prefix": _prefix(server), "include_tools": only}
    if confirm:
        cls: Any = ConfirmingMCPTools
        common["readonly_names"] = server.readonly_tools
    else:
        cls = MCPTools
    if server.transport == "stdio":
        return cls(command=server.command, env=server.env or None, transport="stdio", **common)
    return cls(url=server.url, transport=server.transport, headers=server.headers or None, **common)


def toolkits_for_mode(mode: str) -> List[MCPTools]:
    """Toolkits of the enabled servers, as a run in this permission mode may use them."""
    result: List[MCPTools] = []
    for server in load_servers():
        if not server.enabled:
            continue
        try:
            if server.writes and mode == "readonly":
                # Only the tools marked read-only, if any
                if server.readonly_tools:
                    result.append(make_toolkit(server, only=server.readonly_tools))
                continue
            result.append(make_toolkit(server, confirm=server.writes and mode == "confirm"))
        except Exception:
            logger.exception("MCP server '%s' could not be set up", server.name)
    return result


async def probe(server: McpServer) -> List[Dict[str, str]]:
    """Connect once and list the server's tools."""
    toolkit = make_toolkit(server)
    prefix = _prefix(server) + "_"
    try:
        if not await toolkit.connect():
            raise RuntimeError("连接失败，请检查地址、命令或认证信息；详细原因见服务日志")
        return [
            {
                # The server's own name: what readonly_tools lists
                "name": name[len(prefix) :] if name.startswith(prefix) else name,
                "description": ((function.description or "").strip().splitlines() or [""])[0][:200],
            }
            for name, function in toolkit.functions.items()
        ]
    finally:
        try:
            await toolkit.close()
        except Exception:
            pass
