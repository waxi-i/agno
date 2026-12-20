"""Thin, read-only clients for each cloud, built from an Account.

Each cloud's SDK is imported only when that cloud is used, so an account file
with only Aliyun accounts never needs the AWS or Huawei SDKs to import.
"""

from functools import lru_cache
from typing import Any, Dict, Optional

from . import Account, CloudError

# ---------------------------------------------------------------------------
# Aliyun: one generic RPC caller for every product (ECS, CMS, Security Center)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=64)
def _aliyun_client(access_key: str, secret_key: str, endpoint: str):
    from alibabacloud_tea_openapi import models as open_api_models
    from alibabacloud_tea_openapi.client import Client

    config = open_api_models.Config(access_key_id=access_key, access_key_secret=secret_key, endpoint=endpoint)
    config.read_timeout = 20000
    config.connect_timeout = 10000
    return Client(config)


def aliyun_call(account: Account, endpoint: str, version: str, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    from alibabacloud_tea_openapi import utils_models
    from alibabacloud_tea_openapi.utils import Utils
    from darabonba.runtime import RuntimeOptions

    client = _aliyun_client(account.access_key, account.secret_key, endpoint)
    query = {key: value for key, value in params.items() if value is not None}
    request = utils_models.OpenApiRequest(query=Utils.query(query))
    api = utils_models.Params(
        action=action,
        version=version,
        protocol="HTTPS",
        pathname="/",
        method="POST",
        auth_type="AK",
        style="RPC",
        req_body_type="formData",
        body_type="json",
    )
    response = client.call_api(api, request, RuntimeOptions())
    return response.get("body") or {}


# Endpoints
def aliyun_ecs_endpoint(region: str) -> str:
    return f"ecs.{region}.aliyuncs.com"


def aliyun_cms_endpoint(region: str) -> str:
    return f"metrics.{region}.aliyuncs.com"


def aliyun_sas_endpoint(account: Account) -> str:
    # Security Center is served from one region: cn-shanghai for China site
    # accounts, ap-southeast-1 for international site accounts
    return f"tds.{account.options.get('sas_region', 'cn-shanghai')}.aliyuncs.com"


# ---------------------------------------------------------------------------
# Huawei Cloud
# ---------------------------------------------------------------------------


def huawei_client(account: Account, service: str, region: str):
    """service: ecs | ces | hss"""
    from huaweicloudsdkcore.auth.credentials import BasicCredentials

    project_ids = account.options.get("project_ids") or {}
    # Without a project id the SDK looks it up through IAM (needs iam:projects:list)
    credentials = BasicCredentials(account.access_key, account.secret_key, project_ids.get(region))
    if service == "ecs":
        from huaweicloudsdkecs.v2 import EcsClient as Client
        from huaweicloudsdkecs.v2.region.ecs_region import EcsRegion as Region
    elif service == "ces":
        from huaweicloudsdkces.v1 import CesClient as Client
        from huaweicloudsdkces.v1.region.ces_region import CesRegion as Region
    elif service == "hss":
        from huaweicloudsdkhss.v5 import HssClient as Client
        from huaweicloudsdkhss.v5.region.hss_region import HssRegion as Region
    else:
        raise CloudError(f"unknown Huawei service {service}")
    try:
        region_obj = Region.value_of(region)
    except KeyError:
        raise CloudError(f"华为云 {service.upper()} 不支持区域 {region}")
    return Client.new_builder().with_credentials(credentials).with_region(region_obj).build()


def huawei_error(error: Exception) -> Optional[str]:
    """A readable message for a Huawei SDK error, or None if it is not one."""
    try:
        from huaweicloudsdkcore.exceptions import exceptions
    except ImportError:
        return None
    if isinstance(error, exceptions.ClientRequestException):
        return f"华为云接口错误 {error.status_code} {error.error_code}: {error.error_msg}"
    if isinstance(error, exceptions.SdkException):
        return f"华为云 SDK 错误: {error}"
    return None


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------


def aws_client(account: Account, service: str, region: str):
    import boto3
    from botocore.config import Config

    return boto3.client(
        service,
        region_name=region,
        aws_access_key_id=account.access_key,
        aws_secret_access_key=account.secret_key,
        config=Config(connect_timeout=10, read_timeout=20, retries={"max_attempts": 2}),
    )


def aws_error(error: Exception) -> Optional[str]:
    try:
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        return None
    if isinstance(error, ClientError):
        info = error.response.get("Error", {})
        return f"AWS 接口错误 {info.get('Code')}: {info.get('Message')}"
    if isinstance(error, BotoCoreError):
        return f"AWS SDK 错误: {error}"
    return None


# ---------------------------------------------------------------------------
# UCloud: generic action caller
# ---------------------------------------------------------------------------


def ucloud_call(account: Account, region: str, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    import logging

    from ucloud.client import Client

    # The SDK logs every request and response at INFO; errors reach the model anyway
    logging.getLogger("ucloud").setLevel(logging.ERROR)

    config = {
        "region": region,
        "public_key": account.access_key,
        "private_key": account.secret_key,
        "timeout": 20,
        "max_retries": 1,
    }
    if account.options.get("project_id"):
        config["project_id"] = account.options["project_id"]
    client = Client(config)
    query = {key: value for key, value in params.items() if value is not None}
    return client.invoke(action, query)


# ---------------------------------------------------------------------------


def describe_error(error: Exception) -> str:
    """Turn any SDK error into one readable line (keys are scrubbed later)."""
    if isinstance(error, CloudError):
        return str(error)
    for convert in (huawei_error, aws_error):
        message = convert(error)
        if message:
            return message
    name = type(error).__name__
    # Aliyun's TeaException / ClientException carry code + message
    code = getattr(error, "code", None)
    message = getattr(error, "message", None) or str(error)
    if code:
        return f"{name} {code}: {message}"
    return f"{name}: {message}"


def cloud_tool(function):
    """Wrap a tool so any error comes back as {"error": ...} with keys scrubbed.

    The model then sees a readable error instead of the run failing, and can
    tell the user what went wrong (missing permission, wrong region, ...).
    """
    import functools
    import logging

    from . import get_account, load_accounts, scrub, scrub_full, to_json

    logger = logging.getLogger("server.plugins.cloud")

    def scrub_all(text: str) -> str:
        # Every configured key is removed from what the model sees: an SDK error
        # message can quote a key, and an overview collects such messages
        try:
            for other in load_accounts().values():
                text = scrub_full(text, other)
        except Exception:
            pass
        return text

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        account_name = kwargs.get("account") or (args[0] if args else None)
        try:
            return scrub_all(function(*args, **kwargs))
        except Exception as error:  # noqa: BLE001 - every error is returned to the model
            account = None
            try:
                account = get_account(account_name) if account_name else None
            except Exception:
                account = None
            message = scrub(describe_error(error), account)
            if not isinstance(error, CloudError):
                logger.warning("%s(account=%s) failed: %s", function.__name__, account_name, scrub_all(message))
            return to_json({"error": scrub_all(message)})

    return wrapper
