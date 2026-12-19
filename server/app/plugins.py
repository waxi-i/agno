"""Plugin loader.

A plugin is a Python package (a folder with __init__.py) or a single .py file in
the plugins directory. It may define either or both of:

    def get_tools() -> list:
        # Tools (plain functions or Toolkits) given to the default assistant.

    def get_agents(ctx: PluginContext) -> list:
        # Standalone agents served by AgentOS next to the default assistant.

Names starting with "_" or "." are ignored.
"""

import importlib
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List

from agno.agent import Agent
from agno.db.base import BaseDb
from agno.models.base import Model

logger = logging.getLogger("server.plugins")


@dataclass
class PluginContext:
    db: BaseDb
    create_model: Callable[..., Model]


@dataclass
class LoadedPlugins:
    names: List[str] = field(default_factory=list)
    tools: List[Any] = field(default_factory=list)
    agents: List[Agent] = field(default_factory=list)


def _discover(plugins_dir: Path) -> List[str]:
    names = []
    for entry in sorted(plugins_dir.iterdir()):
        if entry.name.startswith(("_", ".")):
            continue
        if entry.is_dir() and (entry / "__init__.py").exists():
            names.append(entry.name)
        elif entry.is_file() and entry.suffix == ".py":
            names.append(entry.stem)
    return names


def load_plugins(plugins_dir: str, enabled: List[str], ctx: PluginContext, strict: bool = False) -> LoadedPlugins:
    root = Path(plugins_dir)
    loaded = LoadedPlugins()
    if not root.is_dir():
        logger.warning("Plugins directory %s does not exist; no plugins loaded", root)
        return loaded

    # Import each plugin as "<plugins dir name>.<plugin>" so plugin names never
    # shadow standard-library or installed modules
    if str(root.parent) not in sys.path:
        sys.path.insert(0, str(root.parent))

    available = _discover(root)
    missing = [name for name in enabled if name not in available]
    if missing:
        message = f"Plugins listed in PLUGINS were not found in {root}: {', '.join(missing)}"
        if strict:
            raise RuntimeError(message)
        logger.error(message)

    for name in enabled or available:
        if name not in available:
            continue
        try:
            module = importlib.import_module(f"{root.name}.{name}")
            tools = list(module.get_tools()) if hasattr(module, "get_tools") else []
            agents = list(module.get_agents(ctx)) if hasattr(module, "get_agents") else []
        except Exception:
            if strict:
                raise
            logger.exception("Plugin '%s' failed to load and was skipped", name)
            continue
        loaded.names.append(name)
        loaded.tools.extend(tools)
        loaded.agents.extend(agents)
        logger.info("Loaded plugin '%s': %d tools, %d agents", name, len(tools), len(agents))
    return loaded
