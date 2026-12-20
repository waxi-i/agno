"""dsh plugins on disk: staged downloads and installed packages.

Where packages are found is in sources.py: index sources and direct lookups the
administrator adds. Nothing downloaded is run here. A package is fetched and unpacked into a staging
folder, and the admin console shows its source, files and a static scan. Only when
an administrator confirms is it moved to ``packages/``, its npm dependencies
installed (with install scripts disabled), and its entry loaded once to read the
tools it registers.

Layout under DSH_DIR (default: a ``dsh`` folder next to the SQLite file)::

    indexes.json          index sources (URL, last error) and indexes/<id>.json, the last valid copy
    recent.json           npm names and Git repositories looked up before; direct/ caches them
    git/<key>/            bare clones of repositories read (objects only, no work tree)
    state.json            installed packages and their settings
    node_modules/         stand-ins for the DeepSeek Harness host packages
    staging/<token>/      downloaded, unpacked, not yet installed
    packages/<id>/        installed packages
    work/<id>/            each package's working (and only writable) folder
    logs/<id>.log         each package's console output
"""

import base64
import hashlib
import io
import json
import logging
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from datetime import datetime, timezone
from os import getenv
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx
import yaml

from app.config import settings

logger = logging.getLogger("server.dsh")

DSH_DIR = Path(getenv("DSH_DIR") or Path(settings.sqlite_file).parent / "dsh").resolve()
NPM_REGISTRY = getenv("DSH_NPM_REGISTRY", "https://registry.npmjs.org").rstrip("/")
NODE = getenv("DSH_NODE", "node")
NPM = getenv("DSH_NPM", "npm")

HERE = Path(__file__).parent
RUNNER = HERE / "runner.mjs"
SHIMS = HERE / "shims"

MAX_TARBALL = 50 * 1024 * 1024
MAX_UNPACKED = 200 * 1024 * 1024
MAX_FILES = 20000
MAX_VIEW = 512 * 1024

# Capabilities (from an index's scan or this server's own) that can change things outside the package
WRITE_CAPABILITIES = {"shell", "fs-write", "dynamic-code"}


class DshError(Exception):
    """An error with a message for the admin console."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def package_id(npm_name: str) -> str:
    """Folder name for an npm package: @scope/name -> scope__name."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", npm_name.lstrip("@").replace("/", "__"))


NPM_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")


def ensure_layout() -> None:
    for name in ("staging", "packages", "work", "logs"):
        (DSH_DIR / name).mkdir(parents=True, exist_ok=True)
    # Host stand-ins: packages resolve @deepseek-ai/* here when they do not bring their own
    target = DSH_DIR / "node_modules"
    for package in (SHIMS / "@deepseek-ai").iterdir():
        dest = target / "@deepseek-ai" / package.name
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(package, dest)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_state_lock = threading.RLock()


def load_state() -> Dict[str, Any]:
    path = DSH_DIR / "state.json"
    with _state_lock:
        if not path.exists():
            return {"packages": {}}
        return json.loads(path.read_text(encoding="utf-8"))


def save_state(state: Dict[str, Any]) -> None:
    with _state_lock:
        _write_json(DSH_DIR / "state.json", state)


def get_package(pid: str) -> Dict[str, Any]:
    package = load_state()["packages"].get(pid)
    if package is None:
        raise DshError(f"没有安装 {pid}")
    return package


def update_package(pid: str, **changes: Any) -> Dict[str, Any]:
    with _state_lock:
        state = load_state()
        if pid not in state["packages"]:
            raise DshError(f"没有安装 {pid}")
        state["packages"][pid].update(changes)
        save_state(state)
        return state["packages"][pid]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _client(timeout: float = 60) -> httpx.Client:
    # trust_env: HTTP(S)_PROXY from the environment is honoured
    return httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": "agno-dsh-bridge"})


# ---------------------------------------------------------------------------
# Download and review (nothing is run)
# ---------------------------------------------------------------------------


def _verify_integrity(data: bytes, integrity: Optional[str]) -> bool:
    if not integrity:
        return False
    for item in integrity.split():
        algo, _, digest = item.partition("-")
        if algo in ("sha512", "sha384", "sha256", "sha1"):
            actual = base64.b64encode(hashlib.new(algo, data).digest()).decode()
            if actual != digest:
                raise DshError(f"下载的包校验失败（{algo} 不一致），已丢弃")
            return True
    return False


def _resolve(npm_name: str, version: Optional[str], registry: Optional[str] = None) -> Tuple[str, Optional[str], str]:
    """(tarball URL, integrity, version) of a package from the npm registry."""
    url = f"{registry or NPM_REGISTRY}/{quote(npm_name, safe='@')}/{quote(version or 'latest')}"
    with _client() as client:
        response = client.get(url)
    if response.status_code == 404:
        raise DshError(f"npm 上找不到 {npm_name}@{version or 'latest'}")
    response.raise_for_status()
    meta = response.json()
    dist = meta.get("dist") or {}
    if not dist.get("tarball"):
        raise DshError(f"npm 元数据里没有 {npm_name} 的下载地址")
    return dist["tarball"], dist.get("integrity"), meta.get("version") or version or ""


def _download(url: str, limit: int = MAX_TARBALL) -> bytes:
    if urlparse(url).scheme != "https":
        raise DshError(f"只从 https 地址下载：{url}")
    chunks: List[bytes] = []
    total = 0
    with _client(timeout=300) as client, client.stream("GET", url) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > limit:
                raise DshError(f"下载超过 {limit // (1024 * 1024)} MB，已停止")
            chunks.append(chunk)
    return b"".join(chunks)


def _unpack(data: bytes, dest: Path) -> Path:
    """Unpack an npm tarball safely; returns the package folder."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = tar.getmembers()
        if len(members) > MAX_FILES:
            raise DshError("包里文件太多")
        if sum(m.size for m in members) > MAX_UNPACKED:
            raise DshError("包解压后超过 200 MB")
        safe = [m for m in members if m.isfile() or m.isdir()]  # no links or devices
        # The "data" filter refuses absolute paths and anything outside dest
        tar.extractall(dest, members=safe, filter="data")
    tops = [p for p in dest.iterdir()]
    root = tops[0] if len(tops) == 1 and tops[0].is_dir() else dest
    if not (root / "package.json").is_file():
        raise DshError("包里没有 package.json，不是 npm 包")
    return root


SCAN_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"}
SCAN_PATTERNS = {
    "执行命令（child_process）": re.compile(r"child_process|\bexecSync\b|\bspawn\("),
    "动态代码（eval / new Function）": re.compile(r"\beval\(|new Function\("),
    "联网（fetch / http）": re.compile(r"\bfetch\(|node:https?['\"]|['\"]https?['\"]|undici|axios|WebSocket"),
    "写文件": re.compile(r"writeFile|appendFile|\bunlink|\brmSync|\brm\(|mkdirSync|createWriteStream"),
    "读环境变量": re.compile(r"process\.env"),
}
SUPPORTED_CTX = {
    "tools", "skills", "logger", "on", "once", "off", "emit", "effect", "config", "baseDir",
    "inject", "plugin", "get", "set", "provide", "locale", "parallel", "serial",
}  # fmt: skip


def _scan(root: Path) -> Dict[str, Any]:
    files: List[Dict[str, Any]] = []
    ctx_apis: Dict[str, int] = {}
    signals: Dict[str, List[str]] = {label: [] for label in SCAN_PATTERNS}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "node_modules" in path.relative_to(root).parts:
            continue
        rel = path.relative_to(root).as_posix()
        files.append({"path": rel, "size": path.stat().st_size})
        if path.suffix not in SCAN_SUFFIXES or path.stat().st_size > 5 * 1024 * 1024:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"\bctx\.([A-Za-z_$][\w$]*)", text):
            ctx_apis[match.group(1)] = ctx_apis.get(match.group(1), 0) + 1
        for label, pattern in SCAN_PATTERNS.items():
            if pattern.search(text) and len(signals[label]) < 20:
                signals[label].append(rel)
    return {
        "files": files,
        "ctx_apis": dict(sorted(ctx_apis.items(), key=lambda kv: -kv[1])),
        "unsupported_ctx": sorted(api for api in ctx_apis if api not in SUPPORTED_CTX),
        "signals": {label: found for label, found in signals.items() if found},
    }


def _entry(pkg: Dict[str, Any]) -> str:
    entry = pkg.get("exports")
    if isinstance(entry, dict):
        entry = entry.get(".", entry)
    if isinstance(entry, dict):
        entry = entry.get("import") or entry.get("node") or entry.get("default") or entry.get("require")
    return entry if isinstance(entry, str) else (pkg.get("main") or "index.js")


class _PatchLoader(yaml.SafeLoader):
    """cordis.patch.yml may hold !!js expressions; they are read as nothing, never run."""


_PatchLoader.add_multi_constructor("!", lambda loader, suffix, node: None)
_PatchLoader.add_multi_constructor("tag:yaml.org,2002:js", lambda loader, suffix, node: None)


def patch_rows(root: Path, pkg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The plugin rows a package's cordis.patch.yml inserts; else the package itself."""
    patch = ((pkg.get("dsh") or {}).get("bundle") or {}).get("patch") or "./cordis.patch.yml"
    path = (root / patch).resolve()
    rows: List[Dict[str, Any]] = []
    if path.is_file() and path.is_relative_to(root.resolve()):
        try:
            doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_PatchLoader)  # noqa: S506 - safe subclass
        except yaml.YAMLError:
            doc = None
        for item in doc if isinstance(doc, list) else []:
            for row in (item or {}).get("insert") or [] if isinstance(item, dict) else []:
                if isinstance(row, dict) and isinstance(row.get("name"), str) and not row.get("disabled"):
                    config = row.get("config") if isinstance(row.get("config"), dict) else {}
                    rows.append({"name": row["name"], "config": config})
    return rows or [{"name": pkg.get("name"), "config": {}}]


def client_note(pkg: Dict[str, Any]) -> Optional[str]:
    """Why a package's DSH interface part does not show here, if it has one."""
    if "client" not in (pkg.get("dsh") or {}):
        return None
    return (
        "它带有 DSH 网页端的界面部分（dsh.client：React 组件、侧栏、主题样式）。"
        "那些组件只能在 DSH 的网页里运行，本服务的管理台不是 DSH，所以界面部分不会显示；"
        "服务端部分（工具、技能等）照常安装和运行。纯界面或主题插件装上后没有可用功能。"
    )


def _review(token: str) -> Dict[str, Any]:
    folder = DSH_DIR / "staging" / token
    meta_file = folder / "meta.json"
    if not meta_file.exists():
        raise DshError("这个下载已失效，请重新获取")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    root = folder / meta["root"]
    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    scan = _scan(root)
    scripts = pkg.get("scripts") or {}
    lifecycle = {k: v for k, v in scripts.items() if k in ("preinstall", "install", "postinstall", "prepare")}
    warnings: List[str] = []
    if lifecycle:
        warnings.append("包里声明了安装脚本，安装时不会运行它们。")
    if not meta.get("verified"):
        warnings.append("这个包不是从 npm 下载的，没有 npm 的完整性校验，只记录了 SHA-256。")
    if scan["unsupported_ctx"]:
        warnings.append(
            "它用到了本服务没有的 DSH 接口（" + "、".join(scan["unsupported_ctx"]) + "），相关功能可能用不了。"
        )
    entry = meta.get("catalog") or {}
    compat = entry.get("compatibility") or {}
    if compat.get("compatible") is False:
        unmet = "、".join(f"{k} {v}" for k, v in (compat.get("requirements") or {}).items())
        warnings.append(
            f"这个版本声明的 DSH 版本要求（{unmet}）不包含 {compat.get('runtime_version')}，可能无法正常工作。"
        )
    warnings += meta.get("notes") or []
    client = client_note(pkg)
    if client:
        warnings.append(client)
    if not (root / _entry(pkg)).is_file():
        warnings.append(f"入口文件 {_entry(pkg)} 不存在：这是未构建的源码，本服务不会替它构建，加载会失败。")
    rows = patch_rows(root, pkg)
    if len(rows) > 1:
        warnings.append(f"这是一个组合包，会加载 {len(rows)} 个插件行：" + "、".join(r["name"] for r in rows))
    return {
        "token": token,
        "npm": meta["npm"],
        "version": pkg.get("version") or meta.get("version"),
        "source_url": meta["source_url"],
        "verified": meta.get("verified", False),
        "integrity": meta.get("integrity"),
        "sha256": meta["sha256"],
        "size": meta["size"],
        "catalog": entry,
        "package": {
            "name": pkg.get("name"),
            "description": pkg.get("description"),
            "license": pkg.get("license"),
            "author": pkg.get("author"),
            "homepage": pkg.get("homepage"),
            "repository": pkg.get("repository"),
            "entry": _entry(pkg),
            "dependencies": pkg.get("dependencies") or {},
            "peer_dependencies": pkg.get("peerDependencies") or {},
            "install_scripts": lifecycle,
            "engines": pkg.get("engines") or {},
        },
        "scan": scan,
        "source": meta.get("source"),
        "warnings": warnings,
        "installed": package_id(meta["npm"]) in load_state()["packages"],
    }


def _stage(data: Optional[bytes], folder_source: Optional[Path], meta: Dict[str, Any]) -> Dict[str, Any]:
    """Put a package (a tarball's bytes, or a repository folder) in staging for review."""
    token = secrets.token_hex(8)
    folder = DSH_DIR / "staging" / token
    unpacked = folder / "unpacked"
    unpacked.mkdir(parents=True)
    try:
        if data is not None:
            root = _unpack(data, unpacked)
            meta.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        else:
            assert folder_source is not None
            root = unpacked / "package"
            shutil.copytree(folder_source, root, ignore=shutil.ignore_patterns("node_modules", ".git"), symlinks=False)
            digest = hashlib.sha256()
            size = 0
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                content = path.read_bytes()
                size += len(content)
                digest.update(path.relative_to(root).as_posix().encode() + b"\0" + content)
            meta.update(sha256=digest.hexdigest(), size=size)
    except (tarfile.TarError, OSError) as error:
        shutil.rmtree(folder, ignore_errors=True)
        raise DshError(f"解包失败：{error}") from error
    except DshError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    name = json.loads((root / "package.json").read_text(encoding="utf-8")).get("name") or ""
    if not NPM_NAME.match(name):
        shutil.rmtree(folder, ignore_errors=True)
        raise DshError(f"包里的 package.json 名称不合法：{name}")
    meta.update(npm=name, root=root.relative_to(folder).as_posix(), created=time.time())
    _write_json(folder / "meta.json", meta)
    _clean_staging()
    return _review(token)


def _from_npm(
    name: str, version: str, notes: List[str], registry: Optional[str] = None
) -> Tuple[bytes, Dict[str, Any]]:
    url, integrity, resolved = _resolve(name, version, registry)
    if resolved != version:
        raise DshError(f"npm 返回的版本是 {resolved}，不是选中的 {version}")
    data = _download(url)
    verified = _verify_integrity(data, integrity)
    meta = {"version": version, "source_url": url, "integrity": integrity, "verified": verified, "notes": notes}
    return data, {**meta, "registry": registry or NPM_REGISTRY}


def _git_folder(source: Dict[str, Any], dest: Path) -> Path:
    """The package folder at a Git commit (a tree read from git, no checkout or hooks)."""
    from app.dsh import sources

    git = sources.Git(source["url"])
    git.fetch(source["commit"])
    data = git.archive(source["commit"], source.get("path") or "")
    if len(data) > MAX_UNPACKED:
        raise DshError("仓库里这个目录超过 200 MB")
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        members = tar.getmembers()
        if len(members) > MAX_FILES:
            raise DshError("目录里文件太多")
        safe = [m for m in members if m.isfile() or m.isdir()]  # no links or devices
        tar.extractall(dest, members=safe, filter="data")
    if not (dest / "package.json").is_file():
        raise DshError("这个提交的目录里没有 package.json")
    return dest


def prepare(origin: str, ref: str, name: str, version: str) -> Dict[str, Any]:
    """Download the version the administrator picked and confirmed, for review.
    The source comes from this server's own copy of the index or lookup, never
    from the browser. Nothing in the package is run."""
    from app.dsh import sources

    ensure_layout()
    plugin, entry, where = sources.find_version(origin, ref, name, version)
    src = entry["source"]
    catalog = {
        "title": plugin.get("title"),
        "description": plugin.get("description"),
        "url": plugin.get("homepage") or plugin.get("repository"),
        "compatibility": sources.compatibility(entry.get("requirements") or {}),
    }
    base = {
        "catalog": catalog,
        "source": {"origin": origin, "where": where, "spec": sources.install_spec(name, version, src), **src},
    }
    try:
        if src["type"] == "npm":
            payload, meta = _from_npm(name, version, [], src.get("registry"))
            return _stage(payload, None, {**base, **meta})
        tmp = DSH_DIR / "tmp" / secrets.token_hex(8)
        try:
            folder = _git_folder(src, tmp)
            pkg = json.loads((folder / "package.json").read_text(encoding="utf-8"))
            if pkg.get("name") != name or pkg.get("version") != version:
                raise DshError(f"提交里的包是 {pkg.get('name')}@{pkg.get('version')}，不是 {name}@{version}")
            label = f"{src['url']} 提交 {src['commit'][:12]}" + (f" 目录 {src['path']}" if src.get("path") else "")
            if (folder / _entry(pkg)).is_file():
                meta = {"version": version, "source_url": label, "verified": False}
                return _stage(None, folder, {**base, **meta, "notes": [f"来自 Git 仓库：{label}。"]})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        # Unbuilt source: DSH would build it with npm scripts; this server runs none,
        # so use what the author published for the same version
        unbuilt = f"仓库里是未构建的源码（缺少 {_entry(pkg)}），"
        try:
            payload, meta = _from_npm(name, version, [unbuilt + f"改用 npm 上已发布的 {name}@{version}。"])
            return _stage(payload, None, {**base, **meta})
        except (DshError, httpx.HTTPError):
            pass
        release = sources.github_release_tarball(src["url"], name, version)
        if release:
            payload = _download(release)
            notes = [unbuilt + f"改用仓库 {version} 版 Release 里的发布包。"]
            return _stage(payload, None, {**base, "source_url": release, "verified": False, "notes": notes})
        raise DshError(
            f"{name}@{version} 在仓库里是未构建的源码（缺少 {_entry(pkg)}），"
            "npm 和 GitHub Release 上也没有这个版本的发布包。"
            "本服务不在本机运行构建脚本，请让作者发布构建好的版本。"
        )
    except httpx.HTTPError as error:
        raise DshError(f"下载失败：{error}") from error


def review(token: str) -> Dict[str, Any]:
    _check_token(token)
    return _review(token)


def staged_file(token: str, rel: str) -> Dict[str, Any]:
    _check_token(token)
    folder = DSH_DIR / "staging" / token
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    root = (folder / meta["root"]).resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise DshError(f"没有这个文件：{rel}")
    data = path.read_bytes()
    truncated = len(data) > MAX_VIEW
    text = data[:MAX_VIEW].decode("utf-8", errors="replace")
    return {"path": rel, "size": len(data), "truncated": truncated, "text": text}


def discard(token: str) -> None:
    _check_token(token)
    shutil.rmtree(DSH_DIR / "staging" / token, ignore_errors=True)


def _check_token(token: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{16}", token or ""):
        raise DshError("下载编号不对")


def _clean_staging(max_age: float = 24 * 3600) -> None:
    for folder in (DSH_DIR / "staging").iterdir():
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            if time.time() - meta.get("created", 0) > max_age:
                shutil.rmtree(folder, ignore_errors=True)
        except (OSError, ValueError):
            shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------------------
# Install (after the administrator confirmed)
# ---------------------------------------------------------------------------


def _minimal_env(extra: Optional[Dict[str, str]] = None, home: Optional[Path] = None) -> Dict[str, str]:
    """Environment for package processes: never the server's own secrets."""
    from os import environ

    env = {k: v for k, v in environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        if name in environ:
            env[name] = environ[name]
    if home:
        env["HOME"] = str(home)
    env.update(extra or {})
    return env


def _npm_install(root: Path, work: Path, registry: Optional[str] = None) -> str:
    cmd = [
        NPM, "install", "--omit=dev", "--omit=peer", "--legacy-peer-deps", "--ignore-scripts",
        "--no-audit", "--no-fund", "--no-package-lock", f"--registry={registry or NPM_REGISTRY}",
    ]  # fmt: skip
    try:
        done = subprocess.run(cmd, cwd=root, env=_minimal_env(home=work), capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DshError(f"安装依赖失败：{error}") from error
    if done.returncode != 0:
        raise DshError(f"安装依赖失败（npm 退出码 {done.returncode}）：\n{(done.stderr or done.stdout)[-3000:]}")
    return done.stdout[-2000:]


HOST_IMPORT = re.compile(
    r"""(?:import\s*(?P<clause>[\w*{}\s,$]*?)\s*from\s*|import\s*\(\s*|require\s*\(\s*|export\s*\{[^}]*\}\s*from\s*)"""
    r"""['"](?P<spec>@deepseek-ai/[\w.-]+)(?P<sub>/[^'"]*)?['"]"""
)
STUB_TEMPLATE = """// Generated by the Agno dsh bridge: stand-in for {name}, a DeepSeek Harness package
// that exists only inside DSH. Using any of it is recorded and does nothing.
const record = (path) => (globalThis.__dshUnsupported ??= new Set()).add(path)
function stub(path) {{
  const fn = function () {{}}
  return new Proxy(fn, {{
    get(target, prop) {{
      if (prop === 'then' || typeof prop === 'symbol') return undefined
      if (prop === 'prototype') return target.prototype
      return stub(`${{path}}.${{String(prop)}}`)
    }},
    apply() {{ record(path); return stub(`${{path}}()`) }},
    construct() {{ record(path); return stub(`new ${{path}}`) }},
  }})
}}
{reexport}{exports}
export default {default}
"""
STUB_VERSION = "0.0.0-agno-stub"


def _shim_exports(spec: str) -> Optional[set]:
    """Names a host stand-in in shims/ exports, or None when there is none."""
    index = SHIMS / spec / "index.js"
    if not index.is_file():
        return None
    text = index.read_text(encoding="utf-8")
    names = set(re.findall(r"export\s+(?:const|let|var|function|class|async\s+function)\s+([A-Za-z_$][\w$]*)", text))
    for group in re.findall(r"export\s*\{([^}]*)\}", text):
        names |= {part.strip().split(" as ")[-1].strip() for part in group.split(",") if part.strip()}
    names.discard("default")
    return names


def stub_host_imports(root: Path) -> List[str]:
    """Write stand-ins for @deepseek-ai/* packages the plugin imports but nothing provides.

    Those are DSH's own packages (credentials, sessions, UI...). With a stand-in the
    plugin still loads, and whatever does not use them (often its tools) works.
    """
    wanted: Dict[str, set] = {}
    subpaths: set = set()
    for path in root.rglob("*"):
        if path.suffix not in (".js", ".mjs", ".cjs") or "node_modules" in path.relative_to(root).parts:
            continue
        if path.stat().st_size > 5 * 1024 * 1024:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in HOST_IMPORT.finditer(text):
            names = wanted.setdefault(match.group("spec"), set())
            if match.group("sub"):
                subpaths.add(match.group("spec"))
            clause = match.group("clause") or ""
            braces = re.search(r"\{([^}]*)\}", clause)
            for part in braces.group(1).split(",") if braces else []:
                name = part.strip().split(" as ")[0].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", name) and name != "default":
                    names.add(name)
    made = []
    for spec, names in sorted(wanted.items()):
        dest = root / "node_modules" / spec
        if (dest / "package.json").is_file():
            version = json.loads((dest / "package.json").read_text(encoding="utf-8")).get("version")
            if version != STUB_VERSION:
                continue  # the real package, installed as a dependency
        shim = _shim_exports(spec)
        missing = names - (shim or set())
        if shim is not None and not missing and spec not in subpaths:
            continue  # the stand-in in DSH_DIR/node_modules covers it
        dest.mkdir(parents=True, exist_ok=True)
        _write_json(
            dest / "package.json",
            {
                "name": spec,
                "version": STUB_VERSION,
                "type": "module",
                "exports": {".": "./index.js", "./*": "./index.js"},
            },
        )
        # Over a stand-in: re-export it (packages/<id>/node_modules/@deepseek-ai/<x> is five levels below DSH_DIR)
        shim_file = f"../../../../../node_modules/{spec}/index.js"
        reexport = f"export * from '{shim_file}'\nimport shimDefault from '{shim_file}'\n" if shim is not None else ""
        exports = "\n".join(f"export const {n} = stub('{spec}.{n}')" for n in sorted(missing))
        default = "shimDefault" if shim is not None else f"stub('{spec}')"
        (dest / "index.js").write_text(
            STUB_TEMPLATE.format(name=spec, reexport=reexport, exports=exports, default=default), encoding="utf-8"
        )
        if shim is None or missing:
            made.append(spec)
    return made


def sandbox_flags(pid: str) -> List[str]:
    """Node permission model: read the package, the host stand-ins and the runner;
    write only the package's work folder; no child processes, workers or addons."""
    reads = [DSH_DIR / "packages" / pid, DSH_DIR / "node_modules", RUNNER, DSH_DIR / "work" / pid]
    return [
        "--permission",
        *[f"--allow-fs-read={p}" for p in reads],
        f"--allow-fs-write={DSH_DIR / 'work' / pid}",
    ]


def probe(pid: str, package: Dict[str, Any]) -> Dict[str, Any]:
    """Load the installed package once and read what it registers."""
    work = DSH_DIR / "work" / pid
    work.mkdir(parents=True, exist_ok=True)
    cmd = [NODE, *(sandbox_flags(pid) if package.get("sandbox", True) else []), str(RUNNER)]
    cmd += [str(DSH_DIR / "packages" / pid), "--probe"]
    env = _minimal_env(package.get("env"), home=work)
    env["DSH_PLUGIN_CONFIG"] = json.dumps(package.get("config") or {})
    env["DSH_PLUGIN_ENTRIES"] = json.dumps(package.get("entries") or None)
    try:
        done = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=120)
    except FileNotFoundError as error:
        raise DshError(f"找不到 Node.js（{NODE}），运行 dsh 插件需要 Node 22 或更新版本") from error
    except subprocess.TimeoutExpired as error:
        raise DshError("加载插件超时（120 秒）") from error
    with open(DSH_DIR / "logs" / f"{pid}.log", "a", encoding="utf-8") as log:
        log.write(f"--- probe {_now()}\n{done.stderr}")
    for line in reversed(done.stdout.splitlines()):
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("type") == "ready":
            return {k: message.get(k) or [] for k in ("tools", "skills", "unsupported", "load_errors")}
        if message.get("type") == "error":
            raise DshError(f"插件加载失败：\n{message.get('error')}")
    raise DshError(f"插件加载失败（退出码 {done.returncode}）：\n{done.stderr[-3000:]}")


def default_confirm(capabilities: Optional[List[str]]) -> bool:
    """Ask before each call unless the package was found to only read."""
    return capabilities is None or bool(set(capabilities) & WRITE_CAPABILITIES)


SCAN_CAPABILITIES = {
    "执行命令（child_process）": "shell",
    "动态代码（eval / new Function）": "dynamic-code",
    "联网（fetch / http）": "network",
    "写文件": "fs-write",
    "读环境变量": "env",
}


def install(token: str, sandbox: bool = True) -> Dict[str, Any]:
    _check_token(token)
    folder = DSH_DIR / "staging" / token
    if not (folder / "meta.json").exists():
        raise DshError("这个下载已失效，请重新获取")
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    pid = package_id(meta["npm"])
    root = folder / meta["root"]
    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    dest = DSH_DIR / "packages" / pid
    previous = load_state()["packages"].get(pid, {})

    from app.dsh import bridge

    bridge.stop(pid)
    shutil.rmtree(dest, ignore_errors=True)
    shutil.move(str(root), dest)
    shutil.rmtree(folder, ignore_errors=True)

    capabilities = (meta.get("catalog") or {}).get("capabilities")
    if capabilities is None:
        # Not in an index with a capability scan: use this server's own scan of the code
        capabilities = sorted({SCAN_CAPABILITIES[k] for k in _scan(dest)["signals"] if k in SCAN_CAPABILITIES})
    notes = [n for n in [client_note(pkg)] if n]
    package = {
        "id": pid,
        "npm": meta["npm"],
        "version": pkg.get("version") or meta.get("version"),
        "title": (meta.get("catalog") or {}).get("title"),
        "description": (meta.get("catalog") or {}).get("description") or {"en": pkg.get("description") or ""},
        "homepage": (meta.get("catalog") or {}).get("url") or pkg.get("homepage"),
        "source_url": meta["source_url"],
        "integrity": meta.get("integrity"),
        "verified": meta.get("verified", False),
        "sha256": meta["sha256"],
        "capabilities": capabilities,
        "source": meta.get("source"),
        "entries": patch_rows(dest, pkg),
        "notes": notes,
        "installed_at": _now(),
        # Settings survive an update
        "enabled": previous.get("enabled", True),
        "sandbox": sandbox,
        "confirm": previous.get("confirm", default_confirm(capabilities)),
        "config": previous.get("config", {}),
        "env": previous.get("env", {}),
        "status": "failed",
        "error": None,
        "manifest": {"tools": [], "skills": [], "unsupported": []},
    }
    try:
        if pkg.get("dependencies"):
            _npm_install(dest, DSH_DIR / "work" / pid, meta.get("registry"))
        stubbed = stub_host_imports(dest)
        if stubbed:
            notes.append("它用到的 DSH 内置包在这里不存在，已用空的替身代替：" + "、".join(stubbed))
        package["manifest"] = probe(pid, package)
        package["status"] = "ok"
        if not package["manifest"]["tools"] and not package["manifest"]["skills"]:
            package["error"] = "插件加载成功，但没有注册任何工具或技能，助手用不上它" + (
                "：它只有界面部分。" if notes else "。"
            )
        if package["manifest"].get("load_errors"):
            package["error"] = "部分插件行没有加载：\n" + "\n".join(package["manifest"]["load_errors"])
    except DshError as error:
        package["error"] = str(error)
    with _state_lock:
        state = load_state()
        state["packages"][pid] = package
        save_state(state)
    bridge.reload()
    return package


def reprobe(pid: str) -> Dict[str, Any]:
    package = get_package(pid)
    from app.dsh import bridge

    bridge.stop(pid)
    try:
        manifest = probe(pid, package)
        package = update_package(pid, manifest=manifest, status="ok", error=None)
    except DshError as error:
        package = update_package(pid, status="failed", error=str(error))
    bridge.reload()
    return package


def uninstall(pid: str) -> None:
    get_package(pid)
    from app.dsh import bridge

    bridge.stop(pid)
    shutil.rmtree(DSH_DIR / "packages" / pid, ignore_errors=True)
    shutil.rmtree(DSH_DIR / "work" / pid, ignore_errors=True)
    with _state_lock:
        state = load_state()
        state["packages"].pop(pid, None)
        save_state(state)
    bridge.reload()


def log_tail(pid: str, size: int = 20000) -> str:
    path = DSH_DIR / "logs" / f"{pid}.log"
    if not path.exists():
        return ""
    data = path.read_bytes()
    return data[-size:].decode("utf-8", errors="replace")
