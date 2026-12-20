"""Cloud security: host security alerts, vulnerabilities, baseline and score.

Products: Aliyun Security Center (云安全中心), Huawei Cloud HSS (主机安全),
AWS GuardDuty / Inspector / Security Hub, UCloud UHIDS (主机入侵检测).
Every tool is read-only and takes an account name from config/accounts.yaml.
"""

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from .._cloud import Account, CloudError, from_epoch_ms, get_account, to_json
from .._cloud.clients import (
    aliyun_call,
    aliyun_sas_endpoint,
    aws_client,
    cloud_tool,
    describe_error,
    huawei_client,
    ucloud_call,
)

SAS_VERSION = "2018-12-03"
HUAWEI_ALL_EPS = "all_granted_eps"  # every enterprise project the key can see


def _limit(value: int, upper: int = 100) -> int:
    return max(1, min(int(value or 20), upper))


def _sas(acc: Account, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
    return aliyun_call(acc, aliyun_sas_endpoint(acc), SAS_VERSION, action, {"Lang": "zh", **params})


def _counts(section: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Only the *Count fields of an Aliyun statistics block."""
    return {key: value for key, value in (section or {}).items() if key.endswith("Count")}


def _try(parts: Dict[str, Any], errors: Dict[str, str], key: str, call: Callable[[], Any]) -> None:
    """Run one part of an overview; a failing part is reported, not fatal."""
    try:
        parts[key] = call()
    except Exception as error:  # noqa: BLE001
        errors[key] = describe_error(error)


def _huawei(acc: Account, region: str):
    return huawei_client(acc, "hss", region)


# ---------------------------------------------------------------------------
# get_security_overview
# ---------------------------------------------------------------------------


def _overview_aliyun(acc: Account, region: str) -> Dict[str, Any]:
    parts: Dict[str, Any] = {}
    errors: Dict[str, str] = {}

    def score():
        body = _sas(acc, "DescribeSecureSuggestion", {})
        return {
            "score": body.get("Score"),
            "calculated_at": body.get("CalTime"),
            "deductions": [
                {
                    "type": item.get("SuggestType"),
                    "points": item.get("Points"),
                    "items": [detail.get("Title") for detail in item.get("Detail") or []],
                }
                for item in body.get("Suggestions") or []
            ],
        }

    def stats():
        body = _sas(acc, "DescribeSecurityStatInfo", {})
        return {
            "security_events": _counts(body.get("SecurityEvent")),
            "vulnerabilities": _counts(body.get("Vulnerability")),
            "baseline": _counts(body.get("HealthCheck")),
            "attacks": _counts(body.get("AttackEvent")),
        }

    _try(parts, errors, "score", score)
    _try(parts, errors, "statistics", stats)
    return {**parts, "errors": errors} if errors else parts


def _overview_huawei(acc: Account, region: str) -> Dict[str, Any]:
    from huaweicloudsdkhss.v5 import (
        ShowBaselineStatisticRequest,
        ShowEventStatisticsRequest,
        ShowSecurityScoreRequest,
        ShowVulStaticsRequest,
    )

    client = _huawei(acc, region)
    parts: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    _try(
        parts,
        errors,
        "score",
        lambda: client.show_security_score(ShowSecurityScoreRequest(enterprise_project_id=HUAWEI_ALL_EPS)).to_dict(),
    )
    _try(
        parts,
        errors,
        "events_last_7_days",
        lambda: client.show_event_statistics(
            ShowEventStatisticsRequest(enterprise_project_id=HUAWEI_ALL_EPS, category="host", last_days=7)
        ).to_dict(),
    )
    _try(
        parts,
        errors,
        "vulnerabilities",
        lambda: client.show_vul_statics(ShowVulStaticsRequest(enterprise_project_id=HUAWEI_ALL_EPS)).to_dict(),
    )
    _try(
        parts,
        errors,
        "baseline",
        lambda: client.show_baseline_statistic(
            ShowBaselineStatisticRequest(enterprise_project_id=HUAWEI_ALL_EPS)
        ).to_dict(),
    )
    return {**parts, "errors": errors} if errors else parts


def _overview_aws(acc: Account, region: str) -> Dict[str, Any]:
    parts: Dict[str, Any] = {"score": "AWS 没有提供安全评分接口，下面是各服务的问题数量"}
    errors: Dict[str, str] = {}

    def guardduty():
        client = aws_client(acc, "guardduty", region)
        detectors = client.list_detectors().get("DetectorIds") or []
        if not detectors:
            return "该区域未启用 GuardDuty"
        stats = client.get_findings_statistics(
            DetectorId=detectors[0],
            FindingStatisticTypes=["COUNT_BY_SEVERITY"],
            FindingCriteria={"Criterion": {"service.archived": {"Eq": ["false"]}}},
        )
        by_severity = (stats.get("FindingStatistics") or {}).get("CountBySeverity") or {}
        # GuardDuty severity: 7-8.9 high, 4-6.9 medium, 1-3.9 low
        buckets = {"high": 0, "medium": 0, "low": 0}
        for severity, count in by_severity.items():
            value = float(severity)
            buckets["high" if value >= 7 else "medium" if value >= 4 else "low"] += count
        return {"active_findings": buckets}

    def security_hub_failed():
        client = aws_client(acc, "securityhub", region)
        counts: Dict[str, int] = {}
        token = None
        for _ in range(10):  # at most 1000 findings
            kwargs: Dict[str, Any] = {"Filters": _failed_controls_filter(), "MaxResults": 100}
            if token:
                kwargs["NextToken"] = token
            response = client.get_findings(**kwargs)
            for finding in response.get("Findings") or []:
                label = (finding.get("Severity") or {}).get("Label", "UNKNOWN")
                counts[label] = counts.get(label, 0) + 1
            token = response.get("NextToken")
            if not token:
                break
        return {"failed_controls_by_severity": counts, "truncated": bool(token)}

    def inspector():
        client = aws_client(acc, "inspector2", region)
        response = client.list_finding_aggregations(aggregationType="ACCOUNT")
        return response.get("responses") or []

    _try(parts, errors, "guardduty", guardduty)
    _try(parts, errors, "security_hub_baseline", security_hub_failed)
    _try(parts, errors, "inspector_vulnerabilities", inspector)
    return {**parts, "errors": errors} if errors else parts


def _overview_ucloud(acc: Account, region: str) -> Dict[str, Any]:
    parts: Dict[str, Any] = {"score": "UCloud 主机安全没有提供安全评分接口，下面是告警和 Agent 统计"}
    errors: Dict[str, str] = {}
    _try(
        parts,
        errors,
        "warnings",
        lambda: ucloud_call(acc, region, "ListUHostsecWarnStatisticsV2", {}).get("WarnStatistics"),
    )
    _try(parts, errors, "agents", lambda: ucloud_call(acc, region, "AgentWarnningStatistic", {}).get("Result"))
    _try(
        parts,
        errors,
        "deployment",
        lambda: {
            key: value
            for key, value in ucloud_call(acc, region, "GetUHostsecAgentDeploymentStatistics", {}).items()
            if key in ("Installed", "Uninstalled")
        },
    )
    return {**parts, "errors": errors} if errors else parts


@cloud_tool
def get_security_overview(account: str, region: Optional[str] = None) -> str:
    """Security overview of an account: security score, and counts of alerts, vulnerabilities and baseline failures.

    Aliyun: Security Center score and deductions. Huawei Cloud: HSS security
    score and statistics. AWS: GuardDuty, Security Hub failed controls and
    Inspector counts (AWS has no single score). UCloud: UHIDS alert and agent
    statistics (no score). A part that fails (e.g. a service not enabled or a
    missing permission) is listed under "errors" and the rest is still returned.

    Args:
        account: Account name from list_cloud_accounts.
        region: Region id. Defaults to the account's first region.
    """
    acc = get_account(account)
    region = acc.region(region)
    handler = {
        "aliyun": _overview_aliyun,
        "huaweicloud": _overview_huawei,
        "aws": _overview_aws,
        "ucloud": _overview_ucloud,
    }
    return to_json({"account": acc.name, "cloud": acc.cloud, "region": region, **handler[acc.cloud](acc, region)})


# ---------------------------------------------------------------------------
# list_security_alerts
# ---------------------------------------------------------------------------

ALIYUN_LEVELS = {"high": "serious", "medium": "suspicious", "low": "remind"}
HUAWEI_LEVELS = {"high": "High", "medium": "Medium", "low": "Low", "critical": "Critical"}


def _alerts_aliyun(acc: Account, region: str, limit: int, level: Optional[str]) -> Dict[str, Any]:
    body = _sas(
        acc,
        "DescribeSuspEvents",
        {"CurrentPage": "1", "PageSize": str(limit), "Dealed": "N", "Levels": ALIYUN_LEVELS.get(level or "", None)},
    )
    alerts = [
        {
            "name": item.get("AlarmEventNameDisplay") or item.get("Name"),
            "type": item.get("AlarmEventTypeDisplay"),
            "level": item.get("Level"),
            "host": item.get("InstanceName"),
            "instance_id": item.get("InstanceId"),
            "public_ip": item.get("InternetIp"),
            "private_ip": item.get("IntranetIp"),
            "first_time": item.get("OccurrenceTime"),
            "last_time": item.get("LastTime"),
            "status": item.get("EventStatus"),
            "description": (item.get("Desc") or "")[:300],
        }
        for item in body.get("SuspEvents") or []
    ]
    return {"total": body.get("TotalCount"), "alerts": alerts}


def _alerts_huawei(acc: Account, region: str, limit: int, level: Optional[str]) -> Dict[str, Any]:
    from huaweicloudsdkhss.v5 import ListSecurityEventsRequest

    request = ListSecurityEventsRequest(
        category="host",
        enterprise_project_id=HUAWEI_ALL_EPS,
        last_days=30,
        handle_status="unhandled",
        severity=HUAWEI_LEVELS.get(level or "", None),
        limit=limit,
        offset=0,
    )
    data = _huawei(acc, region).list_security_events(request).to_dict()
    alerts = [
        {
            "name": item.get("event_name"),
            "type": item.get("event_type"),
            "level": item.get("severity"),
            "host": item.get("host_name"),
            "instance_id": item.get("host_id"),
            "public_ip": item.get("public_ip"),
            "private_ip": item.get("private_ip"),
            "time": from_epoch_ms(item.get("occur_time")),
            "status": item.get("handle_status"),
            "attack_phase": item.get("attack_phase"),
            "recommendation": (item.get("recommendation") or "")[:300],
        }
        for item in data.get("data_list") or []
    ]
    return {"total": data.get("total_num"), "alerts": alerts, "scope": "最近 30 天未处理的主机告警"}


def _alerts_aws(acc: Account, region: str, limit: int, level: Optional[str]) -> Dict[str, Any]:
    client = aws_client(acc, "guardduty", region)
    detectors = client.list_detectors().get("DetectorIds") or []
    if not detectors:
        raise CloudError(f"区域 {region} 未启用 GuardDuty")
    criterion: Dict[str, Any] = {"service.archived": {"Eq": ["false"]}}
    minimum = {"high": 7, "medium": 4, "low": 1}.get(level or "")
    if minimum:
        criterion["severity"] = {"GreaterThanOrEqual": minimum}
    ids = (
        client.list_findings(
            DetectorId=detectors[0],
            FindingCriteria={"Criterion": criterion},
            SortCriteria={"AttributeName": "updatedAt", "OrderBy": "DESC"},
            MaxResults=min(limit, 50),
        ).get("FindingIds")
        or []
    )
    findings = client.get_findings(DetectorId=detectors[0], FindingIds=ids).get("Findings") if ids else []
    alerts = []
    for item in findings or []:
        instance = (item.get("Resource") or {}).get("InstanceDetails") or {}
        alerts.append(
            {
                "name": item.get("Title"),
                "type": item.get("Type"),
                "level": item.get("Severity"),
                "instance_id": instance.get("InstanceId"),
                "resource_type": (item.get("Resource") or {}).get("ResourceType"),
                "count": (item.get("Service") or {}).get("Count"),
                "first_time": (item.get("Service") or {}).get("EventFirstSeen"),
                "last_time": item.get("UpdatedAt"),
                "description": (item.get("Description") or "")[:300],
            }
        )
    return {"source": "GuardDuty", "alerts": alerts}


def _alerts_ucloud(acc: Account, region: str, limit: int, level: Optional[str]) -> Dict[str, Any]:
    now = datetime.now()  # UHIDS takes local "Y-m-d H:M:S" strings
    days = ucloud_call(
        acc,
        region,
        "ListUHostsecWarnDaysStatisticsV2",
        {
            "StartTime": (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"),
            "EndTime": now.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    totals = ucloud_call(acc, region, "ListUHostsecWarnStatisticsV2", {})
    return {
        "note": "UCloud 主机入侵检测没有开放单条告警的查询接口，这里是按类型的告警数量；单条告警请在控制台查看",
        "current": totals.get("WarnStatistics"),
        "daily_last_7_days": days.get("Statistics"),
    }


@cloud_tool
def list_security_alerts(
    account: str, region: Optional[str] = None, limit: int = 20, level: Optional[str] = None
) -> str:
    """List unhandled host intrusion / security alerts (newest first).

    Aliyun: Security Center alerts. Huawei Cloud: HSS host events of the last
    30 days. AWS: GuardDuty findings. UCloud: only alert counts by type are
    available through its API.

    Args:
        account: Account name from list_cloud_accounts.
        region: Region id (Huawei Cloud and AWS are per region). Defaults to the account's first region.
        limit: Maximum alerts to return (1-100).
        level: Only this severity: high, medium or low (critical also on Huawei Cloud).
    """
    acc = get_account(account)
    region = acc.region(region)
    handler = {"aliyun": _alerts_aliyun, "huaweicloud": _alerts_huawei, "aws": _alerts_aws, "ucloud": _alerts_ucloud}
    data = handler[acc.cloud](acc, region, _limit(limit), (level or "").lower() or None)
    return to_json({"account": acc.name, "cloud": acc.cloud, "region": region, **data})


# ---------------------------------------------------------------------------
# list_vulnerabilities
# ---------------------------------------------------------------------------

ALIYUN_VUL_TYPES = {"linux": "cve", "windows": "sys", "web": "cms", "app": "app", "emergency": "emg"}
HUAWEI_VUL_TYPES = {"linux": "linux_vul", "windows": "windows_vul", "web": "web_cms", "app": "app_vul"}


def _vulns_aliyun(acc: Account, region: str, limit: int, kind: str) -> Dict[str, Any]:
    body = _sas(
        acc,
        "DescribeVulList",
        {"Type": ALIYUN_VUL_TYPES.get(kind, "cve"), "Dealed": "n", "CurrentPage": "1", "PageSize": str(limit)},
    )
    vulns = [
        {
            "name": item.get("AliasName") or item.get("Name"),
            "id": item.get("Name"),
            "necessity": item.get("Necessity"),
            "host": item.get("InstanceName"),
            "instance_id": item.get("InstanceId"),
            "public_ip": item.get("InternetIp"),
            "private_ip": item.get("IntranetIp"),
            "first_found": from_epoch_ms(item.get("FirstTs")),
            "last_found": from_epoch_ms(item.get("LastTs")),
            "status": item.get("Status"),
        }
        for item in body.get("VulRecords") or []
    ]
    return {"total": body.get("TotalCount"), "vulnerabilities": vulns}


def _vulns_huawei(acc: Account, region: str, limit: int, kind: str) -> Dict[str, Any]:
    from huaweicloudsdkhss.v5 import ListVulnerabilitiesRequest

    request = ListVulnerabilitiesRequest(
        enterprise_project_id=HUAWEI_ALL_EPS, type=HUAWEI_VUL_TYPES.get(kind, "linux_vul"), limit=limit, offset=0
    )
    data = _huawei(acc, region).list_vulnerabilities(request).to_dict()
    vulns = [
        {
            "name": item.get("vul_name"),
            "id": item.get("vul_id"),
            "severity": item.get("severity_level"),
            "repair_necessity": item.get("repair_necessity"),
            "cves": [cve.get("cve_id") for cve in item.get("cve_list") or []][:5],
            "hosts": item.get("host_num"),
            "unhandled_hosts": item.get("unhandle_host_num"),
            "last_scan": from_epoch_ms(item.get("scan_time")),
            "solution": (item.get("solution_detail") or "")[:300],
        }
        for item in data.get("data_list") or []
    ]
    return {"total": data.get("total_num"), "vulnerabilities": vulns}


def _vulns_aws(acc: Account, region: str, limit: int, kind: str) -> Dict[str, Any]:
    response = aws_client(acc, "inspector2", region).list_findings(
        maxResults=limit,
        filterCriteria={
            "findingStatus": [{"comparison": "EQUALS", "value": "ACTIVE"}],
            "findingType": [{"comparison": "EQUALS", "value": "PACKAGE_VULNERABILITY"}],
        },
        sortCriteria={"field": "SEVERITY", "sortOrder": "DESC"},
    )
    vulns = []
    for item in response.get("findings") or []:
        details = item.get("packageVulnerabilityDetails") or {}
        resources = item.get("resources") or [{}]
        vulns.append(
            {
                "name": item.get("title"),
                "id": details.get("vulnerabilityId"),
                "severity": item.get("severity"),
                "score": item.get("inspectorScore"),
                "resource": resources[0].get("id"),
                "resource_type": resources[0].get("type"),
                "packages": [package.get("name") for package in details.get("vulnerablePackages") or []][:5],
                "fix_available": item.get("fixAvailable"),
                "first_found": item.get("firstObservedAt"),
            }
        )
    return {"source": "Inspector", "more": bool(response.get("nextToken")), "vulnerabilities": vulns}


def _vulns_ucloud(acc: Account, region: str, limit: int, kind: str) -> Dict[str, Any]:
    body = ucloud_call(acc, region, "VulStatisticTopN", {"TopN": max(10, limit)})
    vulns = [
        {"name": item.get("Name"), "id": item.get("VulID"), "hosts": item.get("AgentCount")}
        for item in body.get("Result") or []
    ]
    return {"note": "UCloud 只开放了影响主机数最多的漏洞排行", "vulnerabilities": vulns[:limit]}


@cloud_tool
def list_vulnerabilities(account: str, region: Optional[str] = None, limit: int = 20, kind: str = "linux") -> str:
    """List unfixed host vulnerabilities.

    Aliyun: Security Center vulnerabilities. Huawei Cloud: HSS vulnerabilities
    (with affected host counts). AWS: Inspector package vulnerabilities.
    UCloud: top vulnerabilities by affected hosts.

    Args:
        account: Account name from list_cloud_accounts.
        region: Region id. Defaults to the account's first region.
        limit: Maximum vulnerabilities to return (1-100).
        kind: linux, windows, web (CMS), app, or emergency (Aliyun only). Ignored on AWS and UCloud.
    """
    acc = get_account(account)
    region = acc.region(region)
    handler = {"aliyun": _vulns_aliyun, "huaweicloud": _vulns_huawei, "aws": _vulns_aws, "ucloud": _vulns_ucloud}
    data = handler[acc.cloud](acc, region, _limit(limit), (kind or "linux").lower())
    return to_json({"account": acc.name, "cloud": acc.cloud, "region": region, **data})


# ---------------------------------------------------------------------------
# list_baseline_risks
# ---------------------------------------------------------------------------


def _failed_controls_filter() -> Dict[str, Any]:
    return {
        "ComplianceStatus": [{"Value": "FAILED", "Comparison": "EQUALS"}],
        "RecordState": [{"Value": "ACTIVE", "Comparison": "EQUALS"}],
        "WorkflowStatus": [
            {"Value": "NEW", "Comparison": "EQUALS"},
            {"Value": "NOTIFIED", "Comparison": "EQUALS"},
        ],
    }


def _baseline_aliyun(acc: Account, region: str, limit: int) -> Dict[str, Any]:
    body = _sas(acc, "DescribeCheckWarningSummary", {"CurrentPage": "1", "PageSize": str(limit)})
    risks = []
    for item in body.get("WarningSummarys") or []:
        failed = sum(int(item.get(key) or 0) for key in ("HighWarningCount", "MediumWarningCount", "LowWarningCount"))
        if not failed:
            continue
        risks.append(
            {
                "name": item.get("RiskName"),
                "type": item.get("TypeAlias"),
                "sub_type": item.get("SubTypeAlias"),
                "level": item.get("Level"),
                "hosts": item.get("WarningMachineCount"),
                "failed_items": {
                    "high": item.get("HighWarningCount"),
                    "medium": item.get("MediumWarningCount"),
                    "low": item.get("LowWarningCount"),
                },
                "last_found": item.get("LastFoundTime"),
            }
        )
    return {"total": body.get("TotalCount"), "risks": risks}


def _baseline_huawei(acc: Account, region: str, limit: int) -> Dict[str, Any]:
    from huaweicloudsdkhss.v5 import ListRiskConfigsRequest

    data = (
        _huawei(acc, region)
        .list_risk_configs(ListRiskConfigsRequest(enterprise_project_id=HUAWEI_ALL_EPS, limit=limit, offset=0))
        .to_dict()
    )
    risks = [
        {
            "name": item.get("check_name"),
            "type": item.get("check_type_desc") or item.get("check_type"),
            "standard": item.get("standard"),
            "level": item.get("severity"),
            "hosts": item.get("host_num"),
            "failed_rules": item.get("failed_rule_num"),
            "total_rules": item.get("check_rule_num"),
            "last_scan": from_epoch_ms(item.get("scan_time")),
        }
        for item in data.get("data_list") or []
        if int(item.get("failed_rule_num") or 0) > 0
    ]
    return {"total": data.get("total_num"), "risks": risks}


def _baseline_aws(acc: Account, region: str, limit: int) -> Dict[str, Any]:
    response = aws_client(acc, "securityhub", region).get_findings(
        Filters=_failed_controls_filter(),
        SortCriteria=[{"Field": "SeverityNormalized", "SortOrder": "desc"}],
        MaxResults=limit,
    )
    risks = [
        {
            "name": item.get("Title"),
            "level": (item.get("Severity") or {}).get("Label"),
            "control": (item.get("Compliance") or {}).get("SecurityControlId") or item.get("GeneratorId"),
            "resource": ((item.get("Resources") or [{}])[0]).get("Id"),
            "resource_type": ((item.get("Resources") or [{}])[0]).get("Type"),
            "updated": item.get("UpdatedAt"),
            "remediation": ((item.get("Remediation") or {}).get("Recommendation") or {}).get("Url"),
        }
        for item in response.get("Findings") or []
    ]
    return {"source": "Security Hub", "more": bool(response.get("NextToken")), "risks": risks}


def _baseline_ucloud(acc: Account, region: str, limit: int) -> Dict[str, Any]:
    risks: List[Dict[str, Any]] = []
    for check_type, label in (("sys", "系统"), ("app", "应用")):
        body = ucloud_call(acc, region, "QueryUHostSecWarningBaseChecks", {"Type": check_type})
        for item in body.get("Result") or []:
            risks.append(
                {
                    "name": item.get("Description"),
                    "type": f"{label} {item.get('AppName') or item.get('RiskType') or ''}".strip(),
                    "level": item.get("RiskLevel"),
                    "hosts": item.get("AgentCount"),
                    "rule_id": item.get("RuleID"),
                }
            )
    return {"risks": risks[:limit]}


@cloud_tool
def list_baseline_risks(account: str, region: Optional[str] = None, limit: int = 20) -> str:
    """List baseline / configuration checks that currently fail (weak passwords, risky settings, compliance controls).

    Aliyun: Security Center baseline checks. Huawei Cloud: HSS configuration
    checks. AWS: failed Security Hub controls. UCloud: UHIDS baseline warnings.

    Args:
        account: Account name from list_cloud_accounts.
        region: Region id. Defaults to the account's first region.
        limit: Maximum items to return (1-100).
    """
    acc = get_account(account)
    region = acc.region(region)
    handler = {
        "aliyun": _baseline_aliyun,
        "huaweicloud": _baseline_huawei,
        "aws": _baseline_aws,
        "ucloud": _baseline_ucloud,
    }
    data = handler[acc.cloud](acc, region, _limit(limit))
    return to_json({"account": acc.name, "cloud": acc.cloud, "region": region, **data})


def get_tools() -> list:
    return [get_security_overview, list_security_alerts, list_vulnerabilities, list_baseline_risks]
