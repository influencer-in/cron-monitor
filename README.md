# cron-monitor

Small standalone tool: poll an **Amazon ECS** cluster for one-off Fargate tasks
(typically “cron” jobs started with `RunTask`), record run duration and stop
reason, and optionally sample **RDS CloudWatch** + **Performance Insights**
metrics into a local **SQLite** database. No application code changes required.

## How it works

Every 60 seconds the daemon:

1. Calls `ecs.list_tasks` + `ecs.describe_tasks` to detect newly started and
   stopped tasks. Long-running **ECS service** tasks are ignored (their `group`
   value starts with `"service:"`).
2. When a task stops (naturally or killed from the AWS console), it records the
   `stoppedAt` timestamp and `stoppedReason` (`"Task stopped by user"` +
   exit code 137 when killed manually).
3. Samples RDS CloudWatch metrics (CPU, connections, IOPS, memory) for the
   Aurora cluster and writes one row to `rds_metrics`.
4. Queries Performance Insights `db.load.avg` grouped by `db.host.id` (client
   IP) and writes to `pi_metrics`.  Each Fargate task has a unique ENI private
   IP, so this gives exact per-cron DB load attribution even when several crons
   run in parallel.
5. Optionally samples ECS Container Insights CPU/memory per task (requires
   Container Insights enabled on the cluster).

All data is stored in a local SQLite database (`cron_monitor.db`).

## Quick start

**Ubuntu / Debian EC2:** install `python3-venv` first (minimal images omit it):

```bash
sudo apt update
sudo apt install -y python3 python3-venv unzip
```

**Amazon Linux:** `sudo yum install -y python3` is usually enough.

```bash
# 1. Unzip and enter the directory
unzip cron-monitor.zip && cd cron-monitor

# 2. Install (creates virtualenv, installs boto3, initialises DB)
bash setup.sh

# 3. Discover your RDS cluster ID and PI resource ID
source .venv/bin/activate
python discover.py

# 4. Edit config (required: ECS cluster name and region)
nano config.py
#    ECS_CLUSTER, AWS_REGION — required
#    RDS_CLUSTER_ID, PI_RESOURCE_ID — optional but recommended (see discover.py)

# 5. Test in foreground (Ctrl+C to stop)
python monitor.py

# 6. Run as a systemd service
sudo useradd -r -s /bin/false cronmon
sudo cp -r . /opt/cron-monitor
sudo chown -R cronmon:cronmon /opt/cron-monitor
sudo cp monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cron-monitor
sudo journalctl -u cron-monitor -f
```

## What is `PI_RESOURCE_ID`?

On Aurora, **Performance Insights is turned on per DB instance** in the RDS console (Monitoring section on that instance). There is no separate “cluster-level” PI switch for what this tool calls — the PI API always uses an **instance** identifier.

- **`RDS_CLUSTER_ID`** — only for **CloudWatch** metrics (`AWS/RDS`, cluster-wide CPU, connections, etc.).
- **`PI_RESOURCE_ID`** — the **writer instance** `DbiResourceId` **exactly as the API expects it**: only letters, digits, and hyphens (no `:`). Same string as **Resource ID** on the instance Configuration tab.

```python
PI_RESOURCE_ID = "db-XXXXXXXXXXXXXXXXXXXX"  # your writer DbiResourceId from RDS
```

Do **not** use a `db:db-...` double prefix — that fails `GetResourceMetrics` validation. A single mistaken leading `db:` is stripped automatically by the daemon.

**Console:** RDS → **Databases** → **writer** instance → **Configuration** → **Resource ID** → paste into `config.py` as shown above.

**CLI:**

```bash
aws rds describe-db-instances --region YOUR_REGION \
  --filters Name=db-cluster-id,Values=YOUR_CLUSTER_ID \
  --query 'DBInstances[*].[DBInstanceIdentifier,IsClusterWriter,DbiResourceId,PerformanceInsightsEnabled]' \
  --output table
```

Use the `DbiResourceId` from the row where `IsClusterWriter` is `True`.

If `discover.py` printed no instances, set `RDS_CLUSTER_ID` in `config.py` first, then run `python discover.py` again (the script paginates RDS and handles missing `IsClusterWriter`).

### Configuration via environment variables

Instead of editing `config.py`, you can set variables (e.g. in **systemd** with
`Environment=` or an `EnvironmentFile=`). See comments at the top of
[`config.py`](config.py) for names (`CRON_MONITOR_ECS_CLUSTER`, etc.).

### AWS credentials (IAM role, access keys, or profile)

The daemon uses **boto3’s default credential chain** unless you set the
namespaced keys below.

| Method | What to set |
|--------|-------------|
| **Access keys (standard)** | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, optional `AWS_SESSION_TOKEN` |
| **Access keys (cron-monitor only)** | `CRON_MONITOR_AWS_ACCESS_KEY_ID`, `CRON_MONITOR_AWS_SECRET_ACCESS_KEY`, optional `CRON_MONITOR_AWS_SESSION_TOKEN` — these override the chain when both ID and secret are present |
| **EC2 instance profile** | Attach an IAM role; leave key env vars unset |
| **Shared credentials file** | `~/.aws/credentials` and optional `AWS_PROFILE` |

Set `CRON_MONITOR_AWS_REGION` or `AWS_REGION` so the region matches your ECS/RDS region.

**systemd example** (file not in git; restrict permissions: `chmod 600 /etc/cron-monitor.env`):

```ini
# /etc/cron-monitor.env
CRON_MONITOR_ECS_CLUSTER=my-cluster
CRON_MONITOR_AWS_REGION=ap-south-1
CRON_MONITOR_AWS_ACCESS_KEY_ID=AKIA...
CRON_MONITOR_AWS_SECRET_ACCESS_KEY=...
# optional: CRON_MONITOR_AWS_SESSION_TOKEN=...
```

Then in the unit file: `EnvironmentFile=-/etc/cron-monitor.env` (see [`monitor.service`](monitor.service)).

## Public repo / security

- **Never commit** access keys. Prefer an **IAM role** on EC2, or **environment
  variables** / **`EnvironmentFile`** on the server (mode `600`).
- The SQLite file contains **internal IPs**, task IDs, and **management command
  names** — restrict filesystem permissions (e.g. `chmod 600 cron_monitor.db`,
  run the daemon as a dedicated user).
- `DbiResourceId` / cluster names in `config.py` are deployment-specific; keep
  your fork private or use env vars if you prefer not to commit them.

## IAM permissions (EC2 instance role)

```
ecs:ListTasks
ecs:DescribeTasks
cloudwatch:GetMetricStatistics
cloudwatch:GetMetricData
pi:GetResourceMetrics
pi:DescribeDimensionKeys
rds:DescribeDBClusters        (discover.py only)
rds:DescribeDBInstances       (discover.py only)
ecs:ListClusters              (discover.py only)
ecs:DescribeClusters          (discover.py only)
sts:GetCallerIdentity         (discover.py credential check only)
```

Easiest fix for PI: attach the AWS managed policy **`AmazonRDSPerformanceInsightsReadOnly`**
to the **same IAM user or role** that the monitor uses (EC2 instance role or the principal
behind `~/.aws/credentials`).

### Troubleshooting: `NotAuthorizedException` on Performance Insights

Message like *“The specified resource is not authorized for this account”* usually means one of:

1. **Wrong AWS account** — The profile in `~/.aws/credentials` (or the EC2 instance role) is not in the **same account** as the Aurora instance. Run `aws sts get-caller-identity` and compare **Account** to the account ID in the RDS console ARN.

2. **Missing PI permissions** — Add **`AmazonRDSPerformanceInsightsReadOnly`** to that user/role, or at minimum `pi:GetResourceMetrics` and `pi:DescribeDimensionKeys` (often scoped to `*` for PI).

3. **Wrong resource id** — `PI_RESOURCE_ID` must be the **writer** instance’s `DbiResourceId` from `DescribeDBInstances` / RDS **Configuration → Resource ID**, not the cluster id.

Until PI works, the daemon still records **ECS cron runs** and **RDS CloudWatch** metrics; only **per-host DB load** (`pi_metrics` / `attribution` report) stays empty.

## Reports

```bash
# Per-cron summary (runs, duration, kill count, avg/max DB load)
python report.py summary --days 7

# Full history + minute-by-minute RDS/PI timeline for one cron
python report.py cron fetch_iq_data --days 30

# Which crons ran in parallel on a given date, peak RDS CPU
python report.py overlaps --date 2026-03-19

# Every minute RDS CPU exceeded a threshold, with crons running at that time
python report.py rds-spikes --threshold 80 --days 7

# Per-cron DB load attribution (uses Performance Insights)
# Tells you exactly which cron caused a DB spike even during parallel runs
python report.py attribution --date 2026-03-19
```

### Sample output — `summary`

```
CRON RUN SUMMARY — last 7 day(s)
────────────────────────────────────────────────────────────────────────
Cron                                          Runs  Avg Dur   Max Dur   Min Dur   Killed  Running  Avg DB Load  Max DB Load
fetch_iq_data                                    4   5h 32m    7h 12m    4h 10m        1        0         6.40        9.12
instagram_update_scrapper_post_weekly            4   2h 18m    3h 05m    1h 55m        0        0         1.20        2.80
update_instagram_profile                         4   1h 45m    2h 10m    1h 22m        0        1         0.80        1.40
```

### Sample output — `attribution`

```
RDS DB LOAD ATTRIBUTION — 2026-03-19
(DB Load = avg active sessions; >1.0 = DB saturated per vCPU)
──────────────────────────────────────────────────────────────
Time (UTC)             fetch_iq_data  update_names  instagram_update
2026-03-19 02:30:00             5.80          0.40              0.90
2026-03-19 02:31:00             7.10*         0.30              1.20
2026-03-19 02:32:00             6.90*         0.40              0.90
* = highest DB load contributor at that minute
```

## File structure

```
cron-monitor/
├── monitor.py        Main daemon
├── db.py             SQLite schema + all queries
├── aws.py            ECS / CloudWatch / PI boto3 wrappers
├── config.py         Configuration (env vars or edit in place)
├── LICENSE           MIT
├── .gitignore
├── discover.py       One-time helper — lists ECS clusters + RDS IDs
├── report.py         CLI report generator
├── requirements.txt  boto3 only
├── setup.sh          Virtualenv + DB init
├── monitor.service   systemd unit file
└── README.md
```

## Data retention

`rds_metrics`, `pi_metrics`, and `ecs_metrics` rows older than
`METRICS_RETENTION_DAYS` (default 90) are purged automatically by the daemon
once per day.  `cron_runs` rows are kept indefinitely for historical analysis.

## Container Insights (optional)

ECS CPU/memory per task requires Container Insights enabled on the cluster.
Enable it in the AWS console: ECS → your cluster →
Update Cluster → Container Insights → Enabled.
If not enabled, `ecs_metrics` stays empty and the daemon logs a warning;
all other metrics continue to work normally.
