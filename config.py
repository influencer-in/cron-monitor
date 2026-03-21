# ---------------------------------------------------------------------------
# cron-monitor configuration
# ---------------------------------------------------------------------------
# Set values here, or override with environment variables (useful for systemd
# or Docker without editing files).
#
#   CRON_MONITOR_AWS_REGION
#   CRON_MONITOR_AWS_ACCESS_KEY_ID     (optional; or use standard AWS_ACCESS_KEY_ID)
#   CRON_MONITOR_AWS_SECRET_ACCESS_KEY
#   CRON_MONITOR_AWS_SESSION_TOKEN       (optional, for temporary creds)
#   CRON_MONITOR_ECS_CLUSTER          (required)
#   CRON_MONITOR_RDS_CLUSTER_ID         (optional; CloudWatch RDS metrics)
#   CRON_MONITOR_PI_RESOURCE_ID         (optional; per-host DB load in reports)
#   CRON_MONITOR_DB_PATH
#   CRON_MONITOR_POLL_INTERVAL_SECONDS
#   CRON_MONITOR_METRICS_RETENTION_DAYS
# ---------------------------------------------------------------------------

import os


def _env_str(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    if v is not None and str(v).strip() != "":
        return str(v).strip()
    return default


def _env_int(name: str, default: int) -> int:
    v = os.environ.get(name)
    if v is not None and str(v).strip() != "":
        try:
            return int(v)
        except ValueError:
            pass
    return default


# --- Required for ECS task polling ------------------------------------------
AWS_REGION = _env_str("CRON_MONITOR_AWS_REGION", "us-east-1")
ECS_CLUSTER = _env_str("CRON_MONITOR_ECS_CLUSTER", "")

# --- Optional: CloudWatch + Performance Insights ----------------------------
RDS_CLUSTER_ID = _env_str("CRON_MONITOR_RDS_CLUSTER_ID", "")
PI_RESOURCE_ID = _env_str("CRON_MONITOR_PI_RESOURCE_ID", "")

# --- Tuning -----------------------------------------------------------------
POLL_INTERVAL_SECONDS = _env_int("CRON_MONITOR_POLL_INTERVAL_SECONDS", 60)
DB_PATH = _env_str("CRON_MONITOR_DB_PATH", "cron_monitor.db")
METRICS_RETENTION_DAYS = _env_int("CRON_MONITOR_METRICS_RETENTION_DAYS", 90)
