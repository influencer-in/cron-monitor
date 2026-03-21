"""
AWS API wrappers for cron-monitor.

Covers:
  - ECS  : list + describe tasks, extract cron name and private IP
  - CloudWatch : RDS cluster-wide metrics (CPU, connections, IOPS, memory)
  - Performance Insights : db.load.avg per client host IP
  - CloudWatch Container Insights : ECS task CPU/memory (optional)
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

import config

log = logging.getLogger(__name__)

# Throttle repeated PI auth failure logs (same message every hour at most).
_pi_not_authorized_last_log = 0.0

# ---------------------------------------------------------------------------
# Boto3 client cache (one session per process)
# ---------------------------------------------------------------------------

_session = None


def _get_session() -> boto3.Session:
    """
    Build a single boto3 Session for the process.

    Credentials (first match wins):

    1. ``CRON_MONITOR_AWS_ACCESS_KEY_ID`` + ``CRON_MONITOR_AWS_SECRET_ACCESS_KEY``
       (optional ``CRON_MONITOR_AWS_SESSION_TOKEN``) — explicit, namespaced env vars.
    2. Otherwise the default AWS credential chain: ``AWS_ACCESS_KEY_ID`` /
       ``AWS_SECRET_ACCESS_KEY`` / ``AWS_SESSION_TOKEN``, shared credentials file,
       EC2 instance profile, etc.
    """
    global _session
    if _session is None:
        key = os.environ.get("CRON_MONITOR_AWS_ACCESS_KEY_ID")
        secret = os.environ.get("CRON_MONITOR_AWS_SECRET_ACCESS_KEY")
        token = os.environ.get("CRON_MONITOR_AWS_SESSION_TOKEN")
        if key and secret:
            kwargs = {
                "region_name": config.AWS_REGION,
                "aws_access_key_id": key.strip(),
                "aws_secret_access_key": secret.strip(),
            }
            if token and str(token).strip():
                kwargs["aws_session_token"] = token.strip()
            _session = boto3.Session(**kwargs)
        else:
            # Standard AWS_* env vars, ~/.aws/credentials, IAM role, etc.
            _session = boto3.Session(region_name=config.AWS_REGION)
    return _session


def _ecs():
    return _get_session().client("ecs")


def _cloudwatch():
    return _get_session().client("cloudwatch")


def _pi():
    return _get_session().client("pi")


# ---------------------------------------------------------------------------
# ECS helpers
# ---------------------------------------------------------------------------

def list_running_task_arns() -> list[str]:
    """Return all RUNNING task ARNs in the configured cluster (paginated)."""
    client = _ecs()
    arns = []
    kwargs = {"cluster": config.ECS_CLUSTER, "desiredStatus": "RUNNING"}
    while True:
        resp = client.list_tasks(**kwargs)
        arns.extend(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return arns


def describe_tasks(task_arns: list[str]) -> list[dict]:
    """
    Describe up to 100 tasks per API call (AWS limit).
    Returns raw task dicts from the ECS API.
    """
    if not task_arns:
        return []
    client = _ecs()
    results = []
    for i in range(0, len(task_arns), 100):
        chunk = task_arns[i : i + 100]
        resp = client.describe_tasks(
            cluster=config.ECS_CLUSTER,
            tasks=chunk,
            include=["TAGS"],
        )
        results.extend(resp.get("tasks", []))
    return results


def is_cron_task(task: dict) -> bool:
    """
    Return True only for standalone ``run_task`` workloads (cron / one-off).

    Long-running ECS **service** tasks use ``group`` like ``service:my-svc``;
    those are never treated as crons.
    """
    group = task.get("group", "")
    return not group.startswith("service:")


def extract_cron_name(task: dict) -> str:
    """
    Parse the Django management command name from the container override.

    The ECS task is launched with:
      command = ["python3", "manage.py", "<command_name>"]
    So command[-1] is the cron name.
    Falls back to the task definition family name if the override is absent.
    """
    try:
        overrides = task.get("overrides", {})
        container_overrides = overrides.get("containerOverrides", [])
        if container_overrides:
            cmd = container_overrides[0].get("command", [])
            if cmd:
                return cmd[-1]
    except Exception:
        pass
    # Fallback: use task definition family
    task_def = task.get("taskDefinitionArn", "")
    return task_def.split("/")[-1].split(":")[0]


def extract_private_ip(task: dict) -> str | None:
    """
    Return the ENI private IPv4 address of the Fargate task.
    Used to join with Performance Insights db.host.id dimension.
    """
    for attachment in task.get("attachments", []):
        if attachment.get("type") == "ElasticNetworkInterface":
            for detail in attachment.get("details", []):
                if detail.get("name") == "privateIPv4Address":
                    return detail.get("value")
    return None


def extract_task_id(task_arn: str) -> str:
    """Return the short task ID from its full ARN."""
    return task_arn.split("/")[-1]


def extract_task_definition(task: dict) -> str:
    """Return 'family:revision' from the task definition ARN."""
    arn = task.get("taskDefinitionArn", "")
    return arn.split("/")[-1] if "/" in arn else arn


def format_timestamp(dt) -> str | None:
    """Convert a datetime (possibly timezone-aware) to ISO8601 UTC string."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return str(dt)


# ---------------------------------------------------------------------------
# CloudWatch — RDS cluster-wide metrics
# ---------------------------------------------------------------------------

_RDS_METRICS = [
    ("CPUUtilization",    "cpu_percent",           "Average"),
    ("DatabaseConnections", "db_connections",      "Average"),
    ("ReadIOPS",          "read_iops",             "Average"),
    ("WriteIOPS",         "write_iops",            "Average"),
    ("FreeableMemory",    "freeable_memory_bytes", "Average"),
    ("WriteThroughput",   "write_throughput_bytes","Average"),
    ("ReadThroughput",    "read_throughput_bytes", "Average"),
]


def fetch_rds_metrics(period_seconds: int = 60) -> dict:
    """
    Fetch the latest RDS CloudWatch metrics for the configured cluster.
    Returns a dict with normalised keys (memory/throughput converted to
    MB/KB respectively).
    """
    client = _cloudwatch()
    end   = datetime.now(timezone.utc)
    start = end - timedelta(seconds=period_seconds * 2)  # 2x window for data lag

    result = {}
    dimensions = [{"Name": "DBClusterIdentifier", "Value": config.RDS_CLUSTER_ID}]

    for metric_name, key, stat in _RDS_METRICS:
        try:
            resp = client.get_metric_statistics(
                Namespace="AWS/RDS",
                MetricName=metric_name,
                Dimensions=dimensions,
                StartTime=start,
                EndTime=end,
                Period=period_seconds,
                Statistics=[stat],
            )
            datapoints = sorted(resp.get("Datapoints", []), key=lambda x: x["Timestamp"])
            if datapoints:
                result[key] = datapoints[-1][stat]
            else:
                result[key] = None
        except ClientError as exc:
            log.warning("CloudWatch RDS metric %s failed: %s", metric_name, exc)
            result[key] = None

    # Unit conversions
    if result.get("freeable_memory_bytes") is not None:
        result["freeable_memory_mb"] = result["freeable_memory_bytes"] / (1024 * 1024)
    else:
        result["freeable_memory_mb"] = None
    del result["freeable_memory_bytes"]

    if result.get("write_throughput_bytes") is not None:
        result["write_throughput_kbps"] = result["write_throughput_bytes"] / 1024
    else:
        result["write_throughput_kbps"] = None
    del result["write_throughput_bytes"]

    if result.get("read_throughput_bytes") is not None:
        result["read_throughput_kbps"] = result["read_throughput_bytes"] / 1024
    else:
        result["read_throughput_kbps"] = None
    del result["read_throughput_bytes"]

    return result


# ---------------------------------------------------------------------------
# Performance Insights — per-host DB load
# ---------------------------------------------------------------------------

def normalize_pi_resource_identifier(raw: str) -> str:
    """
    GetResourceMetrics `Identifier` must be the RDS DbiResourceId only:
    pattern ^[a-zA-Z0-9-]+$ (no colons).

    The console shows Resource ID as e.g. ``db-ABCDEFGHIJKLMNOPQRSTUVWXYZ``.
    If someone sets PI_RESOURCE_ID to `db:db-...` (wrong but common), strip
    the leading `db:` so the API still works.
    """
    rid = (raw or "").strip()
    while rid.lower().startswith("db:"):
        rid = rid[3:].strip()
    return rid


def fetch_pi_metrics(period_seconds: int = 60) -> list[dict]:
    """
    Fetch db.load.avg grouped by db.host.id from Performance Insights.

    Returns a list of dicts: [{"sampled_at": <iso>, "host_ip": <ip>, "db_load": <float>}]

    Each host_ip matches an ECS task's private_ip stored in cron_runs, giving
    per-cron DB load attribution even when multiple crons run simultaneously.
    """
    global _pi_not_authorized_last_log
    identifier = normalize_pi_resource_identifier(config.PI_RESOURCE_ID)
    if not identifier:
        return []

    client = _pi()
    end   = datetime.now(timezone.utc)
    start = end - timedelta(seconds=period_seconds * 2)

    try:
        resp = client.get_resource_metrics(
            ServiceType="RDS",
            Identifier=identifier,
            MetricQueries=[
                {
                    "Metric": "db.load.avg",
                    "GroupBy": {
                        "Group": "db.host",
                        "Dimensions": ["db.host.id"],
                        "Limit": 25,
                    },
                }
            ],
            StartTime=start,
            EndTime=end,
            PeriodInSeconds=period_seconds,
        )
    except ClientError as exc:
        err = exc.response.get("Error", {}) if exc.response else {}
        code = err.get("Code", "")
        if code == "NotAuthorizedException":
            now = time.monotonic()
            if now - _pi_not_authorized_last_log >= 3600:
                _pi_not_authorized_last_log = now
                log.warning(
                    "Performance Insights NotAuthorizedException for resource %r — "
                    "the IAM principal cannot read PI for this DB in this account. "
                    "Fix: (1) Run `aws sts get-caller-identity` and confirm Account "
                    "matches the RDS console account. (2) Attach managed policy "
                    "`AmazonRDSPerformanceInsightsReadOnly` to the EC2 instance role "
                    "or IAM user (or add pi:GetResourceMetrics + pi:DescribeDimensionKeys). "
                    "(3) Confirm PI_RESOURCE_ID is the writer DbiResourceId from "
                    "DescribeDBInstances. Raw error: %s",
                    identifier,
                    err.get("Message", exc),
                )
            else:
                log.debug("PI GetResourceMetrics NotAuthorizedException (suppressed)")
        else:
            log.warning("Performance Insights query failed: %s", exc)
        return []

    rows = []
    for metric_list in resp.get("MetricList", []):
        key = metric_list.get("Key", {})
        host_ip = key.get("Dimensions", {}).get("db.host.id", "unknown")
        for dp in metric_list.get("DataPoints", []):
            ts  = dp.get("Timestamp")
            val = dp.get("Value")
            if ts is not None and val is not None:
                rows.append({
                    "sampled_at": format_timestamp(ts),
                    "host_ip":    host_ip,
                    "db_load":    val,
                })
    return rows


# ---------------------------------------------------------------------------
# CloudWatch Container Insights — ECS per-task CPU/memory (optional)
# ---------------------------------------------------------------------------

def fetch_ecs_task_metrics(task_id: str, period_seconds: int = 60) -> dict:
    """
    Fetch CpuUtilized and MemoryUtilized for a specific ECS task via
    Container Insights. Returns empty dict if Container Insights is not
    enabled or no data is available.
    """
    client = _cloudwatch()
    end   = datetime.now(timezone.utc)
    start = end - timedelta(seconds=period_seconds * 2)

    dimensions = [
        {"Name": "ClusterName", "Value": config.ECS_CLUSTER},
        {"Name": "TaskId",      "Value": task_id},
    ]
    result = {}
    for metric_name, key in [("CpuUtilized", "cpu_utilized_vcpu"),
                               ("MemoryUtilized", "memory_utilized_mb")]:
        try:
            resp = client.get_metric_statistics(
                Namespace="ECS/ContainerInsights",
                MetricName=metric_name,
                Dimensions=dimensions,
                StartTime=start,
                EndTime=end,
                Period=period_seconds,
                Statistics=["Average"],
            )
            datapoints = sorted(resp.get("Datapoints", []), key=lambda x: x["Timestamp"])
            result[key] = datapoints[-1]["Average"] if datapoints else None
        except ClientError:
            result[key] = None
    return result
