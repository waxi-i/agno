"""Admin endpoints for installing dsh plugins, added to the /admin router (same
OS_SECURITY_KEY check). The administrator adds index sources (format 1 plugin
index URLs) or looks up an npm package or Git repository directly, then picks a
version. Installing takes three steps on purpose: the console shows the source and
asks for confirmation, prepare downloads the package for review, and install runs
it only after the administrator confirmed again."""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.dsh import bridge, sources, store

MASK = "******"


class IndexBody(BaseModel):
    url: str


class PrepareBody(BaseModel):
    # Where the version was listed: "index" (ref = index source id) or "direct"
    # (ref = the npm name or repository looked up). The source itself is looked up
    # on the server, never taken from the browser.
    origin: str
    ref: str
    name: str
    version: str


class InstallBody(BaseModel):
    sandbox: bool = True


class PackageUpdate(BaseModel):
    enabled: Optional[bool] = None
    sandbox: Optional[bool] = None
    confirm: Optional[bool] = None
    config: Optional[Dict[str, Any]] = None
    # Values equal to the mask keep the stored value
    env: Optional[Dict[str, str]] = None


def _public(package: Dict[str, Any]) -> Dict[str, Any]:
    # Environment values may be API keys: only their names leave the server
    return {**package, "env": {name: MASK for name in package.get("env") or {}}}


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except store.DshError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def add_dsh_routes(router: APIRouter) -> None:
    # Plain (sync) handlers: FastAPI runs them in a thread pool, so downloads and
    # npm never block the event loop

    @router.get("/dsh/indexes")
    def dsh_indexes() -> Dict[str, Any]:
        exists = store.DSH_DIR.exists()
        return {
            "active": bridge.active,
            "compat_version": sources.COMPAT_VERSION,
            "indexes": sources.list_indexes() if exists else [],
            "recent": sources.recent() if exists else [],
        }

    @router.post("/dsh/indexes")
    def dsh_add_index(body: IndexBody) -> Dict[str, Any]:
        return _run(sources.add_index, body.url)

    @router.delete("/dsh/indexes/{index_id}")
    def dsh_remove_index(index_id: str) -> Dict[str, Any]:
        _run(sources.remove_index, index_id)
        return {"ok": True}

    @router.post("/dsh/indexes/{index_id}/refresh")
    def dsh_refresh_index(index_id: str) -> Dict[str, Any]:
        return _run(sources.refresh_index, index_id)

    @router.get("/dsh/indexes/{index_id}/plugins")
    def dsh_browse(
        index_id: str, q: str = "", category: str = "", label: str = "", sort: str = "", order: str = "",
        page: int = 1, size: int = 24,
    ) -> Dict[str, Any]:  # fmt: skip
        result = _run(sources.browse, index_id, q, category, label, sort, order, page, size)
        result["active"] = bridge.active
        return result

    @router.get("/dsh/direct")
    def dsh_direct(ref: str, refresh: bool = False) -> Dict[str, Any]:
        result = _run(sources.resolve, ref, refresh)
        result["active"] = bridge.active
        return result

    @router.delete("/dsh/recent")
    def dsh_forget(ref: str) -> Dict[str, Any]:
        _run(sources.forget, ref)
        return {"ok": True}

    @router.post("/dsh/prepare")
    def dsh_prepare(body: PrepareBody) -> Dict[str, Any]:
        return _run(store.prepare, body.origin, body.ref, body.name, body.version)

    @router.get("/dsh/staging/{token}")
    def dsh_review(token: str) -> Dict[str, Any]:
        return _run(store.review, token)

    @router.get("/dsh/staging/{token}/file")
    def dsh_staged_file(token: str, path: str) -> Dict[str, Any]:
        return _run(store.staged_file, token, path)

    @router.delete("/dsh/staging/{token}")
    def dsh_discard(token: str) -> Dict[str, Any]:
        _run(store.discard, token)
        return {"ok": True}

    @router.post("/dsh/staging/{token}/install")
    def dsh_install(token: str, body: InstallBody) -> Dict[str, Any]:
        return _public(_run(store.install, token, sandbox=body.sandbox))

    @router.get("/dsh/packages")
    def dsh_packages() -> Dict[str, Any]:
        packages = store.load_state()["packages"] if store.DSH_DIR.exists() else {}
        return {
            "active": bridge.active,
            "dir": str(store.DSH_DIR),
            "packages": [_public(p) for p in packages.values()],
        }

    @router.patch("/dsh/packages/{pid}")
    def dsh_update(pid: str, body: PackageUpdate) -> Dict[str, Any]:
        package = _run(store.get_package, pid)
        changes = body.model_dump(exclude_none=True)
        if "env" in changes:
            old = package.get("env") or {}
            changes["env"] = {k: (old.get(k, "") if v == MASK else v) for k, v in changes["env"].items()}
        package = _run(store.update_package, pid, **changes)
        if {"sandbox", "config", "env"} & changes.keys():
            # The running process has the old settings: load again with the new ones
            package = _run(store.reprobe, pid)
        else:
            bridge.reload()
        return _public(package)

    @router.post("/dsh/packages/{pid}/reload")
    def dsh_reload(pid: str) -> Dict[str, Any]:
        return _public(_run(store.reprobe, pid))

    @router.delete("/dsh/packages/{pid}")
    def dsh_uninstall(pid: str) -> Dict[str, Any]:
        _run(store.uninstall, pid)
        return {"ok": True}

    @router.get("/dsh/packages/{pid}/log")
    def dsh_log(pid: str) -> Dict[str, Any]:
        _run(store.get_package, pid)
        return {"log": store.log_tail(pid)}


def merge_plugin_infos(infos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The plugin list with the dsh_market entry replaced by one entry per installed package."""
    if not bridge.active:
        return infos
    merged: List[Dict[str, Any]] = []
    for info in infos:
        if info.get("name") == "dsh_market" and info.get("status") == "loaded":
            merged.extend(bridge.plugin_infos())
        else:
            merged.append(info)
    return merged
