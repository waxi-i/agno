"""Bridge from installed dsh-market packages to Agno tools.

Every enabled dsh package becomes Agno Functions in one Toolkit, built from the
manifest recorded at install time, so starting the server runs no package code.
A package's Node process starts on its first tool call and is kept for later
calls. The Toolkit is updated in place when packages are installed, enabled or
removed, so changes reach the next run without a restart.

A skill (SKILL.md) a package registers becomes a ``skill_<name>`` tool that returns
the skill's instructions, or one of its reference files, when the model calls it.
"""

import asyncio
import atexit
import itertools
import json
import logging
import re
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

from agno.tools.function import Function
from agno.tools.toolkit import Toolkit

from app.dsh import store

logger = logging.getLogger("server.dsh")

DEFAULT_TIMEOUT = 120.0
MAX_TIMEOUT = 600.0
MAX_RESULT = 100_000


class PackageProcess:
    """One package's Node process, speaking JSON lines over stdin/stdout."""

    def __init__(self, pid: str, package: Dict[str, Any]):
        self.pid = pid
        work = store.DSH_DIR / "work" / pid
        work.mkdir(parents=True, exist_ok=True)
        cmd = [store.NODE, *(store.sandbox_flags(pid) if package.get("sandbox", True) else [])]
        cmd += [str(store.RUNNER), str(store.DSH_DIR / "packages" / pid)]
        env = store._minimal_env(package.get("env"), home=work)
        env["DSH_PLUGIN_CONFIG"] = json.dumps(package.get("config") or {})
        env["DSH_PLUGIN_ENTRIES"] = json.dumps(package.get("entries") or None)
        self.log = open(store.DSH_DIR / "logs" / f"{pid}.log", "a", encoding="utf-8", buffering=1)
        self.log.write(f"--- start {store._now()}\n")
        self.proc = subprocess.Popen(
            cmd,
            cwd=work,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self.ids = itertools.count(1)
        self.pending: Dict[int, Dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.ready_error: Optional[str] = None
        threading.Thread(target=self._read, name=f"dsh-{pid}", daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("type") == "ready":
                self.ready.set()
            elif message.get("type") == "error":
                self.ready_error = message.get("error") or "load failed"
                self.ready.set()
            elif "id" in message:
                waiter = self.pending.get(message["id"])
                if waiter:
                    waiter["result"] = message
                    waiter["event"].set()
        # The process ended: wake everyone still waiting
        self.ready_error = self.ready_error or f"插件进程已退出（退出码 {self.proc.poll()}），详见日志"
        self.ready.set()
        for waiter in list(self.pending.values()):
            waiter["result"] = {"ok": False, "error": self.ready_error}
            waiter["event"].set()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def call(self, name: str, args: Dict[str, Any], timeout: float) -> str:
        if not self.ready.wait(60):
            raise RuntimeError("插件启动超时")
        if self.ready_error or not self.alive():
            raise RuntimeError(self.ready_error or "插件进程已退出")
        request_id = next(self.ids)
        waiter: Dict[str, Any] = {"event": threading.Event(), "result": None}
        self.pending[request_id] = waiter
        try:
            with self.lock:
                assert self.proc.stdin is not None
                self.proc.stdin.write(
                    json.dumps({"id": request_id, "method": "call", "name": name, "args": args}) + "\n"
                )
                self.proc.stdin.flush()
            if not waiter["event"].wait(timeout):
                with self.lock:
                    self.proc.stdin.write(json.dumps({"method": "cancel", "target": request_id}) + "\n")
                    self.proc.stdin.flush()
                raise RuntimeError(f"工具 {name} 超时（{int(timeout)} 秒）")
        finally:
            self.pending.pop(request_id, None)
        result = waiter["result"] or {}
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "工具调用失败")
        return result.get("text") or ""

    def stop(self) -> None:
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()


_processes: Dict[str, PackageProcess] = {}
_processes_lock = threading.Lock()


def _process(pid: str) -> PackageProcess:
    with _processes_lock:
        process = _processes.get(pid)
        if process is None or not process.alive():
            if process is not None:
                process.stop()
            process = PackageProcess(pid, store.get_package(pid))
            _processes[pid] = process
        return process


def stop(pid: str) -> None:
    with _processes_lock:
        process = _processes.pop(pid, None)
    if process:
        process.stop()


@atexit.register
def _stop_all() -> None:
    for pid in list(_processes):
        stop(pid)


# ---------------------------------------------------------------------------
# Agno functions
# ---------------------------------------------------------------------------


def _tool_name(name: str) -> str:
    # Model APIs accept ^[a-zA-Z0-9_-]{1,64}$
    return (re.sub(r"[^A-Za-z0-9_-]", "_", name) or "tool")[:64]


def _make_call(pid: str, tool: str, timeout: float):
    def call(**kwargs: Any) -> str:
        try:
            text = _process(pid).call(tool, kwargs, timeout)
        except Exception as error:  # returned to the model as the tool result
            return f"Error: {error}"
        if len(text) > MAX_RESULT:
            text = text[:MAX_RESULT] + f"\n...（结果过长，已截断，原长 {len(text)} 字符）"
        return text

    async def acall(**kwargs: Any) -> str:
        return await asyncio.to_thread(call, **kwargs)

    return call, acall


def _make_skill(pid: str, skill: Dict[str, Any]):
    package_dir = (store.DSH_DIR / "packages" / pid).resolve()
    resource_dir = Path(skill["resource_dir"]).resolve() if skill.get("resource_dir") else package_dir
    if not resource_dir.is_relative_to(package_dir):
        resource_dir = package_dir

    def call(path: Optional[str] = None) -> str:
        if not path:
            files = sorted(
                p.relative_to(resource_dir).as_posix()
                for p in resource_dir.rglob("*")
                if p.is_file()
                and "node_modules" not in p.parts
                and p.suffix in (".md", ".txt", ".json", ".yaml", ".yml")
            )[:200]
            listing = "\n".join(f"- {f}" for f in files)
            return f"{skill.get('content') or ''}\n\n---\nReference files (pass one as `path` to read it):\n{listing}"
        target = (resource_dir / path).resolve()
        if not target.is_relative_to(resource_dir) or not target.is_file():
            return f"Error: no file {path} in this skill"
        return target.read_text(encoding="utf-8", errors="replace")[:MAX_RESULT]

    async def acall(path: Optional[str] = None) -> str:
        return await asyncio.to_thread(call, path)

    return call, acall


def _functions_for(pid: str, package: Dict[str, Any], taken: set) -> List[tuple]:
    out = []
    label = package.get("npm") or pid

    def unique(name: str) -> str:
        name = _tool_name(name)
        if name in taken:
            name = _tool_name(f"{name}_{pid}")
        taken.add(name)
        return name

    manifest = package.get("manifest") or {}
    for tool in manifest.get("tools") or []:
        timeout = min(MAX_TIMEOUT, (tool.get("timeout_ms") or DEFAULT_TIMEOUT * 1000) / 1000)
        call, acall = _make_call(pid, tool["name"], timeout)
        writes = bool(package.get("confirm")) and tool.get("read_only") is not True
        common = dict(
            name=unique(tool["name"]),
            description=f"{tool.get('description') or ''}\n(dsh plugin: {label})".strip(),
            parameters=tool.get("parameters") or {"type": "object", "properties": {}},
            skip_entrypoint_processing=True,
            requires_confirmation=writes,
        )
        out.append((Function(entrypoint=call, **common), Function(entrypoint=acall, **common)))
    for skill in manifest.get("skills") or []:
        call, acall = _make_skill(pid, skill)
        common = dict(
            name=unique(f"skill_{skill['name']}"),
            description=(
                f"Skill '{skill['name']}': {skill.get('description') or ''} "
                "Call it with no arguments to load the full instructions before doing such a task; "
                "pass `path` to read one of its reference files."
            ),
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "A reference file listed by the skill"}},
            },
            skip_entrypoint_processing=True,
        )
        out.append((Function(entrypoint=call, **common), Function(entrypoint=acall, **common)))
    return out


class DshToolkit(Toolkit):
    """The tools of every enabled dsh package; rebuilt in place by reload()."""

    def __init__(self) -> None:
        super().__init__(name="dsh_market", tools=[])
        self.by_package: Dict[str, List[str]] = {}

    def rebuild(self) -> None:
        functions: Dict[str, Function] = OrderedDict()
        async_functions: Dict[str, Function] = OrderedDict()
        by_package: Dict[str, List[str]] = {}
        taken: set = set()
        try:
            packages = store.load_state()["packages"]
        except (OSError, ValueError):
            logger.exception("Could not read the dsh package state")
            packages = {}
        for pid, package in packages.items():
            if not package.get("enabled") or package.get("status") != "ok":
                continue
            for sync_fn, async_fn in _functions_for(pid, package, taken):
                functions[sync_fn.name] = sync_fn
                async_functions[async_fn.name] = async_fn
                by_package.setdefault(pid, []).append(sync_fn.name)
        # Swap the contents, not the dicts: the plugin list holds this object
        self.functions.clear()
        self.functions.update(functions)
        self.async_functions.clear()
        self.async_functions.update(async_functions)
        self.requires_confirmation_tools = [n for n, f in functions.items() if f.requires_confirmation]
        self.by_package = by_package


_toolkit: Optional[DshToolkit] = None
active = False  # True once the dsh_market plugin handed the toolkit to the assistant


def toolkit() -> DshToolkit:
    global _toolkit
    if _toolkit is None:
        store.ensure_layout()
        _toolkit = DshToolkit()
        _toolkit.rebuild()
    return _toolkit


def reload() -> None:
    if _toolkit is not None:
        _toolkit.rebuild()


def plugin_infos() -> List[Dict[str, Any]]:
    """Installed packages in the shape of the admin console's plugin list."""
    kit = toolkit()
    infos = []
    for pid, package in store.load_state()["packages"].items():
        names = kit.by_package.get(pid, [])
        tools = [
            {
                "name": name,
                "description": (kit.functions[name].description or "").strip().splitlines()[0],
                "writes": bool(kit.functions[name].requires_confirmation),
            }
            for name in names
        ]
        if package.get("status") != "ok":
            status = "failed"
        elif not package.get("enabled"):
            status = "disabled"
        else:
            status = "loaded"
        infos.append(
            {
                "name": f"dsh:{package.get('npm')}",
                "status": status,
                "tools": tools,
                "agents": [],
                "error": package.get("error"),
                "source": "dsh-market",
                "version": package.get("version"),
            }
        )
    return infos
