"""
SQLite persistence layer for cron-monitor.

Tables
------
cron_runs     — one row per ECS Fargate cron task execution
rds_metrics   — continuous 60s cluster-wide RDS snapshots
pi_metrics    — Performance Insights DB load per host IP, every 60s
ecs_metrics   — per-task ECS CPU/memory (requires Container Insights)
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import config


# ---------------------------------------------------------------------------
# Connection helper
# ---------------------------------------------------------------------------

@contextmanager
def _conn():
    con = sqlite3.connect(config.DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Schema initialisation
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS cron_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    task_arn         TEXT UNIQUE NOT NULL,
    task_id          TEXT,
    cron_name        TEXT,
    task_definition  TEXT,
    private_ip       TEXT,
    started_at       TEXT,
    stopped_at       TEXT,
    duration_seconds REAL,
    stop_reason      TEXT,
    exit_code        INTEGER,
    first_seen_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rds_metrics (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    sampled_at            TEXT NOT NULL,
    cpu_percent           REAL,
    db_connections        INTEGER,
    read_iops             REAL,
    write_iops            REAL,
    freeable_memory_mb    REAL,
    write_throughput_kbps REAL,
    read_throughput_kbps  REAL
);

CREATE TABLE IF NOT EXISTS pi_metrics (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sampled_at TEXT NOT NULL,
    host_ip    TEXT NOT NULL,
    db_load    REAL
);

CREATE TABLE IF NOT EXISTS ecs_metrics (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    task_arn           TEXT NOT NULL,
    sampled_at         TEXT NOT NULL,
    cpu_utilized_vcpu  REAL,
    memory_utilized_mb REAL
);

CREATE INDEX IF NOT EXISTS idx_cron_runs_task_arn   ON cron_runs  (task_arn);
CREATE INDEX IF NOT EXISTS idx_cron_runs_started_at ON cron_runs  (started_at);
CREATE INDEX IF NOT EXISTS idx_cron_runs_cron_name  ON cron_runs  (cron_name);
CREATE INDEX IF NOT EXISTS idx_rds_metrics_at       ON rds_metrics(sampled_at);
CREATE INDEX IF NOT EXISTS idx_pi_metrics_at_ip     ON pi_metrics (sampled_at, host_ip);
CREATE INDEX IF NOT EXISTS idx_ecs_metrics_arn      ON ecs_metrics(task_arn, sampled_at);
"""


def init_db():
    """Create tables and indexes if they don't already exist."""
    with _conn() as con:
        con.executescript(SCHEMA)


# ---------------------------------------------------------------------------
# cron_runs
# ---------------------------------------------------------------------------

def upsert_cron_run(
    task_arn: str,
    task_id: str,
    cron_name: str,
    task_definition: str,
    private_ip: str,
    started_at: str,
):
    """Insert a newly-discovered running task. Ignored if already present."""
    now = _utcnow()
    with _conn() as con:
        con.execute(
            """
            INSERT OR IGNORE INTO cron_runs
                (task_arn, task_id, cron_name, task_definition,
                 private_ip, started_at, first_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (task_arn, task_id, cron_name, task_definition, private_ip, started_at, now),
        )


def complete_cron_run(
    task_arn: str,
    stopped_at: str,
    stop_reason: str,
    exit_code,
):
    """Mark a task as stopped and compute its duration."""
    with _conn() as con:
        row = con.execute(
            "SELECT started_at FROM cron_runs WHERE task_arn = ?", (task_arn,)
        ).fetchone()
        duration = None
        if row and row["started_at"] and stopped_at:
            try:
                start = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
                stop  = datetime.fromisoformat(stopped_at.replace("Z", "+00:00"))
                duration = (stop - start).total_seconds()
            except Exception:
                pass
        con.execute(
            """
            UPDATE cron_runs
               SET stopped_at       = ?,
                   duration_seconds = ?,
                   stop_reason      = ?,
                   exit_code        = ?
             WHERE task_arn = ?
            """,
            (stopped_at, duration, stop_reason, exit_code, task_arn),
        )


def get_running_task_arns() -> list[str]:
    """Return all task ARNs that have been seen but not yet stopped."""
    with _conn() as con:
        rows = con.execute(
            "SELECT task_arn FROM cron_runs WHERE stopped_at IS NULL"
        ).fetchall()
    return [r["task_arn"] for r in rows]


# ---------------------------------------------------------------------------
# rds_metrics
# ---------------------------------------------------------------------------

def insert_rds_metrics(
    sampled_at: str,
    cpu_percent,
    db_connections,
    read_iops,
    write_iops,
    freeable_memory_mb,
    write_throughput_kbps,
    read_throughput_kbps,
):
    with _conn() as con:
        con.execute(
            """
            INSERT INTO rds_metrics
                (sampled_at, cpu_percent, db_connections, read_iops, write_iops,
                 freeable_memory_mb, write_throughput_kbps, read_throughput_kbps)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sampled_at, cpu_percent, db_connections, read_iops, write_iops,
                freeable_memory_mb, write_throughput_kbps, read_throughput_kbps,
            ),
        )


# ---------------------------------------------------------------------------
# pi_metrics
# ---------------------------------------------------------------------------

def insert_pi_metrics(sampled_at: str, host_ip: str, db_load: float):
    with _conn() as con:
        con.execute(
            "INSERT INTO pi_metrics (sampled_at, host_ip, db_load) VALUES (?, ?, ?)",
            (sampled_at, host_ip, db_load),
        )


# ---------------------------------------------------------------------------
# ecs_metrics
# ---------------------------------------------------------------------------

def insert_ecs_metrics(
    task_arn: str,
    sampled_at: str,
    cpu_utilized_vcpu,
    memory_utilized_mb,
):
    with _conn() as con:
        con.execute(
            """
            INSERT INTO ecs_metrics
                (task_arn, sampled_at, cpu_utilized_vcpu, memory_utilized_mb)
            VALUES (?, ?, ?, ?)
            """,
            (task_arn, sampled_at, cpu_utilized_vcpu, memory_utilized_mb),
        )


# ---------------------------------------------------------------------------
# Retention cleanup
# ---------------------------------------------------------------------------

def purge_old_metrics(retention_days: int):
    """Delete rds_metrics and pi_metrics rows older than retention_days."""
    try:
        days = int(retention_days)
    except (TypeError, ValueError):
        days = 90
    if days < 1:
        days = 1
    if days > 3650:
        days = 3650
    cutoff = f"datetime('now', '-{days} days')"
    with _conn() as con:
        con.execute(f"DELETE FROM rds_metrics WHERE sampled_at < {cutoff}")
        con.execute(f"DELETE FROM pi_metrics  WHERE sampled_at < {cutoff}")
        con.execute(f"DELETE FROM ecs_metrics WHERE sampled_at < {cutoff}")


# ---------------------------------------------------------------------------
# Report helpers (used by report.py)
# ---------------------------------------------------------------------------

def query(sql: str, params=()):
    """Execute a read-only SELECT and return list of Row objects."""
    with _conn() as con:
        return con.execute(sql, params).fetchall()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()
