"""Shared code for the cloud plugins: account loading and output helpers.

The folder name starts with "_", so the plugin loader does not load it as a
plugin; cloud_accounts, cloud_monitor and cloud_security import it.

Accounts are read from a YAML file (ACCOUNTS_FILE, default
/app/config/accounts.yaml). The file is read again whenever it changes, so
adding an account needs no restart. Secrets never leave this module: tools only
ever see an Account object, and errors are scrubbed before they are returned.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

CLOUDS = {
    "aliyun": "阿里云",
    "huaweicloud": "华为云",
    "aws": "AWS",
    "ucloud": "UCloud",
}


class CloudError(Exception):
    """An error whose message is safe to show to the model and the user."""


@dataclass(frozen=True)
class Account:
    name: str
    cloud: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    regions: Tuple[str, ...] = ()
    description: str = ""
    # Cloud-specific settings, e.g. ucloud project_id, huaweicloud project_ids
    options: Dict[str, Any] = field(default_factory=dict, repr=False, hash=False, compare=False)

    def region(self, region: Optional[str]) -> str:
        """The region to use: the one asked for, else the account's first region."""
        if region:
            return region
        if self.regions:
            return self.regions[0]
        raise CloudError(f"账户 {self.name} 没有配置 regions，请在调用时指定 region")

    def public_info(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "cloud": self.cloud,
            "cloud_name": CLOUDS.get(self.cloud, self.cloud),
            "regions": list(self.regions),
            "description": self.description,
        }


_lock = threading.Lock()
_cache: Dict[str, Any] = {"mtime": None, "accounts": {}, "error": None}


def accounts_file() -> Path:
    return Path(os.getenv("ACCOUNTS_FILE", "/app/config/accounts.yaml"))


def _parse(text: str) -> Dict[str, Account]:
    data = yaml.safe_load(text) or {}
    entries = data.get("accounts") or []
    if not isinstance(entries, list):
        raise CloudError("accounts.yaml 格式错误：accounts 必须是列表")
    accounts: Dict[str, Account] = {}
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise CloudError(f"accounts.yaml 第 {index} 个账户格式错误")
        name = str(entry.get("name") or "").strip()
        cloud = str(entry.get("cloud") or "").strip().lower()
        if not name:
            raise CloudError(f"accounts.yaml 第 {index} 个账户缺少 name")
        if cloud not in CLOUDS:
            raise CloudError(f"账户 {name} 的 cloud 必须是 {', '.join(CLOUDS)} 之一")
        if name in accounts:
            raise CloudError(f"账户名 {name} 重复")
        access_key = str(entry.get("access_key") or "").strip()
        secret_key = str(entry.get("secret_key") or "").strip()
        if not access_key or not secret_key:
            raise CloudError(f"账户 {name} 缺少 access_key 或 secret_key")
        regions = entry.get("regions") or []
        if isinstance(regions, str):
            regions = [regions]
        known = {"name", "cloud", "access_key", "secret_key", "regions", "description"}
        accounts[name] = Account(
            name=name,
            cloud=cloud,
            access_key=access_key,
            secret_key=secret_key,
            regions=tuple(str(region) for region in regions),
            description=str(entry.get("description") or ""),
            options={key: value for key, value in entry.items() if key not in known},
        )
    return accounts


def load_accounts() -> Dict[str, Account]:
    path = accounts_file()
    with _lock:
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            raise CloudError(f"没有找到账户配置文件 {path}，请参考 server/config/accounts.example.yaml 创建")
        if mtime != _cache["mtime"]:
            try:
                _cache["accounts"], _cache["error"] = _parse(path.read_text(encoding="utf-8")), None
            except CloudError as error:
                _cache["accounts"], _cache["error"] = {}, str(error)
            except yaml.YAMLError as error:
                _cache["accounts"], _cache["error"] = {}, f"accounts.yaml 不是合法的 YAML：{error}"
            _cache["mtime"] = mtime
        if _cache["error"]:
            raise CloudError(_cache["error"])
        return dict(_cache["accounts"])


def get_account(name: str, clouds: Optional[List[str]] = None) -> Account:
    accounts = load_accounts()
    account = accounts.get(name)
    if account is None:
        names = ", ".join(accounts) or "（没有账户）"
        raise CloudError(f"没有名为 {name} 的账户。可用账户：{names}")
    if clouds and account.cloud not in clouds:
        raise CloudError(f"账户 {name} 是 {CLOUDS[account.cloud]}，这个功能暂不支持")
    return account


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def scrub_full(text: str, account: Account) -> str:
    """Remove the account's secret key from text (the access key id is not secret, but goes too)."""
    for secret in (account.secret_key, account.access_key):
        if secret and len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


def scrub(message: str, account: Optional[Account] = None) -> str:
    """Remove the account's keys from an error message, and keep it short."""
    if account:
        message = scrub_full(message, account)
    return message[:800]


def to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def result(data: Any) -> str:
    return to_json(data)


def error_result(error: Exception, account: Optional[Account] = None) -> str:
    if isinstance(error, CloudError):
        message = str(error)
    else:
        message = f"{type(error).__name__}: {error}"
    return to_json({"error": scrub(message, account)})


def time_range(hours: float) -> Tuple[datetime, datetime]:
    hours = min(max(float(hours or 1), 0.1), 24 * 30)
    end = datetime.now(timezone.utc)
    return end - timedelta(hours=hours), end


def default_period(hours: float) -> int:
    """A sampling period (seconds) that keeps a series to at most ~120 points."""
    for period in (60, 300, 900, 3600, 14400, 86400):
        if hours * 3600 / period <= 120:
            return period
    return 86400


def summarize_series(points: List[Tuple[Any, Optional[float]]], max_points: int = 60) -> Dict[str, Any]:
    """Min/avg/max/latest of a series, plus at most max_points evenly spaced samples."""
    values = [(stamp, value) for stamp, value in points if value is not None]
    values.sort(key=lambda item: item[0])
    if not values:
        return {"count": 0, "points": []}
    numbers = [value for _, value in values]
    step = max(1, len(values) // max_points)
    sampled = values[::step]
    if sampled[-1] is not values[-1]:
        sampled.append(values[-1])
    fmt = lambda stamp: stamp.isoformat() if isinstance(stamp, datetime) else str(stamp)  # noqa: E731
    return {
        "count": len(values),
        "min": round(min(numbers), 3),
        "avg": round(sum(numbers) / len(numbers), 3),
        "max": round(max(numbers), 3),
        "latest": round(numbers[-1], 3),
        "latest_time": fmt(values[-1][0]),
        "points": [[fmt(stamp), round(value, 3)] for stamp, value in sampled],
    }


def from_epoch_ms(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(value) / 1000, timezone.utc)
    except (TypeError, ValueError):
        return None


def from_epoch_s(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc)
    except (TypeError, ValueError):
        return None
