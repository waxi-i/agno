"""Cloud accounts: lets the assistant see which cloud accounts are configured.

Accounts live in config/accounts.yaml (see config/accounts.example.yaml).
Only names, clouds and regions are shown; keys never are.
"""

from .._cloud import CLOUDS, load_accounts, to_json
from .._cloud.clients import cloud_tool


@cloud_tool
def list_cloud_accounts() -> str:
    """List the configured cloud accounts (name, cloud, regions, description).

    Call this first when the user does not name an account, then pass the
    account name to the cloud monitor and cloud security tools. Supported
    clouds: aliyun (阿里云), huaweicloud (华为云), aws, ucloud.
    """
    accounts = [account.public_info() for account in load_accounts().values()]
    return to_json({"accounts": accounts, "clouds": CLOUDS})


def get_tools() -> list:
    return [list_cloud_accounts]
