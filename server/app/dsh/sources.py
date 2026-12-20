"""Where dsh plugins are found, following DeepSeek Harness's plugin market.

Nothing is built in. Two ways in, both filled in by the administrator:

* Index sources: URLs of plugin index files (DSH's "format 1": a JSON list of
  bundles, each with versions whose source is an npm package or a Git commit).
  Each source is kept on its own with its last error. Its plugins can be searched
  (name, author, keywords, titles, descriptions, categories, labels; tolerant of
  typos), filtered by the index's categories and labels, and sorted by its sort keys.
* Direct install: an npm package name, or a Git repository URL. A repository is
  read the way DSH's reference index generator reads one: on the default branch,
  the bundles (package.json declaring ``dsh.bundle``, not ``private``) found by
  the root package, the workspace globs, or else a search three levels deep; their
  versions come from ``vX.Y.Z``, ``X.Y.Z`` and ``<name>@X.Y.Z`` tags plus the
  default branch.

Every listed version gets its compatibility with DSH_COMPAT_VERSION (the DSH
version this server's stand-ins follow), checked as DSH checks it: ``engines.dsh``,
else every ``@deepseek-ai/dsh`` / ``@deepseek-ai/dsh-*`` peer dependency, with
prereleases included. A plugin's default version is its highest compatible
version without a prerelease tag (or the highest compatible prerelease when it
lists only prereleases). Reading an index or a repository runs nothing from it.
"""

import fnmatch
import hashlib
import json
import re
import secrets
import subprocess
import time
import unicodedata
from calendar import timegm
from functools import cmp_to_key
from os import getenv
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx
import yaml

from app.dsh import semver, store
from app.dsh.store import DshError

COMPAT_VERSION = getenv("DSH_COMPAT_VERSION", "0.3.0-rc.4")
GIT = getenv("DSH_GIT", "git")
MAX_INDEX = 128 * 1024 * 1024
MAX_MANIFEST = 1024 * 1024
MAX_TAGS = 40
DIRECT_TTL = 600
COMMIT = re.compile(r"^[0-9a-f]{40}$")
SKIP_DIRS = {"node_modules", "test", "tests", "fixtures", "example", "examples"}
INLINE_ICON = re.compile(r"^data:image/(svg\+xml|png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


# ---------------------------------------------------------------------------
# Compatibility
# ---------------------------------------------------------------------------


def requirements_of(manifest: Dict[str, Any]) -> Dict[str, str]:
    """What a version requires of DSH: {"engines.dsh": range} or its DSH peer ranges."""
    engines = manifest.get("engines") if isinstance(manifest.get("engines"), dict) else {}
    if isinstance(engines.get("dsh"), str):
        return {"engines.dsh": engines["dsh"].strip()}
    peers = manifest.get("peerDependencies") if isinstance(manifest.get("peerDependencies"), dict) else {}
    out = {}
    for name, value in peers.items():
        if name != "@deepseek-ai/dsh" and not name.startswith("@deepseek-ai/dsh-"):
            continue
        value = str(value).strip()
        if value.startswith("workspace:") or value == "*":
            continue  # the running DSH version / any version
        out[name] = value
    return out


def compatibility(requirements: Dict[str, str]) -> Dict[str, Any]:
    unmet = {k: v for k, v in requirements.items() if not semver.satisfies(COMPAT_VERSION, v)}
    if not unmet:
        return {"compatible": True}
    return {"compatible": False, "runtime_version": COMPAT_VERSION, "requirements": unmet}


def install_spec(name: str, version: str, source: Dict[str, Any]) -> str:
    """How DSH writes the install target of a version."""
    if source.get("type") == "git":
        spec = f"git+{source['url']}.git#{source['commit']}"
        return spec + (f"&path:/{source['path']}" if source.get("path") else "")
    return f"{name}@{version}"


# ---------------------------------------------------------------------------
# Format 1 index validation: an invalid index is refused as a whole
# ---------------------------------------------------------------------------


def _fail(path: str, message: str, value: Any = None) -> None:
    shown = json.dumps(value, ensure_ascii=False)[:120] if value is not None else ""
    raise DshError(f"索引不合规，位置 {path}：{message}" + (f"（值：{shown}）" if shown else ""))


def _localized(value: Any, path: str, required: bool = False) -> Optional[Dict[str, str]]:
    if value is None:
        if required:
            _fail(path, "缺少")
        return None
    if isinstance(value, str):
        return {"en": value}
    if isinstance(value, dict) and isinstance(value.get("en"), str) and all(isinstance(v, str) for v in value.values()):
        return dict(value)
    _fail(path, "应为字符串，或包含 en 的多语言对象", value)
    return None


def _http_url(value: Any, path: str, https_only: bool = False) -> str:
    parsed = urlparse(value) if isinstance(value, str) else None
    allowed = ("https",) if https_only else ("http", "https")
    if not parsed or parsed.scheme not in allowed or not parsed.netloc:
        _fail(path, f"应为 {' 或 '.join(allowed)} 的绝对 URL", value)
    return value


def _source(value: Any, path: str) -> Dict[str, Any]:
    if not isinstance(value, dict) or value.get("type") not in ("npm", "git"):
        _fail(path, 'type 应为 "npm" 或 "git"', value)
    if value["type"] == "npm":
        out: Dict[str, Any] = {"type": "npm"}
        if value.get("registry") is not None:
            out["registry"] = _http_url(value["registry"], f"{path}.registry").rstrip("/")
        return out
    url = _http_url(value.get("url"), f"{path}.url", https_only=True).rstrip("/")
    url = url[:-4] if url.endswith(".git") else url
    if not isinstance(value.get("commit"), str) or not COMMIT.match(value["commit"]):
        _fail(f"{path}.commit", "应为 40 位十六进制提交 SHA", value.get("commit"))
    out = {"type": "git", "url": url, "commit": value["commit"]}
    if value.get("path") not in (None, ""):
        sub = value["path"]
        if not isinstance(sub, str) or sub.startswith("/") or ".." in sub.split("/"):
            _fail(f"{path}.path", "应为仓库内的相对目录", sub)
        out["path"] = sub.strip("/")
    return out


def _declared(meta: Dict[str, Any], key: str) -> Dict[str, Dict[str, Any]]:
    items = meta.get(key) if isinstance(meta.get(key), dict) else {}
    out = {}
    for k, v in items.items():
        v = v if isinstance(v, dict) else {}
        entry: Dict[str, Any] = {"title": _localized(v.get("title"), f"$.metadata.{key}.{k}.title") or {"en": k}}
        if key == "sortKeys":
            entry["order"] = v.get("order") if v.get("order") in ("asc", "desc") else "desc"
        out[k] = entry
    return out


def validate_index(doc: Any) -> Dict[str, Any]:
    if not isinstance(doc, dict):
        _fail("$", "索引应为 JSON 对象")
    if doc.get("format") != 1:
        _fail("$.format", "应为 1（DSH 插件索引格式）", doc.get("format"))
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    index = {
        "title": _localized(doc.get("title"), "$.title", required=True),
        "description": _localized(doc.get("description"), "$.description"),
        "categories": _declared(meta, "categories"),
        "labels": _declared(meta, "labels"),
        "sort_keys": _declared(meta, "sortKeys"),
    }
    plugins = doc.get("plugins")
    if not isinstance(plugins, list):
        _fail("$.plugins", "应为数组")
    seen = set()
    out_plugins = []
    for i, plugin in enumerate(plugins):
        path = f"$.plugins[{i}]"
        if not isinstance(plugin, dict):
            _fail(path, "应为对象")
        name = plugin.get("name")
        if not isinstance(name, str) or not store.NPM_NAME.match(name):
            _fail(f"{path}.name", "应为 npm 包名", name)
        if name in seen:
            _fail(f"{path}.name", "在索引内重复", name)
        seen.add(name)
        versions = plugin.get("versions")
        if not isinstance(versions, list) or not versions:
            _fail(f"{path}.versions", "至少要有一个版本")
        out_versions, seen_versions = [], set()
        for j, version in enumerate(versions):
            vpath = f"{path}.versions[{j}]"
            if not isinstance(version, dict) or not semver.valid(str(version.get("version"))):
                _fail(f"{vpath}.version", "应为精确的 SemVer 版本", (version or {}).get("version"))
            if version["version"] in seen_versions:
                _fail(f"{vpath}.version", "在插件内重复", version["version"])
            seen_versions.add(version["version"])
            stamp = version.get("publishTimestamp")
            if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
                _fail(f"{vpath}.publishTimestamp", "应为 Unix 秒数", stamp)
            engines = version.get("engines") if isinstance(version.get("engines"), dict) else {}
            dsh_range = engines.get("dsh")
            if dsh_range is not None and not isinstance(dsh_range, str):
                _fail(f"{vpath}.engines.dsh", "应为 SemVer 范围字符串", dsh_range)
            out_versions.append(
                {
                    "version": version["version"],
                    "published": stamp,
                    "source": _source(version.get("source"), f"{vpath}.source"),
                    "requirements": {"engines.dsh": dsh_range.strip()} if dsh_range is not None else {},
                }
            )
        pmeta = plugin.get("metadata") if isinstance(plugin.get("metadata"), dict) else {}
        icon = plugin.get("icon") if isinstance(plugin.get("icon"), str) else None
        repository = plugin.get("repository") if isinstance(plugin.get("repository"), dict) else {}
        homepage = plugin.get("homepage")
        repo_url = repository.get("url")
        out_plugins.append(
            {
                "name": name,
                "title": _localized(plugin.get("title"), f"{path}.title"),
                "description": _localized(plugin.get("description"), f"{path}.description"),
                # Only inline images: an icon URL would make the console fetch from a third party
                "icon": icon if icon and len(icon) <= 64 * 1024 and INLINE_ICON.match(icon) else None,
                "author": plugin.get("author") if isinstance(plugin.get("author"), str) else None,
                "homepage": homepage
                if isinstance(homepage, str) and homepage.startswith(("https://", "http://"))
                else None,
                "repository": repo_url
                if isinstance(repo_url, str) and repo_url.startswith(("https://", "http://"))
                else None,
                "category": pmeta.get("category") if isinstance(pmeta.get("category"), str) else None,
                "labels": [x for x in pmeta.get("labels") or [] if isinstance(x, str)],
                "keywords": [x for x in pmeta.get("keywords") or [] if isinstance(x, str)],
                "sort_values": {
                    k: v
                    for k, v in (pmeta.get("sortKeys") or {}).items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                },
                "versions": out_versions,
            }
        )
    index["plugins"] = out_plugins
    return index


# ---------------------------------------------------------------------------
# Index sources
# ---------------------------------------------------------------------------


def _indexes_file() -> Path:
    return store.DSH_DIR / "indexes.json"


def list_indexes() -> List[Dict[str, Any]]:
    path = _indexes_file()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _save_indexes(items: List[Dict[str, Any]]) -> None:
    store._write_json(_indexes_file(), items)


def check_index_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise DshError("索引地址要以 http:// 或 https:// 开头")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise DshError("索引地址不能包含用户名或密码")
    if parsed.fragment or "#" in url:
        raise DshError("索引地址不能包含 # 片段")
    return url


def add_index(url: str) -> Dict[str, Any]:
    url = check_index_url(url)
    store.ensure_layout()
    items = list_indexes()
    if any(item["url"] == url for item in items):
        raise DshError("这个索引源已经添加过了")
    item = {"id": secrets.token_hex(6), "url": url, "title": None, "error": None, "fetched": None, "count": 0}
    _save_indexes([*items, item])
    return refresh_index(item["id"])


def remove_index(index_id: str) -> None:
    _save_indexes([item for item in list_indexes() if item["id"] != index_id])
    if re.fullmatch(r"[0-9a-f]{12}", index_id or ""):
        (store.DSH_DIR / "indexes" / f"{index_id}.json").unlink(missing_ok=True)


def _fetch_index(url: str) -> Dict[str, Any]:
    # As DSH: a 2xx answer, no redirects, at most 128 MiB
    with store._client(timeout=60) as client:
        client.follow_redirects = False
        with client.stream("GET", url) as response:
            if response.is_redirect:
                raise DshError(f"服务器返回 {response.status_code} 重定向，索引源不跟随重定向，请填写最终地址")
            if not 200 <= response.status_code < 300:
                raise DshError(f"服务器返回 {response.status_code}")
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_INDEX:
                    raise DshError("索引超过 128 MiB")
    try:
        doc = json.loads(bytes(body))
    except ValueError as error:
        raise DshError(f"不是 JSON：{error}") from error
    return validate_index(doc)


def refresh_index(index_id: str) -> Dict[str, Any]:
    items = list_indexes()
    item = next((i for i in items if i["id"] == index_id), None)
    if item is None:
        raise DshError("没有这个索引源")
    try:
        index = _fetch_index(item["url"])
        store._write_json(store.DSH_DIR / "indexes" / f"{index_id}.json", index)
        item.update(title=index["title"], error=None, count=len(index["plugins"]), fetched=store._now())
    except DshError as error:
        item.update(error=str(error)[:1000], fetched=store._now())
    except httpx.HTTPError as error:
        item.update(error=f"读取失败：{error}"[:1000], fetched=store._now())
    # Another request may have changed the list meanwhile
    latest = list_indexes()
    _save_indexes([item if i["id"] == index_id else i for i in latest])
    return item


def _load_index(index_id: str) -> Dict[str, Any]:
    item = next((i for i in list_indexes() if i["id"] == index_id), None)
    if item is None:
        raise DshError("没有这个索引源")
    path = store.DSH_DIR / "indexes" / f"{index_id}.json"
    if not path.exists():
        raise DshError(f"这个索引源还没有读取成功：{item.get('error') or '请刷新'}")
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Listing entries: versions with compatibility, default version, install status
# ---------------------------------------------------------------------------


def _installed_versions() -> Dict[str, str]:
    return {p["npm"]: p.get("version") for p in store.load_state()["packages"].values() if p.get("npm")}


def listing_entry(plugin: Dict[str, Any], installed: Dict[str, str]) -> Dict[str, Any]:
    versions = sorted(
        plugin["versions"], key=cmp_to_key(lambda a, b: semver.compare_text(a["version"], b["version"])), reverse=True
    )
    listed = [
        {
            **version,
            "compatibility": compatibility(version.get("requirements") or {}),
            "spec": install_spec(plugin["name"], version["version"], version["source"]),
        }
        for version in versions
    ]
    stable = any(not semver.is_prerelease(v["version"]) for v in listed)
    compatible = [v for v in listed if v["compatibility"]["compatible"]]
    default = next((v["version"] for v in compatible if not stable or not semver.is_prerelease(v["version"])), None)
    if default is None and compatible:
        default = compatible[0]["version"]  # only compatible prereleases
    current = installed.get(plugin["name"])
    if current is None:
        status = "not-installed"
    elif current == default:
        status = "installed"
    elif default and semver.valid(current) and semver.compare_text(default, current) > 0:
        status = "update-available"
    else:
        status = "different-version"
    return {
        **plugin,
        "versions": listed,
        "default_version": default,
        "installation": {"status": status, "installed_version": current},
    }


CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af\u3005\u30fc"
RUN = re.compile(f"[{CJK}]+|[^\\W_{CJK}]+")
FIELD_BOOST = {"name": 3, "title": 3, "keywords": 2, "description": 1, "author": 1, "taxonomy": 1}


def search_terms(text: str) -> List[str]:
    """Search terms as DSH makes them: NFKC, lowercased; a CJK run gives its
    overlapping character pairs and its last character, so no word segmentation is needed."""
    out: List[str] = []
    for run in RUN.findall(unicodedata.normalize("NFKC", text or "").lower()):
        if re.match(f"[{CJK}]", run):
            out += [run[i : i + 2] for i in range(len(run) - 1)] + [run[-1]]
        else:
            out.append(run)
    return out


def _distance(a: str, b: str, limit: int) -> int:
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > limit:
            return limit + 1
        prev = cur
    return prev[-1]


def _documents(plugin: Dict[str, Any], index: Dict[str, Any]) -> Dict[str, set]:
    def texts(value: Optional[Dict[str, str]]) -> List[str]:
        return list((value or {}).values())

    category = index.get("categories", {}).get(plugin.get("category") or "") or {}
    labels = [index.get("labels", {}).get(label) or {"title": {"en": label}} for label in plugin.get("labels", [])]
    fields = {
        "name": [plugin["name"]],
        "title": texts(plugin.get("title")),
        "keywords": plugin.get("keywords", []),
        "description": texts(plugin.get("description")),
        "author": [plugin.get("author") or ""],
        "taxonomy": texts(category.get("title")) + [t for label in labels for t in texts(label.get("title"))],
    }
    return {field: set(search_terms("\n".join(values))) for field, values in fields.items()}


def _score(documents: Dict[str, set], terms: List[str]) -> float:
    """Every query term must match some field (exactly, as a prefix, or within an
    edit distance of a fifth of its length, at most 2, for terms of 4+ characters)."""
    total = 0.0
    for term in terms:
        limit = min(2, round(len(term) * 0.2)) if len(term) >= 4 else 0
        best = 0.0
        for field, words in documents.items():
            boost = FIELD_BOOST[field]
            if term in words:
                best = max(best, boost * 1.0)
            elif any(w.startswith(term) for w in words):
                best = max(best, boost * 0.6)
            elif limit and any(_distance(term, w, limit) <= limit for w in words):
                best = max(best, boost * 0.4)
        if best == 0:
            return 0.0
        total += best
    return total


def browse(
    index_id: str, q: str = "", category: str = "", label: str = "", sort: str = "", order: str = "",
    page: int = 1, size: int = 24,
) -> Dict[str, Any]:  # fmt: skip
    index = _load_index(index_id)
    plugins = index["plugins"]
    if category:
        plugins = [p for p in plugins if p.get("category") == category]
    for wanted in [x for x in label.split(",") if x]:
        plugins = [p for p in plugins if wanted in p.get("labels", [])]
    terms = search_terms(q)
    scores: Dict[str, float] = {}
    if terms:
        scores = {p["name"]: _score(_documents(p, index), terms) for p in plugins}
        plugins = [p for p in plugins if scores[p["name"]] > 0]
    if sort == "published":
        newest = {p["name"]: max(v["published"] for v in p["versions"]) for p in plugins}
        plugins = sorted(plugins, key=lambda p: newest[p["name"]], reverse=(order or "desc") == "desc")
    elif sort in index.get("sort_keys", {}):
        descending = (order or index["sort_keys"][sort]["order"]) == "desc"
        present = [p for p in plugins if sort in p.get("sort_values", {})]
        missing = [p for p in plugins if sort not in p.get("sort_values", {})]  # last either way
        plugins = sorted(present, key=lambda p: p["sort_values"][sort], reverse=descending) + missing
    elif terms:
        plugins = sorted(plugins, key=lambda p: -scores[p["name"]])  # stable: index order on ties
    size = max(1, min(size, 100))
    start = (max(1, page) - 1) * size
    installed = _installed_versions()
    return {
        "index": {k: index[k] for k in ("title", "description", "categories", "labels", "sort_keys")},
        "total": len(plugins),
        "compat_version": COMPAT_VERSION,
        "items": [listing_entry(p, installed) for p in plugins[start : start + size]],
    }


# ---------------------------------------------------------------------------
# Direct install: an npm package or a Git repository
# ---------------------------------------------------------------------------


def is_bundle(manifest: Dict[str, Any]) -> bool:
    dsh = manifest.get("dsh") if isinstance(manifest.get("dsh"), dict) else {}
    bundle = dsh.get("bundle") if isinstance(dsh.get("bundle"), dict) else {}
    patch = bundle.get("patch")
    return isinstance(patch, str) or (
        isinstance(patch, list) and bool(patch) and all(isinstance(p, str) for p in patch)
    )


def _author(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        return value.get("name") if isinstance(value.get("name"), str) else None
    if isinstance(value, str):
        return re.sub(r"\s*(<[^>]*>|\([^)]*\))", "", value).strip() or None
    return None


def normalize_repository(value: Any) -> Optional[str]:
    url = value.get("url") if isinstance(value, dict) else value
    if not isinstance(url, str):
        return None
    url = url.strip()
    short = re.match(r"^(?:github:)?([\w.-]+)/([\w.-]+)$", url)
    if short:
        return f"https://github.com/{short.group(1)}/{short.group(2)}"
    url = re.sub(r"^git\+", "", url).split("#")[0]
    url = re.sub(r"^git://", "https://", url)
    url = re.sub(r"^git@([^:]+):", r"https://\1/", url)
    url = re.sub(r"^ssh://git@", "https://", url)
    url = url[:-4] if url.endswith(".git") else url
    return url if url.startswith("https://") else None


def _display(manifest: Dict[str, Any]) -> Dict[str, Any]:
    homepage = manifest.get("homepage")
    return {
        "title": None,
        "description": {"en": manifest["description"]} if isinstance(manifest.get("description"), str) else None,
        "icon": None,
        "author": _author(manifest.get("author")),
        "homepage": homepage if isinstance(homepage, str) and homepage.startswith(("https://", "http://")) else None,
        "repository": normalize_repository(manifest.get("repository")),
        "category": None,
        "labels": [],
        "keywords": [k for k in manifest.get("keywords") or [] if isinstance(k, str)],
        "sort_values": {},
    }


def _iso_seconds(text: str) -> int:
    try:
        return timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return 0


def resolve_npm(name: str) -> List[Dict[str, Any]]:
    """Every bundle version of an npm package that is neither deprecated nor private."""
    url = f"{store.NPM_REGISTRY}/{quote(name, safe='@')}"
    with store._client(timeout=60) as client:
        response = client.get(url, headers={"Accept": "application/json"})
    if response.status_code == 404:
        raise DshError(f"npm 上找不到 {name}")
    response.raise_for_status()
    doc = response.json()
    times = doc.get("time") or {}
    source: Dict[str, Any] = {"type": "npm"}
    if store.NPM_REGISTRY != "https://registry.npmjs.org":
        source["registry"] = store.NPM_REGISTRY
    versions, manifests = [], {}
    for version, manifest in (doc.get("versions") or {}).items():
        if not isinstance(manifest, dict) or manifest.get("deprecated") or manifest.get("private") is True:
            continue
        if not is_bundle(manifest) or not semver.valid(version):
            continue
        versions.append(
            {
                "version": version,
                "published": _iso_seconds(times.get(version)),
                "source": source,
                "requirements": requirements_of(manifest),
            }
        )
        manifests[version] = manifest
    if not versions:
        raise DshError(f"{name} 没有声明 dsh.bundle 的版本：它不是 dsh 组合包，或这些版本都已弃用、私有")
    highest = semver.sort_desc(list(manifests))[0]
    return [{"name": name, **_display(manifests[highest]), "versions": versions}]


class Git:
    """Reads a remote repository through a private bare clone: objects only, no work
    tree, no hooks, no submodules, https only, never asks for credentials."""

    def __init__(self, url: str):
        if not url.startswith("https://"):
            raise DshError("只读取 https:// 的 Git 仓库")
        self.url = url
        self.dir = store.DSH_DIR / "git" / hashlib.sha1(url.encode()).hexdigest()[:16]
        home = store.DSH_DIR / "git"
        self.env = store._minimal_env({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}, home=home)
        if not (self.dir / "HEAD").exists():
            self.dir.mkdir(parents=True, exist_ok=True)
            self.run("init", "--bare", "--quiet", ".")

    def run(self, *args: str, binary: bool = False, timeout: int = 120):
        options = [
            "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always", "-c", "credential.helper=", "-c", "submodule.recurse=false",
        ]  # fmt: skip
        try:
            done = subprocess.run(
                [GIT, *options, *args], cwd=self.dir, env=self.env, capture_output=True, timeout=timeout
            )
        except FileNotFoundError as error:
            raise DshError("服务里没有 git，读不了 Git 仓库；可以改填 npm 包名") from error
        except subprocess.TimeoutExpired as error:
            raise DshError(f"git {args[0]} 超时") from error
        if done.returncode != 0:
            raise DshError(f"git {args[0]} 失败：{done.stderr.decode(errors='replace').strip()[-400:]}")
        return done.stdout if binary else done.stdout.decode("utf-8", errors="replace")

    def refs(self) -> Tuple[str, Dict[str, str]]:
        """(default branch commit, {tag: commit})."""
        out = self.run("ls-remote", "--symref", self.url, "HEAD", "refs/tags/*")
        head, tags, peeled = None, {}, {}
        for line in out.splitlines():
            if line.startswith("ref:"):
                continue
            sha, _, ref = line.partition("\t")
            if ref == "HEAD":
                head = sha
            elif ref.startswith("refs/tags/"):
                tag = ref[len("refs/tags/") :]
                if tag.endswith("^{}"):
                    peeled[tag[:-3]] = sha
                else:
                    tags[tag] = sha
        if not head:
            raise DshError("读不到仓库的默认分支")
        tags.update(peeled)  # an annotated tag: the commit it points at
        return head, tags

    def has(self, commit: str) -> bool:
        try:
            self.run("cat-file", "-e", f"{commit}^{{commit}}")
            return True
        except DshError:
            return False

    def fetch(self, *commits: str) -> None:
        """Fetch commits (their snapshots, no history) in one request."""
        missing = [c for c in dict.fromkeys(commits) if not self.has(c)]
        if missing:
            self.run("fetch", "--quiet", "--depth", "1", "--no-tags", self.url, *missing, timeout=600)

    def files(self, commit: str) -> List[str]:
        return self.run("ls-tree", "-r", "--name-only", commit).splitlines()

    def read(self, commit: str, path: str) -> Optional[bytes]:
        try:
            data = self.run("cat-file", "blob", f"{commit}:{path}", binary=True)
        except DshError:
            return None
        return data if len(data) <= MAX_MANIFEST else None

    def manifest(self, commit: str, folder: str) -> Optional[Dict[str, Any]]:
        data = self.read(commit, f"{folder}/package.json" if folder else "package.json")
        try:
            value = json.loads(data) if data else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def time(self, commit: str) -> int:
        return int(self.run("log", "-1", "--format=%ct", commit).strip() or 0)

    def archive(self, commit: str, folder: str) -> bytes:
        return self.run("archive", "--format=tar", f"{commit}:{folder}" if folder else commit, binary=True, timeout=300)


def _match_parts(pattern: List[str], path: List[str]) -> bool:
    if not pattern:
        return not path
    if pattern[0] == "**":
        return any(_match_parts(pattern[1:], path[i:]) for i in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0], pattern[0]) and _match_parts(pattern[1:], path[1:])


def _glob_dirs(patterns: List[Any], dirs: List[str]) -> List[str]:
    out = []
    for pattern in patterns:
        if not isinstance(pattern, str) or pattern.startswith("!"):
            continue
        parts = [p for p in pattern.strip().removeprefix("./").strip("/").split("/") if p]
        out += [d for d in dirs if d not in out and _match_parts(parts, d.split("/"))]
    return out


def bundle_dirs(git: Git, commit: str) -> List[str]:
    """Bundle packages on a commit, by the reference index generator's three rules."""
    package_dirs = sorted(
        {f.rsplit("/", 1)[0] if "/" in f else "" for f in git.files(commit) if f.split("/")[-1] == "package.json"}
    )
    root = git.manifest(commit, "")

    def bundle(folder: str) -> bool:
        manifest = git.manifest(commit, folder)
        return bool(manifest) and is_bundle(manifest) and manifest.get("private") is not True

    if root and is_bundle(root):
        return [""] if root.get("private") is not True else []
    patterns: List[Any] = []
    workspaces = (root or {}).get("workspaces")
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    if isinstance(workspaces, list):
        patterns += workspaces
    pnpm = git.read(commit, "pnpm-workspace.yaml")
    if pnpm:
        try:
            patterns += (yaml.safe_load(pnpm) or {}).get("packages") or []
        except (yaml.YAMLError, AttributeError):
            pass
    nested = [d for d in package_dirs if d and "node_modules" not in d.split("/")]
    if patterns:
        found = [d for d in _glob_dirs(patterns, nested) if bundle(d)]
        if found:
            return found
    return [d for d in nested if len(d.split("/")) <= 3 and not set(d.split("/")) & SKIP_DIRS and bundle(d)]


TAG = re.compile(
    r"^(?:(?P<name>(?:@[^/@]+/)?[^@/]+)@|v?)(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$"
)


def resolve_git(url: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    url = url.rstrip("/")
    url = url[:-4] if url.endswith(".git") else url
    git = Git(url)
    head, tags = git.refs()
    git.fetch(head)
    dirs = bundle_dirs(git, head)
    if not dirs:
        raise DshError("默认分支上没有找到 dsh 组合包（package.json 声明了 dsh.bundle 且不是 private: true）")
    current = {d: git.manifest(head, d) or {} for d in dirs}
    by_name = {m.get("name"): d for d, m in current.items() if m.get("name")}
    candidates = []
    for tag, commit in tags.items():
        match = TAG.match(tag)
        if not match or not semver.valid(match.group("version")):
            continue
        if match.group("name") and match.group("name") not in by_name:
            continue
        candidates.append((tag, commit, match.group("name"), match.group("version")))
    candidates.sort(key=cmp_to_key(lambda a, b: semver.compare_text(a[3], b[3])), reverse=True)
    notes = []
    if len(candidates) > MAX_TAGS:
        notes.append(f"仓库有 {len(candidates)} 个版本标签，只读取了最新的 {MAX_TAGS} 个。")
    candidates = candidates[:MAX_TAGS]
    try:
        git.fetch(*[c[1] for c in candidates])
    except DshError:
        # One unreachable tag fails the batch: fetch one by one instead
        for candidate in candidates:
            try:
                git.fetch(candidate[1])
            except DshError:
                pass
    listed: Dict[Tuple[str, str], Dict[str, Any]] = {}  # (folder, version) -> version
    for tag, commit, tag_name, version in candidates:
        if not git.has(commit):
            continue
        try:
            stamp = git.time(commit)
        except DshError:
            continue
        for folder in [by_name[tag_name]] if tag_name else dirs:
            manifest = git.manifest(commit, folder)
            # The package at the tagged commit must have the same name and version
            if not manifest or manifest.get("name") != current[folder].get("name"):
                continue
            if manifest.get("version") != version or not is_bundle(manifest):
                continue
            rank = (0 if tag_name else 1, stamp)  # <name>@ tags first, then the earlier commit
            if (folder, version) in listed and listed[(folder, version)]["_rank"] <= rank:
                continue
            listed[(folder, version)] = {
                "_rank": rank,
                "version": version,
                "published": stamp,
                "source": {"type": "git", "url": url, "commit": commit, **({"path": folder} if folder else {})},
                "requirements": requirements_of(manifest),
                "tag": tag,
            }
    head_time = git.time(head)
    plugins = []
    for folder in dirs:
        manifest = current[folder]
        version = str(manifest.get("version") or "")
        if semver.valid(version) and (folder, version) not in listed:
            listed[(folder, version)] = {
                "_rank": (2, head_time),
                "version": version,
                "published": head_time,
                "source": {"type": "git", "url": url, "commit": head, **({"path": folder} if folder else {})},
                "requirements": requirements_of(manifest),
                "tag": None,
            }
        versions = [{k: v for k, v in e.items() if k != "_rank"} for (f, _), e in listed.items() if f == folder]
        if versions and store.NPM_NAME.match(str(manifest.get("name") or "")):
            plugins.append({"name": manifest["name"], **_display(manifest), "versions": versions, "path": folder})
    if not plugins:
        raise DshError("找到的组合包都没有合法的包名和版本号")
    return plugins, {"where": url, "commit": head, "notes": notes}


def resolve(text: str, refresh: bool = False) -> Dict[str, Any]:
    """Plugins for an npm package name or a Git repository URL (cached for 10 minutes)."""
    data = _resolved(text, refresh)
    installed = _installed_versions()
    return {
        **{k: v for k, v in data.items() if k != "plugins"},
        "compat_version": COMPAT_VERSION,
        "items": [listing_entry(p, installed) for p in data["plugins"]],
    }


def _resolved(text: str, refresh: bool = False) -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise DshError("请填写 npm 包名或 Git 仓库地址")
    store.ensure_layout()
    cache = store.DSH_DIR / "direct" / f"{hashlib.sha1(text.encode()).hexdigest()[:16]}.json"
    if not refresh and cache.exists() and time.time() - cache.stat().st_mtime < DIRECT_TTL:
        return json.loads(cache.read_text(encoding="utf-8"))
    short = re.match(r"^(?:github:)?([\w.-]+)/([\w.-]+?)(?:\.git)?$", text)
    try:
        if text.startswith("https://"):
            parsed = urlparse(text)
            if parsed.username or parsed.password or "@" in parsed.netloc:
                raise DshError("仓库地址不能包含用户名或密码")
            plugins, info = resolve_git(text.split("#")[0])
            kind = "git"
        elif short and not text.startswith("@"):
            plugins, info = resolve_git(f"https://github.com/{short.group(1)}/{short.group(2)}")
            kind = "git"
        elif store.NPM_NAME.match(text):
            plugins, info, kind = resolve_npm(text), {"where": f"npm：{text}（{store.NPM_REGISTRY}）"}, "npm"
        else:
            raise DshError("请填写 npm 包名，或 https:// 开头的 Git 仓库地址（GitHub 仓库可简写成 owner/repo）")
    except httpx.HTTPError as error:
        raise DshError(f"读取失败：{error}") from error
    data = {"input": text, "kind": kind, "fetched": store._now(), **info, "plugins": plugins}
    store._write_json(cache, data)
    _remember(text, len(plugins))
    return data


def recent() -> List[Dict[str, Any]]:
    path = store.DSH_DIR / "recent.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _remember(text: str, count: int) -> None:
    items = [item for item in recent() if item["input"] != text]
    items.insert(0, {"input": text, "count": count, "used": store._now()})
    store._write_json(store.DSH_DIR / "recent.json", items[:20])


def forget(text: str) -> None:
    store._write_json(store.DSH_DIR / "recent.json", [item for item in recent() if item["input"] != text])


# ---------------------------------------------------------------------------
# Looking up the version the administrator picked (never a source sent by the browser)
# ---------------------------------------------------------------------------


def find_version(origin: str, ref: str, name: str, version: str) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """(plugin, version, where it was listed) for a version picked from an index or a direct lookup."""
    if origin == "index":
        index = _load_index(ref)
        plugins = index["plugins"]
        item = next((i for i in list_indexes() if i["id"] == ref), {})
        where = f"索引源 {item.get('url')}"
    elif origin == "direct":
        data = _resolved(ref)
        plugins = data["plugins"]
        where = data.get("where") or ref
    else:
        raise DshError("来源只能是 index 或 direct")
    plugin = next((p for p in plugins if p["name"] == name), None)
    if plugin is None:
        raise DshError(f"{where} 里没有 {name}，请刷新后再试")
    entry = next((v for v in plugin["versions"] if v["version"] == version), None)
    if entry is None:
        raise DshError(f"{name} 没有 {version} 这个版本，请刷新后再试")
    return plugin, entry, where


def github_release_tarball(repo_url: Optional[str], name: str, version: str) -> Optional[str]:
    """A .tgz asset of the GitHub release of this version, if the repository has one."""
    match = re.match(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", repo_url or "")
    if not match:
        return None
    short = name.split("/")[-1]
    try:
        with store._client() as client:
            for tag in (f"v{version}", version, f"{name}@{version}"):
                repo = f"{match.group(1)}/{match.group(2)}"
                api = f"https://api.github.com/repos/{repo}/releases/tags/{quote(tag, safe='')}"
                response = client.get(api)
                if response.status_code != 200:
                    continue
                assets = [a for a in response.json().get("assets") or [] if str(a.get("name", "")).endswith(".tgz")]
                assets.sort(key=lambda a: short not in a["name"])
                if assets:
                    return assets[0]["browser_download_url"]
    except (httpx.HTTPError, ValueError):
        return None
    return None
