#!/usr/bin/env python3
"""
monitor.py — main daemon for cron-monitor.

Wakes every POLL_INTERVAL_SECONDS and:
  1. Lists all RUNNING tasks on the ECS cluster.
  2. Filters out service-managed tasks (Celery, web service).
  3. Detects newly started cron tasks → INSERT into cron_runs.
  4. Detects stopped cron tasks → UPDATE cron_runs with stop time + reason.
  5. Samples RDS CloudWatch metrics → INSERT into rds_metrics.
  6. Samples Performance Insights db.load.avg per host IP → INSERT into pi_metrics.
  7. Optionally samples ECS Container Insights per task → INSERT into ecs_metrics.
  8. Periodically purges old metric rows (retention window from config).

Run:
    python monitor.py              # foreground
    systemctl start cron-monitor   # via systemd (see monitor.service)
"""

import logging
import signal
import sys
import time
from datetime import datetime, timezone

import aws
import config
import db

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("monitor")

# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------

_running = True


def _handle_signal(signum, _frame):
    global _running
    log.info("Received signal %s — shutting down after current poll.", signum)
    _running = False


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT,  _handle_signal)

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

# task_arn → cron_name (in-memory cache of what we think is running)
_known_running: dict[str, str] = {}

# How often to run the retention purge (every N polls)
_PURGE_EVERY_N_POLLS = 1440  # ~1 day at 60s interval
_poll_count = 0


# ---------------------------------------------------------------------------
# Poll helpers
# ---------------------------------------------------------------------------

def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _poll_ecs():
    """
    Detect newly started and newly stopped cron tasks.
    Updates _known_running and writes to cron_runs table.
    """
    global _known_running

    # --- 1. Get currently running task ARNs ---
    try:
        running_arns = aws.list_running_task_arns()
    except Exception as exc:
        log.error("list_running_task_arns failed: %s", exc)
        return

    # --- 2. Describe all running tasks ---
    current_tasks = {}  # arn → task dict (cron tasks only)
    if running_arns:
        try:
            tasks = aws.describe_tasks(running_arns)
        except Exception as exc:
            log.error("describe_tasks failed: %s", exc)
            return

        for task in tasks:
            if not aws.is_cron_task(task):
                continue
            arn = task.get("taskArn", "")
            if arn:
                current_tasks[arn] = task

    # --- 3. Detect newly started tasks ---
    for arn, task in current_tasks.items():
        if arn not in _known_running:
            cron_name   = aws.extract_cron_name(task)
            task_id     = aws.extract_task_id(arn)
            task_def    = aws.extract_task_definition(task)
            private_ip  = aws.extract_private_ip(task)
            started_at  = aws.format_timestamp(task.get("startedAt"))
            if started_at is None:
                started_at = _utcnow()

            db.upsert_cron_run(
                task_arn=arn,
                task_id=task_id,
                cron_name=cron_name,
                task_definition=task_def,
                private_ip=private_ip,
                started_at=started_at,
            )
            _known_running[arn] = cron_name
            log.info(
                "STARTED  cron=%-45s  task_id=%s  ip=%s",
                cron_name, task_id, private_ip or "unknown",
            )

    # --- 4. Detect stopped tasks ---
    stopped_arns = set(_known_running.keys()) - set(current_tasks.keys())
    if stopped_arns:
        try:
            stopped_tasks = aws.describe_tasks(list(stopped_arns))
        except Exception as exc:
            log.error("describe_tasks (stopped) failed: %s", exc)
            stopped_tasks = []

        stopped_by_arn = {t.get("taskArn"): t for t in stopped_tasks}

        for arn in stopped_arns:
            cron_name = _known_running.pop(arn, "unknown")
            task      = stopped_by_arn.get(arn, {})

            stopped_at  = aws.format_timestamp(task.get("stoppedAt"))
            stop_reason = task.get("stoppedReason", "unknown")
            exit_code   = None
            containers  = task.get("containers", [])
            if containers:
                exit_code = containers[0].get("exitCode")

            if stopped_at is None:
                stopped_at = _utcnow()

            db.complete_cron_run(
                task_arn=arn,
                stopped_at=stopped_at,
                stop_reason=stop_reason,
                exit_code=exit_code,
            )

            killed = (exit_code == 137 or "stopped by user" in (stop_reason or "").lower())
            status = "KILLED" if killed else "STOPPED"
            task_id = aws.extract_task_id(arn)
            log.info(
                "%-7s  cron=%-45s  task_id=%s  reason=%s  exit=%s",
                status, cron_name, task_id, stop_reason, exit_code,
            )


def _poll_rds_metrics():
    """Sample RDS CloudWatch metrics and write one row to rds_metrics."""
    if not config.RDS_CLUSTER_ID:
        return
    try:
        m = aws.fetch_rds_metrics(period_seconds=config.POLL_INTERVAL_SECONDS)
        db.insert_rds_metrics(
            sampled_at=_utcnow(),
            cpu_percent=m.get("cpu_percent"),
            db_connections=m.get("db_connections"),
            read_iops=m.get("read_iops"),
            write_iops=m.get("write_iops"),
            freeable_memory_mb=m.get("freeable_memory_mb"),
            write_throughput_kbps=m.get("write_throughput_kbps"),
            read_throughput_kbps=m.get("read_throughput_kbps"),
        )
        log.debug(
            "RDS  cpu=%.1f%%  conns=%s  r_iops=%.1f  w_iops=%.1f",
            m.get("cpu_percent") or 0,
            m.get("db_connections") or 0,
            m.get("read_iops") or 0,
            m.get("write_iops") or 0,
        )
    except Exception as exc:
        log.error("RDS metrics sample failed: %s", exc)


def _poll_pi_metrics():
    """
    Sample Performance Insights db.load.avg per host IP and write to pi_metrics.
    This is the key data that enables per-cron RDS attribution.
    """
    if not config.PI_RESOURCE_ID:
        return
    try:
        rows = aws.fetch_pi_metrics(period_seconds=config.POLL_INTERVAL_SECONDS)
        for row in rows:
            db.insert_pi_metrics(
                sampled_at=row["sampled_at"],
                host_ip=row["host_ip"],
                db_load=row["db_load"],
            )
        if rows:
            summary = "  ".join(f"{r['host_ip']}={r['db_load']:.2f}" for r in rows[:5])
            log.debug("PI   %s", summary)
    except Exception as exc:
        log.error("Performance Insights sample failed: %s", exc)


def _poll_ecs_metrics():
    """
    Sample ECS Container Insights CPU/memory per running cron task.
    Silently skips if Container Insights is not enabled.
    """
    if not _known_running:
        return
    now = _utcnow()
    for arn, _cron_name in list(_known_running.items()):
        task_id = aws.extract_task_id(arn)
        try:
            m = aws.fetch_ecs_task_metrics(
                task_id=task_id,
                period_seconds=config.POLL_INTERVAL_SECONDS,
            )
            if m.get("cpu_utilized_vcpu") is not None or m.get("memory_utilized_mb") is not None:
                db.insert_ecs_metrics(
                    task_arn=arn,
                    sampled_at=now,
                    cpu_utilized_vcpu=m.get("cpu_utilized_vcpu"),
                    memory_utilized_mb=m.get("memory_utilized_mb"),
                )
        except Exception as exc:
            log.debug("ECS Container Insights skipped for %s: %s", task_id, exc)


# ---------------------------------------------------------------------------
# Startup: recover in-memory state from DB
# ---------------------------------------------------------------------------

def _restore_known_running():
    """
    On startup, reload any tasks that were running when the daemon last stopped.
    Without this, tasks that started before the daemon restarted would never
    be marked as stopped.
    """
    arns = db.get_running_task_arns()
    if not arns:
        return

    log.info("Restoring %d in-flight cron task(s) from DB...", len(arns))
    try:
        tasks = aws.describe_tasks(arns)
    except Exception as exc:
        log.error("Could not describe in-flight tasks on startup: %s", exc)
        return

    task_by_arn = {t.get("taskArn"): t for t in tasks}
    for arn in arns:
        task = task_by_arn.get(arn)
        if task is None:
            # Task disappeared; mark it stopped with unknown reason
            db.complete_cron_run(
                task_arn=arn,
                stopped_at=_utcnow(),
                stop_reason="unknown (task not found on restart)",
                exit_code=None,
            )
            log.info("Marked missing task as stopped: %s", arn)
            continue

        last_status = task.get("lastStatus", "")
        if last_status == "STOPPED":
            stopped_at  = aws.format_timestamp(task.get("stoppedAt")) or _utcnow()
            stop_reason = task.get("stoppedReason", "unknown")
            containers  = task.get("containers", [])
            exit_code   = containers[0].get("exitCode") if containers else None
            db.complete_cron_run(
                task_arn=arn,
                stopped_at=stopped_at,
                stop_reason=stop_reason,
                exit_code=exit_code,
            )
            log.info("Caught up stopped task: %s  reason=%s", arn, stop_reason)
        elif last_status == "RUNNING":
            cron_name = aws.extract_cron_name(task)
            _known_running[arn] = cron_name
            log.info("Resumed tracking: cron=%s  arn=%s", cron_name, arn)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main():
    global _poll_count

    if not (config.ECS_CLUSTER or "").strip():
        log.error(
            "ECS_CLUSTER is not set. Edit config.py or set environment variable "
            "CRON_MONITOR_ECS_CLUSTER to your ECS cluster name."
        )
        sys.exit(1)

    log.info("cron-monitor starting up")
    log.info("  ECS cluster     : %s", config.ECS_CLUSTER)
    log.info("  RDS cluster     : %s", config.RDS_CLUSTER_ID or "(not configured)")
    pi_id = aws.normalize_pi_resource_identifier(config.PI_RESOURCE_ID)
    log.info(
        "  PI resource     : %s",
        pi_id or "(not configured)",
    )
    log.info("  Poll interval   : %ds", config.POLL_INTERVAL_SECONDS)
    log.info("  DB path         : %s", config.DB_PATH)
    log.info("  Retention days  : %d", config.METRICS_RETENTION_DAYS)

    db.init_db()
    _restore_known_running()

    log.info("Daemon loop started — press Ctrl+C or send SIGTERM to stop.")

    while _running:
        poll_start = time.monotonic()
        _poll_count += 1

        try:
            _poll_ecs()
            _poll_rds_metrics()
            _poll_pi_metrics()
            _poll_ecs_metrics()
        except Exception as exc:
            log.exception("Unexpected error during poll #%d: %s", _poll_count, exc)

        # Periodic retention purge
        if _poll_count % _PURGE_EVERY_N_POLLS == 0:
            try:
                db.purge_old_metrics(config.METRICS_RETENTION_DAYS)
                log.info("Purged metric rows older than %d days.", config.METRICS_RETENTION_DAYS)
            except Exception as exc:
                log.error("Retention purge failed: %s", exc)

        elapsed = time.monotonic() - poll_start
        sleep_for = max(0, config.POLL_INTERVAL_SECONDS - elapsed)
        if sleep_for > 0:
            time.sleep(sleep_for)

    log.info("cron-monitor stopped.")


if __name__ == "__main__":
    main()
