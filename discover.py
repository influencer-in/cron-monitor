#!/usr/bin/env python3
"""
discover.py — one-time helper to find the two config values you must set.

Run once on EC2 after attaching the IAM role:
    python discover.py

It will print:
  - All ECS clusters in your region  → set ECS_CLUSTER in config.py
  - All Aurora RDS clusters           → set RDS_CLUSTER_ID in config.py (CloudWatch only)
  - Writer instance DbiResourceId     → set PI_RESOURCE_ID (PI is instance-level in RDS)
  - Whether Performance Insights is enabled on that instance

No AWS credentials file needed if the EC2 instance has an IAM role attached.
"""

import sys
import boto3
from botocore.exceptions import ClientError, NoCredentialsError

import config


def _session():
    return boto3.Session(region_name=config.AWS_REGION)


# ---------------------------------------------------------------------------

def discover_ecs_clusters():
    client = _session().client("ecs")
    print(f"\n{'='*60}")
    print(f"ECS CLUSTERS  ({config.AWS_REGION})")
    print(f"{'='*60}")

    try:
        arns = []
        kwargs = {}
        while True:
            resp = client.list_clusters(**kwargs)
            arns.extend(resp.get("clusterArns", []))
            token = resp.get("nextToken")
            if not token:
                break
            kwargs["nextToken"] = token

        if not arns:
            print("  (no clusters found)")
            return

        clusters = client.describe_clusters(clusters=arns, include=["STATISTICS"])
        for c in clusters.get("clusters", []):
            marker = " ← pre-filled in config.py" if c["clusterName"] == config.ECS_CLUSTER else ""
            running = c.get("runningTasksCount", 0)
            services = c.get("activeServicesCount", 0)
            print(f"  {c['clusterName']}{marker}")
            print(f"      Running tasks: {running}   Active services: {services}")

    except ClientError as exc:
        print(f"  ERROR: {exc}")


def discover_rds_clusters():
    client = _session().client("rds")
    print(f"\n{'='*60}")
    print(f"RDS AURORA CLUSTERS  ({config.AWS_REGION})")
    print(f"{'='*60}")
    print("  → Copy the Cluster ID for your production Aurora cluster")
    print("    to RDS_CLUSTER_ID in config.py\n")

    try:
        resp = client.describe_db_clusters()
        clusters = resp.get("DBClusters", [])
        if not clusters:
            print("  (no RDS clusters found)")
            return

        for c in clusters:
            engine = c.get("Engine", "")
            if "aurora" not in engine:
                continue  # skip non-Aurora
            cid    = c["DBClusterIdentifier"]
            status = c.get("Status", "unknown")
            ep     = c.get("Endpoint", "")
            marker = " ← set this as RDS_CLUSTER_ID" if not config.RDS_CLUSTER_ID else (
                     " ← currently configured" if cid == config.RDS_CLUSTER_ID else ""
            )
            print(f"  Cluster ID : {cid}{marker}")
            print(f"  Status     : {status}")
            print(f"  Engine     : {engine} {c.get('EngineVersion','')}")
            print(f"  Endpoint   : {ep}")
            print()

    except ClientError as exc:
        print(f"  ERROR: {exc}")


def _list_all_db_instances(client):
    """describe_db_instances is paginated — collect every page."""
    instances = []
    kwargs = {}
    while True:
        resp = client.describe_db_instances(**kwargs)
        instances.extend(resp.get("DBInstances", []))
        token = resp.get("Marker")
        if not token:
            break
        kwargs["Marker"] = token
    return instances


def discover_rds_instances():
    client = _session().client("rds")
    print(f"{'='*60}")
    print(f"RDS INSTANCES  (for Performance Insights resource ID)")
    print(f"{'='*60}")
    print("  PI_RESOURCE_ID must be the **writer** (primary) instance.")
    print("  Format:  copy Resource ID exactly, e.g. db-ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    print("  → Use the row marked WRITER below, or confirm in console: cluster → writer instance\n")

    try:
        instances = _list_all_db_instances(client)
        if not instances:
            print("  (no RDS instances found)")
            return

        # Prefer instances in the cluster you configured (if any)
        target_cluster = (config.RDS_CLUSTER_ID or "").strip()

        shown = []
        for inst in instances:
            engine = inst.get("Engine", "")
            if "aurora" not in engine:
                continue
            cluster_id = inst.get("DBClusterIdentifier", "")
            if target_cluster and cluster_id != target_cluster:
                continue
            shown.append(inst)

        if not shown:
            print(f"  (no Aurora instances in cluster '{target_cluster}' — check RDS_CLUSTER_ID)")
            print("  Showing all Aurora instances instead:\n")
            for inst in instances:
                if "aurora" in inst.get("Engine", ""):
                    shown.append(inst)

        for inst in shown:
            iid         = inst.get("DBInstanceIdentifier", "")
            cluster_id  = inst.get("DBClusterIdentifier", "")
            resource_id = inst.get("DbiResourceId", "")
            pi_enabled  = inst.get("PerformanceInsightsEnabled", False)

            # IsClusterWriter can be missing on some API responses — don't treat as False.
            raw_writer = inst.get("IsClusterWriter")
            if raw_writer is True:
                role = "WRITER  ← use this DbiResourceId for PI_RESOURCE_ID"
            elif raw_writer is False:
                role = "reader (do not use for PI — pick the WRITER instead)"
            else:
                role = "role unknown — open RDS console, confirm which instance is Primary"

            pi_resource = resource_id if resource_id else "(unknown)"
            pi_status   = "YES ✓" if pi_enabled else "NO  ← enable PI on this instance in RDS console"
            marker = ""
            normalized_cfg = (config.PI_RESOURCE_ID or "").strip()
            while normalized_cfg.lower().startswith("db:"):
                normalized_cfg = normalized_cfg[3:].strip()
            if not config.PI_RESOURCE_ID:
                marker = " ← set this as PI_RESOURCE_ID" if raw_writer is True else ""
            elif resource_id and normalized_cfg == resource_id:
                marker = " ← currently configured"

            print(f"  Instance ID   : {iid}  (cluster: {cluster_id})")
            print(f"  Role          : {role}")
            print(f"  PI_RESOURCE_ID: {pi_resource}{marker}")
            print(f"  PI Enabled    : {pi_status}")
            print()

    except ClientError as exc:
        print(f"  ERROR: {exc}")


def check_current_config():
    print(f"\n{'='*60}")
    print("CURRENT config.py VALUES")
    print(f"{'='*60}")
    ok_cluster = bool(config.RDS_CLUSTER_ID)
    ok_pi      = bool(config.PI_RESOURCE_ID)
    print(f"  AWS_REGION      = {config.AWS_REGION}")
    print(f"  ECS_CLUSTER     = {config.ECS_CLUSTER}")
    print(f"  RDS_CLUSTER_ID  = {config.RDS_CLUSTER_ID or '(not set)'}{'  ✓' if ok_cluster else '  ← NEEDS TO BE SET'}")
    print(f"  PI_RESOURCE_ID  = {config.PI_RESOURCE_ID or '(not set)'}{'  ✓' if ok_pi else '  ← NEEDS TO BE SET'}")
    if ok_cluster and ok_pi:
        print("\n  All required values are configured. You can start monitor.py.")
    else:
        print("\n  Fill in the missing values above in config.py, then run monitor.py.")


# ---------------------------------------------------------------------------

def main():
    try:
        # Quick credential check
        boto3.Session(region_name=config.AWS_REGION).client("sts").get_caller_identity()
    except NoCredentialsError:
        print("ERROR: No AWS credentials found.")
        print("Attach an IAM role to this EC2 instance, or configure ~/.aws/credentials")
        sys.exit(1)
    except ClientError as exc:
        print(f"ERROR: AWS credential check failed: {exc}")
        sys.exit(1)

    discover_ecs_clusters()
    discover_rds_clusters()
    discover_rds_instances()
    check_current_config()
    print()


if __name__ == "__main__":
    main()
