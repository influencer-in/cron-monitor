#!/usr/bin/env python3
"""
report.py — CLI report generator for cron-monitor.

Commands
--------
  summary      --days N          per-cron stats (duration, kills, avg DB load)
  cron         <name> --days N   history + minute-by-minute RDS timeline for one cron
  overlaps     --date YYYY-MM-DD which crons ran in parallel and combined RDS load
  rds-spikes   --threshold N     every minute RDS CPU > N%, which crons were running
  attribution  --date YYYY-MM-DD per-cron DB load breakdown (uses PI data)

Examples
--------
  python report.py summary --days 7
  python report.py cron fetch_iq_data --days 30
  python report.py overlaps --date 2026-03-19
  python report.py rds-spikes --threshold 80 --days 7
  python report.py attribution --date 2026-03-19
"""

import argparse
import sys
from datetime import datetime, timedelta, timezone

import db


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _fmt_duration(seconds) -> str:
    if seconds is None:
        return "running"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s   = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _fmt_ts(ts: str) -> str:
    """Shorten ISO timestamp to HH:MM:SS UTC for display."""
    if not ts:
        return "-"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts[:19]


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _date_window(date_str: str):
    """Return (start_iso, end_iso) for a full UTC day given 'YYYY-MM-DD'."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return dt.isoformat(), (dt + timedelta(days=1)).isoformat()


def _hr(width: int = 72) -> str:
    return "─" * width


def _running_crons_at(started_before: str, stopped_after: str) -> list[str]:
    """Return cron names that were running during the given window."""
    rows = db.query(
        """
        SELECT DISTINCT cron_name FROM cron_runs
         WHERE started_at <= ? AND (stopped_at >= ? OR stopped_at IS NULL)
        """,
        (started_before, stopped_after),
    )
    return [r["cron_name"] for r in rows]


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------

def cmd_summary(args):
    cutoff = _cutoff(args.days)
    rows = db.query(
        """
        SELECT cron_name,
               COUNT(*)                                        AS runs,
               AVG(duration_seconds)                          AS avg_dur,
               MAX(duration_seconds)                          AS max_dur,
               MIN(duration_seconds)                          AS min_dur,
               SUM(CASE WHEN exit_code = 137
                          OR LOWER(stop_reason) LIKE '%stopped by user%'
                        THEN 1 ELSE 0 END)                    AS killed,
               SUM(CASE WHEN stopped_at IS NULL THEN 1 ELSE 0 END) AS still_running
          FROM cron_runs
         WHERE started_at >= ?
         GROUP BY cron_name
         ORDER BY avg_dur DESC NULLS LAST
        """,
        (cutoff,),
    )

    # Fetch avg PI db_load per cron (join on private_ip + time window)
    pi_by_cron = {}
    pi_rows = db.query(
        """
        SELECT cr.cron_name,
               AVG(pm.db_load) AS avg_load,
               MAX(pm.db_load) AS max_load
          FROM pi_metrics pm
          JOIN cron_runs cr
            ON pm.host_ip   = cr.private_ip
           AND pm.sampled_at BETWEEN cr.started_at AND COALESCE(cr.stopped_at, datetime('now'))
         WHERE cr.started_at >= ?
         GROUP BY cr.cron_name
        """,
        (cutoff,),
    )
    for r in pi_rows:
        pi_by_cron[r["cron_name"]] = (r["avg_load"], r["max_load"])

    print(f"\nCRON RUN SUMMARY — last {args.days} day(s)")
    print(_hr())
    header = f"{'Cron':<45} {'Runs':>4} {'Avg Dur':>10} {'Max Dur':>10} {'Min Dur':>10} {'Killed':>6} {'Running':>7} {'Avg DB Load':>11} {'Max DB Load':>11}"
    print(header)
    print(_hr())

    if not rows:
        print("  No data found.")
    for r in rows:
        avg_load, max_load = pi_by_cron.get(r["cron_name"], (None, None))
        print(
            f"{r['cron_name']:<45} "
            f"{r['runs']:>4} "
            f"{_fmt_duration(r['avg_dur']):>10} "
            f"{_fmt_duration(r['max_dur']):>10} "
            f"{_fmt_duration(r['min_dur']):>10} "
            f"{r['killed']:>6} "
            f"{r['still_running']:>7} "
            f"{f'{avg_load:.2f}' if avg_load is not None else '-':>11} "
            f"{f'{max_load:.2f}' if max_load is not None else '-':>11}"
        )
    print(_hr())
    print("DB Load: avg active sessions from Performance Insights (>1.0 = saturated)")
    print()


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------

def cmd_cron(args):
    cutoff = _cutoff(args.days)
    runs = db.query(
        """
        SELECT * FROM cron_runs
         WHERE cron_name = ? AND started_at >= ?
         ORDER BY started_at DESC
        """,
        (args.name, cutoff),
    )

    print(f"\nCRON HISTORY — {args.name}  (last {args.days} day(s))")
    print(_hr())

    if not runs:
        print("  No runs found.")
        return

    for run in runs:
        killed = (
            run["exit_code"] == 137
            or "stopped by user" in (run["stop_reason"] or "").lower()
        )
        status = "KILLED" if killed else ("RUNNING" if not run["stopped_at"] else "DONE")
        print(f"  Run ID    : {run['id']}")
        print(f"  Status    : {status}")
        print(f"  Task ID   : {run['task_id']}")
        print(f"  Started   : {_fmt_ts(run['started_at'])}")
        print(f"  Stopped   : {_fmt_ts(run['stopped_at'])}")
        print(f"  Duration  : {_fmt_duration(run['duration_seconds'])}")
        print(f"  Private IP: {run['private_ip'] or 'unknown'}")
        print(f"  Stop reason: {run['stop_reason'] or '-'}")
        print(f"  Exit code : {run['exit_code']}")

        # RDS metrics timeline for this run's window
        if run["started_at"] and run.get("private_ip"):
            _print_pi_timeline(run)
        elif run["started_at"]:
            _print_rds_timeline(run)

        print()

    print(_hr())


def _print_rds_timeline(run):
    """Print cluster-wide RDS CPU + connections for the run's time window."""
    stopped = run["stopped_at"] or datetime.now(timezone.utc).isoformat()
    rows = db.query(
        """
        SELECT sampled_at, cpu_percent, db_connections, read_iops, write_iops
          FROM rds_metrics
         WHERE sampled_at BETWEEN ? AND ?
         ORDER BY sampled_at
        """,
        (run["started_at"], stopped),
    )
    if not rows:
        print("  (no RDS metrics in this window)")
        return
    print(f"\n  RDS timeline (cluster-wide) — {len(rows)} samples")
    print(f"  {'Time (UTC)':<22} {'CPU%':>6} {'Conns':>6} {'R-IOPS':>8} {'W-IOPS':>8}")
    print(f"  {_hr(54)}")
    for r in rows:
        spike = " ← SPIKE" if (r["cpu_percent"] or 0) >= 80 else ""
        print(
            f"  {_fmt_ts(r['sampled_at']):<22} "
            f"{r['cpu_percent'] or 0:>5.1f}% "
            f"{int(r['db_connections'] or 0):>6} "
            f"{r['read_iops'] or 0:>8.1f} "
            f"{r['write_iops'] or 0:>8.1f}"
            f"{spike}"
        )


def _print_pi_timeline(run):
    """Print Performance Insights DB load attributed to this cron's IP."""
    stopped = run["stopped_at"] or datetime.now(timezone.utc).isoformat()
    rows = db.query(
        """
        SELECT pm.sampled_at, pm.db_load,
               rm.cpu_percent, rm.db_connections
          FROM pi_metrics pm
          LEFT JOIN rds_metrics rm ON rm.sampled_at = (
              SELECT sampled_at FROM rds_metrics
               WHERE sampled_at <= pm.sampled_at
               ORDER BY sampled_at DESC LIMIT 1
          )
         WHERE pm.host_ip    = ?
           AND pm.sampled_at BETWEEN ? AND ?
         ORDER BY pm.sampled_at
        """,
        (run["private_ip"], run["started_at"], stopped),
    )
    if not rows:
        _print_rds_timeline(run)
        return
    print(f"\n  PI DB load attributed to this cron (IP {run['private_ip']}) — {len(rows)} samples")
    print(f"  {'Time (UTC)':<22} {'DB Load':>8} {'Cluster CPU%':>13} {'Conns':>6}")
    print(f"  {_hr(54)}")
    for r in rows:
        spike = " ← SPIKE" if (r["db_load"] or 0) >= 4 else ""
        print(
            f"  {_fmt_ts(r['sampled_at']):<22} "
            f"{r['db_load'] or 0:>8.2f} "
            f"{r['cpu_percent'] or 0:>12.1f}% "
            f"{int(r['db_connections'] or 0):>6}"
            f"{spike}"
        )


# ---------------------------------------------------------------------------
# overlaps
# ---------------------------------------------------------------------------

def cmd_overlaps(args):
    start, end = _date_window(args.date)

    runs = db.query(
        """
        SELECT cron_name, task_id, private_ip, started_at, stopped_at, duration_seconds
          FROM cron_runs
         WHERE started_at < ? AND (stopped_at > ? OR stopped_at IS NULL)
         ORDER BY started_at
        """,
        (end, start),
    )

    print(f"\nCRON OVERLAPS — {args.date}")
    print(_hr())

    if not runs:
        print("  No cron runs on this date.")
        return

    for run in runs:
        concurrent = [
            r["cron_name"] for r in runs
            if r["task_id"] != run["task_id"]
            and (r["started_at"] or "") <= (run["stopped_at"] or end)
            and (r["stopped_at"] or end)  >= (run["started_at"] or start)
        ]
        others = ", ".join(concurrent) if concurrent else "none"
        print(
            f"  {run['cron_name']:<45} "
            f"{_fmt_ts(run['started_at'])} → {_fmt_ts(run['stopped_at'])}  "
            f"({_fmt_duration(run['duration_seconds'])})  "
            f"concurrent: [{others}]"
        )

    # Also show cluster RDS CPU over the day
    rds_rows = db.query(
        """
        SELECT sampled_at, cpu_percent, db_connections
          FROM rds_metrics
         WHERE sampled_at BETWEEN ? AND ?
           AND cpu_percent IS NOT NULL
         ORDER BY sampled_at
        """,
        (start, end),
    )
    if rds_rows:
        max_row = max(rds_rows, key=lambda r: r["cpu_percent"] or 0)
        concurrent_at_peak = _running_crons_at(max_row["sampled_at"], max_row["sampled_at"])
        print(f"\n  Peak cluster RDS CPU: {max_row['cpu_percent']:.1f}% at {_fmt_ts(max_row['sampled_at'])}")
        print(f"  Crons running at peak: {', '.join(concurrent_at_peak) or 'none tracked'}")

    print(_hr())


# ---------------------------------------------------------------------------
# rds-spikes
# ---------------------------------------------------------------------------

def cmd_rds_spikes(args):
    cutoff = _cutoff(args.days)

    rows = db.query(
        """
        SELECT sampled_at, cpu_percent, db_connections, read_iops, write_iops
          FROM rds_metrics
         WHERE sampled_at >= ?
           AND cpu_percent >= ?
         ORDER BY sampled_at DESC
        """,
        (cutoff, args.threshold),
    )

    print(f"\nRDS SPIKES — CPU >= {args.threshold}%  (last {args.days} day(s))")
    print(_hr())
    print(f"  {'Time (UTC)':<22} {'CPU%':>6} {'Conns':>6} {'R-IOPS':>8} {'W-IOPS':>8}  Crons running")
    print(f"  {_hr(70)}")

    if not rows:
        print(f"  No samples with CPU >= {args.threshold}% found.")
    for r in rows:
        crons = _running_crons_at(r["sampled_at"], r["sampled_at"])
        cron_str = ", ".join(crons) if crons else "none"
        print(
            f"  {_fmt_ts(r['sampled_at']):<22} "
            f"{r['cpu_percent'] or 0:>5.1f}% "
            f"{int(r['db_connections'] or 0):>6} "
            f"{r['read_iops'] or 0:>8.1f} "
            f"{r['write_iops'] or 0:>8.1f}  "
            f"{cron_str}"
        )
    print(_hr())


# ---------------------------------------------------------------------------
# attribution
# ---------------------------------------------------------------------------

def cmd_attribution(args):
    start, end = _date_window(args.date)

    # Fetch all PI samples for this day
    pi_rows = db.query(
        """
        SELECT pm.sampled_at, pm.host_ip, pm.db_load,
               cr.cron_name
          FROM pi_metrics pm
          LEFT JOIN cron_runs cr
            ON pm.host_ip = cr.private_ip
           AND pm.sampled_at BETWEEN cr.started_at AND COALESCE(cr.stopped_at, datetime('now'))
         WHERE pm.sampled_at BETWEEN ? AND ?
         ORDER BY pm.sampled_at
        """,
        (start, end),
    )

    if not pi_rows:
        print(f"\nNo Performance Insights data for {args.date}.")
        print("Ensure PI_RESOURCE_ID is set in config.py and the daemon has been running.")
        return

    # Pivot: timestamp → {cron_name: db_load}
    from collections import defaultdict
    pivot: dict[str, dict[str, float]] = defaultdict(dict)
    all_crons: set[str] = set()
    for r in pi_rows:
        name = r["cron_name"] or r["host_ip"]
        pivot[r["sampled_at"]][name] = r["db_load"]
        all_crons.add(name)

    cron_list = sorted(all_crons)
    col_w = 12

    print(f"\nRDS DB LOAD ATTRIBUTION — {args.date}")
    print("(DB Load = avg active sessions; >1.0 = DB saturated per vCPU)")
    print(_hr(22 + col_w * len(cron_list) + 10))
    header = f"{'Time (UTC)':<22}" + "".join(f"{c[:col_w-1]:>{col_w}}" for c in cron_list)
    print(header)
    print(_hr(22 + col_w * len(cron_list) + 10))

    for ts in sorted(pivot.keys()):
        row_data = pivot[ts]
        total    = sum(row_data.values())
        peak_name = max(row_data, key=lambda k: row_data[k]) if row_data else None
        line = f"{_fmt_ts(ts):<22}"
        for cron in cron_list:
            val = row_data.get(cron)
            cell = f"{val:.2f}" if val is not None else "-"
            spike = "*" if cron == peak_name and total > 2.0 else " "
            line += f"{(cell + spike):>{col_w}}"
        print(line)

    print(_hr(22 + col_w * len(cron_list) + 10))
    print("* = highest DB load contributor at that minute")
    print()


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        prog="report.py",
        description="cron-monitor report generator",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # summary
    p_sum = sub.add_parser("summary", help="Per-cron stats over N days")
    p_sum.add_argument("--days", type=int, default=7, help="Look-back window in days (default: 7)")

    # cron
    p_cron = sub.add_parser("cron", help="History for a specific cron")
    p_cron.add_argument("name", help="Management command name, e.g. fetch_iq_data")
    p_cron.add_argument("--days", type=int, default=30, help="Look-back window in days (default: 30)")

    # overlaps
    p_over = sub.add_parser("overlaps", help="Cron overlap timeline for a date")
    p_over.add_argument("--date", required=True, help="UTC date in YYYY-MM-DD format")

    # rds-spikes
    p_spike = sub.add_parser("rds-spikes", help="RDS CPU spike events")
    p_spike.add_argument("--threshold", type=float, default=80, help="CPU%% threshold (default: 80)")
    p_spike.add_argument("--days", type=int, default=7, help="Look-back window in days (default: 7)")

    # attribution
    p_attr = sub.add_parser("attribution", help="Per-cron DB load breakdown using PI")
    p_attr.add_argument("--date", required=True, help="UTC date in YYYY-MM-DD format")

    args = parser.parse_args()

    db.init_db()  # ensure schema exists (safe to call multiple times)

    dispatch = {
        "summary":     cmd_summary,
        "cron":        cmd_cron,
        "overlaps":    cmd_overlaps,
        "rds-spikes":  cmd_rds_spikes,
        "attribution": cmd_attribution,
    }
    dispatch[args.command](args)


if __name__ == "__main__":
    main()
