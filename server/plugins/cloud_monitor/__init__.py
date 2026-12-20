"""Cloud monitor: hosts, metrics and alarms on Aliyun, Huawei Cloud, AWS and UCloud.

Every tool is read-only and takes an account name from config/accounts.yaml.
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .._cloud import (
    Account,
    CloudError,
    default_period,
    from_epoch_ms,
    from_epoch_s,
    get_account,
    summarize_series,
    time_range,
    to_json,
)
from .._cloud.clients import (
    aliyun_call,
    aliyun_cms_endpoint,
    aliyun_ecs_endpoint,
    aws_client,
    cloud_tool,
    huawei_client,
    ucloud_call,
)

# Common metrics, by short key. Value: (namespace, metric name, unit)
METRICS: Dict[str, Dict[str, Tuple[str, str, str]]] = {
    "aliyun": {
        "cpu": ("acs_ecs_dashboard", "CPUUtilization", "%"),
        "memory": ("acs_ecs_dashboard", "memory_usedutilization", "%（需安装云监控插件）"),
        "disk": ("acs_ecs_dashboard", "diskusage_utilization", "%（需安装云监控插件）"),
        "load": ("acs_ecs_dashboard", "load_1m", "（需安装云监控插件）"),
        "net_in": ("acs_ecs_dashboard", "InternetInRate", "bit/s 公网入"),
        "net_out": ("acs_ecs_dashboard", "InternetOutRate", "bit/s 公网出"),
        "disk_read": ("acs_ecs_dashboard", "DiskReadBPS", "Byte/s"),
        "disk_write": ("acs_ecs_dashboard", "DiskWriteBPS", "Byte/s"),
    },
    "huaweicloud": {
        "cpu": ("SYS.ECS", "cpu_util", "%"),
        "memory": ("AGT.ECS", "mem_usedPercent", "%（需安装 Agent）"),
        "load": ("AGT.ECS", "load_average1", "（需安装 Agent）"),
        "net_in": ("SYS.ECS", "network_incoming_bytes_rate_inband", "Byte/s"),
        "net_out": ("SYS.ECS", "network_outgoing_bytes_rate_inband", "Byte/s"),
        "disk_read": ("SYS.ECS", "disk_read_bytes_rate", "Byte/s"),
        "disk_write": ("SYS.ECS", "disk_write_bytes_rate", "Byte/s"),
    },
    "aws": {
        "cpu": ("AWS/EC2", "CPUUtilization", "%"),
        "memory": ("CWAgent", "mem_used_percent", "%（需安装 CloudWatch Agent）"),
        "net_in": ("AWS/EC2", "NetworkIn", "Byte"),
        "net_out": ("AWS/EC2", "NetworkOut", "Byte"),
        "disk_read": ("AWS/EC2", "EBSReadBytes", "Byte"),
        "disk_write": ("AWS/EC2", "EBSWriteBytes", "Byte"),
        "status_check": ("AWS/EC2", "StatusCheckFailed", "次"),
    },
    "ucloud": {
        "cpu": ("uhost", "CPUUtilization", "%"),
        "memory": ("uhost", "MemUsage", "%（需安装监控 Agent）"),
        "disk": ("uhost", "RootSpaceUsage", "% 系统盘（需安装监控 Agent）"),
        "load": ("uhost", "LoadAvg1m", "（需安装监控 Agent）"),
        "net_in": ("uhost", "NICIn", "bit/s"),
        "net_out": ("uhost", "NICOut", "bit/s"),
        "disk_read": ("uhost", "IORead", "Byte/s"),
        "disk_write": ("uhost", "IOWrite", "Byte/s"),
    },
}
DEFAULT_NAMESPACE = {"aliyun": "acs_ecs_dashboard", "huaweicloud": "SYS.ECS", "aws": "AWS/EC2", "ucloud": "uhost"}


def _resolve_metric(cloud: str, metric: str) -> Tuple[str, str, str]:
    """A short key (cpu, memory, ...), "namespace:metric", or a raw metric name."""
    if metric in METRICS[cloud]:
        return METRICS[cloud][metric]
    if ":" in metric:
        namespace, name = metric.split(":", 1)
        return namespace, name, ""
    return DEFAULT_NAMESPACE[cloud], metric, ""


def _limit(value: int, upper: int = 100) -> int:
    return max(1, min(int(value or 20), upper))


# ---------------------------------------------------------------------------
# list_hosts
# ---------------------------------------------------------------------------


def _hosts_aliyun(account: Account, region: str, limit: int) -> Dict[str, Any]:
    body = aliyun_call(
        account,
        aliyun_ecs_endpoint(region),
        "2014-05-26",
        "DescribeInstances",
        {"RegionId": region, "PageSize": limit, "PageNumber": 1},
    )
    hosts = []
    for item in (body.get("Instances") or {}).get("Instance") or []:
        public = ((item.get("PublicIpAddress") or {}).get("IpAddress") or []) + [
            ip for ip in [(item.get("EipAddress") or {}).get("IpAddress")] if ip
        ]
        private = ((item.get("VpcAttributes") or {}).get("PrivateIpAddress") or {}).get("IpAddress") or []
        hosts.append(
            {
                "id": item.get("InstanceId"),
                "name": item.get("InstanceName"),
                "status": item.get("Status"),
                "type": item.get("InstanceType"),
                "cpu": item.get("Cpu"),
                "memory_mb": item.get("Memory"),
                "os": item.get("OSName"),
                "zone": item.get("ZoneId"),
                "public_ips": public,
                "private_ips": private,
                "expired_time": item.get("ExpiredTime"),
            }
        )
    return {"total": body.get("TotalCount"), "hosts": hosts}


def _hosts_huawei(account: Account, region: str, limit: int) -> Dict[str, Any]:
    from huaweicloudsdkecs.v2 import ListServersDetailsRequest

    response = huawei_client(account, "ecs", region).list_servers_details(ListServersDetailsRequest(limit=limit))
    data = response.to_dict()
    hosts = []
    for server in data.get("servers") or []:
        public, private = [], []
        for addresses in (server.get("addresses") or {}).values():
            for address in addresses or []:
                kind = str(address.get("os_ext_ip_stype") or address.get("OS-EXT-IPS:type") or "")
                (public if kind == "floating" else private).append(address.get("addr"))
        hosts.append(
            {
                "id": server.get("id"),
                "name": server.get("name"),
                "status": server.get("status"),
                "type": (server.get("flavor") or {}).get("name"),
                "os": (server.get("metadata") or {}).get("image_name"),
                "zone": server.get("os_ext_a_zavailability_zone"),
                "public_ips": public,
                "private_ips": private,
            }
        )
    return {"total": data.get("count"), "hosts": hosts}


def _hosts_aws(account: Account, region: str, limit: int) -> Dict[str, Any]:
    response = aws_client(account, "ec2", region).describe_instances(MaxResults=max(5, min(limit, 1000)))
    hosts = []
    for reservation in response.get("Reservations") or []:
        for item in reservation.get("Instances") or []:
            name = next((tag["Value"] for tag in item.get("Tags") or [] if tag.get("Key") == "Name"), "")
            hosts.append(
                {
                    "id": item.get("InstanceId"),
                    "name": name,
                    "status": (item.get("State") or {}).get("Name"),
                    "type": item.get("InstanceType"),
                    "os": item.get("PlatformDetails"),
                    "zone": (item.get("Placement") or {}).get("AvailabilityZone"),
                    "public_ips": [ip for ip in [item.get("PublicIpAddress")] if ip],
                    "private_ips": [ip for ip in [item.get("PrivateIpAddress")] if ip],
                    "launch_time": item.get("LaunchTime"),
                }
            )
    return {"total": len(hosts), "more": bool(response.get("NextToken")), "hosts": hosts[:limit]}


def _hosts_ucloud(account: Account, region: str, limit: int) -> Dict[str, Any]:
    body = ucloud_call(account, region, "DescribeUHostInstance", {"Limit": limit, "Offset": 0})
    hosts = []
    for item in body.get("UHostSet") or []:
        ips = item.get("IPSet") or []
        hosts.append(
            {
                "id": item.get("UHostId"),
                "name": item.get("Name"),
                "status": item.get("State"),
                "cpu": item.get("CPU"),
                "memory_mb": item.get("Memory"),
                "os": item.get("OsName"),
                "zone": item.get("Zone"),
                "public_ips": [ip.get("IP") for ip in ips if ip.get("Type") != "Private"],
                "private_ips": [ip.get("IP") for ip in ips if ip.get("Type") == "Private"],
                "expire_time": from_epoch_s(item.get("ExpireTime")),
            }
        )
    return {"total": body.get("TotalCount"), "hosts": hosts}


@cloud_tool
def list_hosts(account: str, region: Optional[str] = None, limit: int = 50) -> str:
    """List cloud hosts (ECS / EC2 / UHost) of an account in one region.

    Args:
        account: Account name from list_cloud_accounts.
        region: Region id, e.g. cn-hangzhou, cn-north-4, us-east-1, cn-bj2. Defaults to the account's first region.
        limit: Maximum hosts to return (1-100).
    """
    acc = get_account(account)
    region = acc.region(region)
    handler = {"aliyun": _hosts_aliyun, "huaweicloud": _hosts_huawei, "aws": _hosts_aws, "ucloud": _hosts_ucloud}
    data = handler[acc.cloud](acc, region, _limit(limit))
    return to_json({"account": acc.name, "cloud": acc.cloud, "region": region, **data})


# ---------------------------------------------------------------------------
# list_host_metrics
# ---------------------------------------------------------------------------


@cloud_tool
def list_host_metrics(
    account: str, instance_id: Optional[str] = None, region: Optional[str] = None, from_api: bool = False
) -> str:
    """List the host metrics that get_host_metric can query.

    By default returns the common short keys (cpu, memory, disk, load, net_in,
    net_out, disk_read, disk_write) and what they map to on this cloud. With
    from_api=true it also asks the cloud for every metric it has (for AWS and
    Huawei Cloud, the metrics of instance_id).

    Args:
        account: Account name from list_cloud_accounts.
        instance_id: Host id, used with from_api on AWS and Huawei Cloud.
        region: Region id. Defaults to the account's first region.
        from_api: Also list the metrics the cloud API reports.
    """
    acc = get_account(account)
    common = {
        key: {"namespace": namespace, "metric": name, "unit": unit}
        for key, (namespace, name, unit) in METRICS[acc.cloud].items()
    }
    result: Dict[str, Any] = {
        "account": acc.name,
        "cloud": acc.cloud,
        "common": common,
        "usage": "get_host_metric 的 metric 参数可以是上面的简写，也可以是 '命名空间:指标名' 或原始指标名",
    }
    if not from_api:
        return to_json(result)
    region = acc.region(region)
    metrics: List[Dict[str, Any]] = []
    if acc.cloud == "aliyun":
        body = aliyun_call(
            acc,
            aliyun_cms_endpoint(region),
            "2019-01-01",
            "DescribeMetricMetaList",
            {"Namespace": "acs_ecs_dashboard", "PageSize": 200, "PageNumber": 1},
        )
        for item in (body.get("Resources") or {}).get("Resource") or []:
            metrics.append(
                {"metric": item.get("MetricName"), "unit": item.get("Unit"), "description": item.get("Description")}
            )
    elif acc.cloud == "huaweicloud":
        from huaweicloudsdkces.v1 import ListMetricsRequest

        request = ListMetricsRequest(limit=1000, dim_0=f"instance_id,{instance_id}" if instance_id else None)
        data = huawei_client(acc, "ces", region).list_metrics(request).to_dict()
        for item in data.get("metrics") or []:
            metrics.append(
                {"namespace": item.get("namespace"), "metric": item.get("metric_name"), "unit": item.get("unit")}
            )
    elif acc.cloud == "aws":
        kwargs: Dict[str, Any] = {}
        if instance_id:
            kwargs["Dimensions"] = [{"Name": "InstanceId", "Value": instance_id}]
        response = aws_client(acc, "cloudwatch", region).list_metrics(**kwargs)
        seen = set()
        for item in response.get("Metrics") or []:
            key = (item.get("Namespace"), item.get("MetricName"))
            if key not in seen:
                seen.add(key)
                metrics.append({"namespace": key[0], "metric": key[1]})
    else:
        body = ucloud_call(acc, region, "DescribeResourceMetric", {"ResourceType": "uhost"})
        for item in body.get("DataSet") or []:
            metrics.append(
                {"metric": item.get("MetricName"), "unit": item.get("Unit"), "group": item.get("MetricGroup")}
            )
    result["from_api"] = metrics[:300]
    result["from_api_total"] = len(metrics)
    return to_json(result)


# ---------------------------------------------------------------------------
# get_host_metric
# ---------------------------------------------------------------------------


def _series_aliyun(acc, region, instance_id, namespace, metric, start, end, period):
    body = aliyun_call(
        acc,
        aliyun_cms_endpoint(region),
        "2019-01-01",
        "DescribeMetricList",
        {
            "Namespace": namespace,
            "MetricName": metric,
            "Dimensions": json.dumps([{"instanceId": instance_id}]),
            "StartTime": str(int(start.timestamp() * 1000)),
            "EndTime": str(int(end.timestamp() * 1000)),
            "Period": str(period),
            "Length": "1440",
        },
    )
    if body.get("Success") is False:
        raise CloudError(f"阿里云云监控返回错误 {body.get('Code')}: {body.get('Message')}")
    points = json.loads(body.get("Datapoints") or "[]")
    return [(from_epoch_ms(item.get("timestamp")), item.get("Average", item.get("Value"))) for item in points]


def _series_huawei(acc, region, instance_id, namespace, metric, start, end, period):
    from huaweicloudsdkces.v1 import ShowMetricDataRequest

    # Huawei only accepts these periods (1 means raw data)
    period = min((300, 1200, 3600, 14400, 86400), key=lambda allowed: abs(allowed - period))
    request = ShowMetricDataRequest(
        namespace=namespace,
        metric_name=metric,
        dim_0=f"instance_id,{instance_id}",
        filter="average",
        period=period,
        _from=int(start.timestamp() * 1000),
        to=int(end.timestamp() * 1000),
    )
    data = huawei_client(acc, "ces", region).show_metric_data(request).to_dict()
    return [(from_epoch_ms(item.get("timestamp")), item.get("average")) for item in data.get("datapoints") or []]


def _series_aws(acc, region, instance_id, namespace, metric, start, end, period):
    response = aws_client(acc, "cloudwatch", region).get_metric_statistics(
        Namespace=namespace,
        MetricName=metric,
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start,
        EndTime=end,
        Period=period,
        Statistics=["Average"],
    )
    return [(item.get("Timestamp"), item.get("Average")) for item in response.get("Datapoints") or []]


def _series_ucloud(acc, region, instance_id, namespace, metric, start, end, period):
    body = ucloud_call(
        acc,
        region,
        "GetMetric",
        {
            "ResourceType": namespace or "uhost",
            "ResourceId": instance_id,
            "MetricName": [metric],
            "BeginTime": int(start.timestamp()),
            "EndTime": int(end.timestamp()),
        },
    )
    points = (body.get("DataSets") or {}).get(metric) or []
    return [(from_epoch_s(item.get("Timestamp")), item.get("Value")) for item in points]


@cloud_tool
def get_host_metric(
    account: str,
    instance_id: str,
    metric: str = "cpu",
    hours: float = 1,
    region: Optional[str] = None,
    period: Optional[int] = None,
) -> str:
    """Get one metric of one host over the last N hours: min/avg/max/latest and sampled points.

    Args:
        account: Account name from list_cloud_accounts.
        instance_id: Host id from list_hosts (i-xxx, a Huawei server id, i-xxx on AWS, uhost-xxx).
        metric: A short key (cpu, memory, disk, load, net_in, net_out, disk_read, disk_write),
            "namespace:metric", or a raw metric name of the cloud. See list_host_metrics.
        hours: How far back to look, 0.1 to 720 hours.
        region: Region id. Defaults to the account's first region.
        period: Sampling period in seconds. Chosen automatically when omitted.
    """
    acc = get_account(account)
    region = acc.region(region)
    namespace, name, unit = _resolve_metric(acc.cloud, metric)
    start, end = time_range(hours)
    period = int(period or default_period((end - start).total_seconds() / 3600))
    handler = {"aliyun": _series_aliyun, "huaweicloud": _series_huawei, "aws": _series_aws, "ucloud": _series_ucloud}
    points = handler[acc.cloud](acc, region, instance_id, namespace, name, start, end, period)
    summary = summarize_series(points)
    result = {
        "account": acc.name,
        "cloud": acc.cloud,
        "region": region,
        "instance_id": instance_id,
        "namespace": namespace,
        "metric": name,
        "unit": unit,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "period_seconds": period,
        **summary,
    }
    if not summary["count"]:
        result["note"] = "这段时间没有数据：检查实例 ID、区域、指标名是否正确，或该指标是否需要安装监控 Agent"
    return to_json(result)


# ---------------------------------------------------------------------------
# list_active_alarms
# ---------------------------------------------------------------------------


def _alarms_aliyun(acc: Account, region: str, limit: int) -> List[Dict[str, Any]]:
    body = aliyun_call(
        acc,
        aliyun_cms_endpoint(region),
        "2019-01-01",
        "DescribeMetricRuleList",
        {"AlertState": "ALARM", "Page": "1", "PageSize": str(limit)},
    )
    alarms = []
    for item in (body.get("Alarms") or {}).get("Alarm") or []:
        alarms.append(
            {
                "name": item.get("RuleName"),
                "state": item.get("AlertState"),
                "namespace": item.get("Namespace"),
                "metric": item.get("MetricName"),
                "resources": item.get("Resources"),
                "group": item.get("GroupName"),
                "escalations": item.get("Escalations"),
            }
        )
    return alarms


def _alarms_huawei(acc: Account, region: str, limit: int) -> List[Dict[str, Any]]:
    from huaweicloudsdkces.v1 import ListAlarmsRequest

    data = huawei_client(acc, "ces", region).list_alarms(ListAlarmsRequest(limit=100)).to_dict()
    alarms = []
    for item in data.get("metric_alarms") or []:
        if item.get("alarm_state") != "alarm":
            continue
        metric = item.get("metric") or {}
        alarms.append(
            {
                "name": item.get("alarm_name"),
                "state": item.get("alarm_state"),
                "level": item.get("alarm_level"),
                "namespace": metric.get("namespace"),
                "metric": metric.get("metric_name"),
                "resources": metric.get("dimensions"),
                "condition": item.get("condition"),
                "updated": from_epoch_ms(item.get("update_time")),
            }
        )
    return alarms[:limit]


def _alarms_aws(acc: Account, region: str, limit: int) -> List[Dict[str, Any]]:
    response = aws_client(acc, "cloudwatch", region).describe_alarms(StateValue="ALARM", MaxRecords=limit)
    alarms = []
    for item in response.get("MetricAlarms") or []:
        alarms.append(
            {
                "name": item.get("AlarmName"),
                "state": item.get("StateValue"),
                "reason": item.get("StateReason"),
                "namespace": item.get("Namespace"),
                "metric": item.get("MetricName"),
                "resources": item.get("Dimensions"),
                "since": item.get("StateUpdatedTimestamp"),
            }
        )
    for item in response.get("CompositeAlarms") or []:
        alarms.append(
            {"name": item.get("AlarmName"), "state": item.get("StateValue"), "reason": item.get("StateReason")}
        )
    return alarms


def _alarms_ucloud(acc: Account, region: str, limit: int) -> List[Dict[str, Any]]:
    end = datetime.now(timezone.utc)
    start, _ = time_range(24 * 7)
    body = ucloud_call(
        acc,
        region,
        "ListAlertRecord",
        {
            "StartAt": int(start.timestamp()),
            "EndAt": int(end.timestamp()),
            "Limit": limit,
            "OrderType": "desc",
            "Filter": {"Status": ["firing"]},
        },
    )
    alarms = []
    for item in body.get("Data") or []:
        alarms.append(
            {
                "name": item.get("StrategyName"),
                "state": item.get("Status"),
                "level": item.get("Level"),
                "region": item.get("Region"),
                "product": item.get("ProductName"),
                "resource": item.get("ResourceID"),
                "metric": item.get("MetricName"),
                "value": item.get("Value"),
                "threshold": f"{item.get('ThresholdCompare') or ''} {item.get('ThresholdValue')} {item.get('UnitName') or ''}".strip(),
                "since": from_epoch_s(item.get("StartAt")),
            }
        )
    return alarms


@cloud_tool
def list_active_alarms(account: str, region: Optional[str] = None, limit: int = 50) -> str:
    """List monitoring alarms that are firing right now.

    Aliyun, Huawei Cloud and AWS: alarm rules currently in the alarm state in
    the region. UCloud: alert records still firing (last 7 days, all regions).

    Args:
        account: Account name from list_cloud_accounts.
        region: Region id. Defaults to the account's first region.
        limit: Maximum alarms to return (1-100).
    """
    acc = get_account(account)
    region = acc.region(region)
    handler = {"aliyun": _alarms_aliyun, "huaweicloud": _alarms_huawei, "aws": _alarms_aws, "ucloud": _alarms_ucloud}
    alarms = handler[acc.cloud](acc, region, _limit(limit))
    return to_json({"account": acc.name, "cloud": acc.cloud, "region": region, "count": len(alarms), "alarms": alarms})


def get_tools() -> list:
    return [list_hosts, list_host_metrics, get_host_metric, list_active_alarms]
